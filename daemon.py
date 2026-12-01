#!/usr/bin/env python3
"""
Odoo Agent Runtime Daemon

Connects to an Odoo instance, polls for pending executions assigned to its agents,
and executes them via the agent CLI configured by Odoo.

Usage:
    python daemon.py --odoo-url https://odoo.example.com --api-key <key> --name my-runtime
"""

import argparse
import json
import logging
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urlparse

import requests
from dotenv import load_dotenv

logger = logging.getLogger('odoo-agent-runtime')


DEFAULT_TIMEOUT_SECONDS = 600
ODOO_SESSION_COOKIE = 'session_id'

# Concurrency and lifecycle tuning.
# Number of agent executions a runtime runs at once. The main loop only polls
# and heartbeats; executions run in a thread pool of this size.
MAX_CONCURRENT = 3
# How often (seconds) the worker re-reads the execution status to detect a
# cancellation or runtime-timeout request from Odoo.
STATUS_CHECK_INTERVAL = 5
# Seconds to wait after SIGTERM before escalating to SIGKILL on the process
# group. A well-behaved CLI exits on SIGTERM long before this.
CANCEL_GRACE_SECONDS = 10
# Streaming log buffer: flush to Odoo when this many seconds or lines elapse.
LOG_FLUSH_INTERVAL = 5.0
LOG_FLUSH_LINES = 50
# Bound the pending (not yet flushed) log lines per execution so a runaway
# command cannot grow memory without limit while logs stream to Odoo.
MAX_PENDING_LOG_LINES = 5000


class _LogBuffer:
    """Bounded, flushed buffer that streams log lines to a sender.

    Reader threads push (level, message) tuples as a command produces output.
    A background thread drains the buffer to the sender every
    ``flush_interval`` seconds or once ``flush_lines`` lines have accumulated,
    whichever comes first. ``flush()`` drains whatever is left, which the
    worker calls before reporting a final result.
    """

    def __init__(self, sender, flush_interval=LOG_FLUSH_INTERVAL, flush_lines=LOG_FLUSH_LINES,
                 max_lines=MAX_PENDING_LOG_LINES):
        self._sender = sender
        self._flush_interval = flush_interval
        self._flush_lines = flush_lines
        # deque(maxlen=...) drops the oldest lines once full, which bounds
        # memory for a command that logs faster than we can flush.
        self._lines = deque(maxlen=max_lines)
        self._lock = threading.Lock()
        self._stopped = False
        self._thread = threading.Thread(target=self._flush_loop, name='odoo-log-flush', daemon=True)

    def start(self):
        if not self._thread.is_alive():
            self._stopped = False
            self._thread.start()

    def push(self, level, message):
        with self._lock:
            self._lines.append((level, message))
            # Drain promptly once the line budget is reached, so a chatty
            # command streams to Odoo without waiting the full flush interval.
            # This is the "50 lines" half of the spec's "5s OR 50 lines" buffer;
            # the flush loop provides the "5s" half.
            should_flush = len(self._lines) >= self._flush_lines
        if should_flush:
            self._drain()

    def _flush_loop(self):
        while not self._stopped:
            time.sleep(self._flush_interval)
            self._drain()

    def _drain(self):
        with self._lock:
            if not self._lines:
                return
            batch = list(self._lines)
            self._lines.clear()
        for level, message in batch:
            self._sender(level, message)

    def flush(self):
        with self._lock:
            batch = list(self._lines)
            self._lines.clear()
        for level, message in batch:
            self._sender(level, message)

    def stop(self):
        self._stopped = True
        self.flush()


class _Execution:
    """Per-execution state shared between the worker and its helper threads."""

    def __init__(self, task):
        self.task = task
        self.task_id = task['id']
        self.process = None
        self.stdout_lines = []
        self._stdout_lock = threading.Lock()
        self.cancel_requested = False
        self.stop_event = threading.Event()
        self.finished = threading.Event()
        self.log_buffer = None
        self.reader_threads = []


def get_hostname():
    """Return a cross-platform hostname."""
    return platform.node() or os.getenv('COMPUTERNAME') or os.getenv('HOSTNAME') or 'unknown-host'


def get_device_info():
    """Return platform-safe device info for heartbeat payloads."""
    parts = [get_hostname(), platform.system() or sys.platform, platform.machine()]
    return ' · '.join(part for part in parts if part)


def _first_present(*values):
    for value in values:
        if value not in (None, ''):
            return value
    return None


class OdooAgentRuntime:
    """Runtime daemon that connects to Odoo and executes agent work."""

    def __init__(self, odoo_url, api_key, name, poll_interval=10, max_concurrent=3, database=None):
        self.odoo_url = odoo_url.rstrip('/')
        self.api_key = api_key
        self.name = name
        self.poll_interval = poll_interval
        self.max_concurrent = max_concurrent
        self.database = (database or '').strip() or None
        self.active_tasks = {}
        self._database_bootstrapped = not self.database
        self._database_bootstrap_failed = False
        # Execution pool and heartbeat run off the main poll loop. The pool is
        # created lazily so constructing a runtime (and the unit tests) never
        # spawns threads until run() starts.
        self._executor = None
        self._heartbeat_thread = None
        self._heartbeat_stop = threading.Event()
        # Warn at most once that the status endpoint (used for cancellation and
        # runtime timeout) is missing; the runtime keeps working without it.
        self._status_endpoint_seen = False
        self.session = requests.Session()
        self.session.headers.update({
            'X-API-Key': api_key,
            'Content-Type': 'application/json',
        })
        # Bootstrap is deliberately isolated from API authentication. It may
        # follow redirects, so it must never share API headers with API calls.
        self.bootstrap_session = requests.Session()
        self.bootstrap_session.headers.clear()

    def _api_url(self, path):
        return f'{self.odoo_url}{path}'

    def _has_odoo_origin(self, url):
        """Return whether *url* has the configured Odoo origin."""
        if not isinstance(url, str):
            return False
        try:
            configured = urlparse(self.odoo_url)
            candidate = urlparse(url)
            configured_port = configured.port or (443 if configured.scheme == 'https' else 80)
            candidate_port = candidate.port or (443 if candidate.scheme == 'https' else 80)
        except ValueError:
            return False
        return (
            bool(configured.scheme and configured.hostname and candidate.scheme and candidate.hostname)
            and candidate.scheme.lower() == configured.scheme.lower()
            and candidate.hostname.lower() == configured.hostname.lower()
            and candidate_port == configured_port
        )

    def _bootstrap_validation_failed(self, message, *args):
        """Record a non-retryable database bootstrap validation failure."""
        self._database_bootstrap_failed = True
        logger.error(message, *args)
        return False

    def _bootstrap_session_cookies(self, response):
        """Yield Odoo session cookies collected during database bootstrap."""
        for cookies in (self.bootstrap_session.cookies, getattr(response, 'cookies', None)):
            if cookies is None:
                continue
            try:
                for cookie in cookies:
                    if cookie.name == ODOO_SESSION_COOKIE and cookie.value:
                        yield cookie
            except TypeError:
                continue

    def _session_cookie_applies_to_api_url(self, cookie):
        """Return whether a session cookie will be sent to the runtime API URL."""
        api_url = urlparse(self._api_url('/api/agent/runtime/heartbeat'))
        host = api_url.hostname
        if not host:
            return False

        cookie_domain = (getattr(cookie, 'domain', '') or '').lstrip('.').lower()
        cookie_path = getattr(cookie, 'path', '/') or '/'
        if not cookie_domain:
            return False
        if getattr(cookie, 'domain_specified', False):
            matches_host = host.lower() == cookie_domain or host.lower().endswith(f'.{cookie_domain}')
        else:
            matches_host = host.lower() == cookie_domain
        if not matches_host:
            return False
        if not api_url.path.startswith(cookie_path):
            return False
        if not cookie_path.endswith('/') and len(api_url.path) > len(cookie_path):
            if api_url.path[len(cookie_path)] != '/':
                return False
        return not getattr(cookie, 'secure', False) or api_url.scheme.lower() == 'https'

    def _bootstrap_database_session(self):
        """Select the configured Odoo database and retain its session cookie."""
        if self._database_bootstrapped:
            return True
        if self._database_bootstrap_failed:
            return False

        login_url = f'{self.odoo_url}/web/login?{urlencode({"db": self.database})}'
        # Defensive even if this object is reused unexpectedly: bootstrap must
        # never carry an API key across its redirect chain.
        for header in list(self.bootstrap_session.headers):
            if header.lower() == 'x-api-key':
                del self.bootstrap_session.headers[header]
        try:
            response = self.bootstrap_session.get(login_url, allow_redirects=True, timeout=30)
            response.raise_for_status()
        except requests.exceptions.RequestException as exc:
            logger.error(
                'Database bootstrap failed for ODOO_DATABASE=%r: %s. '
                'Runtime API calls were not attempted; the runtime can retry.',
                self.database,
                exc,
            )
            return False

        final_url = getattr(response, 'url', '')
        redirect_urls = [
            getattr(redirect, 'url', None)
            for redirect in (getattr(response, 'history', ()) or ())
        ]
        if any(not self._has_odoo_origin(url) for url in [*redirect_urls, final_url]):
            return self._bootstrap_validation_failed(
                'Database bootstrap failed for ODOO_DATABASE=%r: cross-origin redirect chain or final URL. '
                'Runtime API calls were not attempted.',
                self.database,
            )

        if any(urlparse(url).path.rstrip('/') == '/web/database/selector' for url in [*redirect_urls, final_url]):
            return self._bootstrap_validation_failed(
                'Database bootstrap failed for ODOO_DATABASE=%r: redirected to '
                '/web/database/selector. Runtime API calls were not attempted.',
                self.database,
            )

        session_cookies = list(self._bootstrap_session_cookies(response))
        if not session_cookies:
            return self._bootstrap_validation_failed(
                'Database bootstrap failed for ODOO_DATABASE=%r: no Odoo session cookie was set. '
                'Runtime API calls were not attempted.',
                self.database,
            )

        if not any(self._session_cookie_applies_to_api_url(cookie) for cookie in session_cookies):
            return self._bootstrap_validation_failed(
                'Database bootstrap failed for ODOO_DATABASE=%r: Odoo session cookie does not apply to the runtime API URL. '
                'Runtime API calls were not attempted.',
                self.database,
            )

        self.session.cookies.update(self.bootstrap_session.cookies)
        response_cookies = getattr(response, 'cookies', None)
        if response_cookies is not None:
            self.session.cookies.update(response_cookies)

        self._database_bootstrapped = True
        logger.info('Selected Odoo database %r for this runtime session.', self.database)
        return True

    def _request(self, method, path, **kwargs):
        """Make an API request with error handling."""
        if not self._bootstrap_database_session():
            return None
        try:
            resp = self.session.request(method, self._api_url(path), timeout=30, **kwargs)
            resp.raise_for_status()
            if not resp.content:
                return {'status': 'ok'}
            return resp.json()
        except requests.exceptions.RequestException as e:
            logger.error(f'API request failed: {e}')
            return None
        except ValueError as e:
            logger.error(f'API response was not JSON: {e}')
            return None

    def _request_prefer_new(self, method, new_path, legacy_path, **kwargs):
        """Call the execution API first, then fall back to legacy task routes."""
        result = self._request(method, new_path, **kwargs)
        if result is not None:
            return result
        logger.debug(f'Falling back to legacy API route: {legacy_path}')
        return self._request(method, legacy_path, **kwargs)

    def _is_ok(self, result):
        return bool(result) and result.get('status', 'ok') == 'ok'

    def send_heartbeat(self):
        """Send heartbeat to Odoo."""
        data = {
            'version': '0.3.0',
            'runtime_name': self.name,
            'device_info': get_device_info(),
            'poll_interval': self.poll_interval,
        }
        result = self._request('POST', '/api/agent/runtime/heartbeat', json=data)
        if result:
            logger.debug(f'Heartbeat OK: {result.get("runtime_name")}')
        return result

    def poll_tasks(self):
        """Poll for pending executions.

        Newer Odoo versions return an ``executions`` list. Older versions returned
        ``tasks``; keep that fallback only for compatibility.
        """
        result = self._request('GET', '/api/agent/runtime/poll', params={'limit': 10})
        if not result:
            return []
        if isinstance(result.get('executions'), list):
            return result['executions']
        if isinstance(result.get('tasks'), list):
            return result['tasks']
        return []

    def start_task(self, task_id):
        """Mark an execution as in progress."""
        result = self._request_prefer_new(
            'POST',
            f'/api/agent/execution/{task_id}/start',
            f'/api/agent/task/{task_id}/start',
        )
        return self._is_ok(result)

    def complete_task(self, task_id, status='completed', result_text=None, error=None):
        """Report execution completion or failure."""
        data = {}
        if result_text:
            data['result'] = result_text
        if error:
            data['error_message'] = error

        if status == 'failed':
            result = self._request_prefer_new(
                'POST',
                f'/api/agent/execution/{task_id}/fail',
                f'/api/agent/task/{task_id}/complete',
                json={**data, 'status': 'failed'},
            )
        else:
            result = self._request_prefer_new(
                'POST',
                f'/api/agent/execution/{task_id}/complete',
                f'/api/agent/task/{task_id}/complete',
                json={**data, 'status': status},
            )
        return self._is_ok(result)

    def send_log(self, task_id, level, message, command=None, exit_code=None):
        """Send a log entry for an execution."""
        data = {'level': level, 'message': message}
        if command:
            data['command'] = command
        if exit_code is not None:
            data['exit_code'] = exit_code
        result = self._request_prefer_new(
            'POST',
            f'/api/agent/execution/{task_id}/log',
            f'/api/agent/task/{task_id}/log',
            json=data,
        )
        return self._is_ok(result)

    def send_message(self, task_id, message):
        """Send an intermediate agent chat message for an execution."""
        result = self._request(
            'POST',
            f'/api/agent/execution/{task_id}/message',
            json={'message': message},
        )
        return self._is_ok(result)

    def ack_cancel(self, task_id):
        """Acknowledge a cancellation so Odoo marks the execution cancelled."""
        result = self._request('POST', f'/api/agent/execution/{task_id}/cancel/ack')
        return self._is_ok(result)

    def _get_execution_status(self, task_id):
        """Return the execution status payload, or None when unavailable.

        Queries the newer ``GET /api/agent/execution/{id}/status`` endpoint,
        whose contract is ``{status, cancel_requested, lease_until}``. Returns
        None on network errors, a non-200 code, or unparseable JSON. A 404
        means the module does not expose this endpoint yet: warn once and keep
        working without live cancellation or runtime timeout.
        """
        try:
            resp = self.session.get(
                self._api_url(f'/api/agent/execution/{task_id}/status'),
                timeout=30,
            )
        except requests.exceptions.RequestException as exc:
            logger.debug('Execution status request failed: %s', exc)
            return None

        if resp.status_code == 404:
            if not self._status_endpoint_seen:
                logger.warning(
                    'Execution status endpoint returned 404 for %s: cancellation '
                    'and runtime timeout cannot be detected live. The runtime keeps '
                    'running until the command exits on its own.',
                    task_id,
                )
                self._status_endpoint_seen = True
            return None
        if resp.status_code != 200:
            logger.debug('Execution status returned HTTP %s', resp.status_code)
            return None
        try:
            return resp.json()
        except ValueError:
            logger.debug('Execution status was not JSON')
            return None

    def execute_task(self, task):
        """Dispatch a task to the execution pool without blocking the poll loop.

        The main loop keeps doing only poll + heartbeat; the actual CLI run
        happens on a worker thread in the pool (at most ``max_concurrent`` at
        once). Re-dispatching a task already tracked only refreshes its payload.
        """
        task_id = task['id']
        if task_id in self.active_tasks:
            self.active_tasks[task_id].task = task
            return
        execution = _Execution(task)
        self.active_tasks[task_id] = execution
        self._ensure_executor().submit(self._execute_task_in_worker, execution)
        logger.info(f'Queued task {task_id} for execution')

    def _ensure_executor(self):
        """Create the execution pool on first use so tests need no threads."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, self.max_concurrent),
                thread_name_prefix='odoo-exec',
            )
        return self._executor

    def _prune_active_tasks(self):
        """Drop executions whose worker has finished reporting."""
        self.active_tasks = {
            tid: execution
            for tid, execution in self.active_tasks.items()
            if not execution.finished.is_set()
        }

    def _execute_task_in_worker(self, execution):
        """Run one execution to completion on a worker thread."""
        task = execution.task
        task_id = execution.task_id
        agent_config = self._extract_agent_config(task)
        agent_name = agent_config.get('name') or task.get('agent_name') or 'unknown'
        task_name = task.get('name') or task.get('task_name') or f'Execution {task_id}'
        task_source = task.get('source') or 'task'
        task_prompt = _first_present(task.get('prompt'), task.get('description'), task.get('task_description'), '')
        conversation = task.get('conversation') if isinstance(task.get('conversation'), list) else []

        logger.info(f'Starting task {task_id}: {task_name} (agent: {agent_name})')
        self.send_log(task_id, 'info', f'Starting task: {task_name}', command='init')

        if not self.start_task(task_id):
            logger.error(f'Failed to start task {task_id}')
            self.send_log(task_id, 'error', 'Failed to start task', command='start')
            execution.finished.set()
            return

        try:
            instruction = self._build_instruction(
                task_name,
                task_prompt,
                agent_config,
                conversation=conversation,
                source=task_source,
            )
            self.send_log(task_id, 'info', f'Agent: {agent_name}', command='agent')
            self.send_log(task_id, 'info', f'Instruction prepared ({len(instruction)} chars)')

            outcome = self._run_agent_cli(execution, agent_config, instruction, task_name)

            if outcome.get('status') == 'cancelled':
                logger.info(f'Task {task_id} cancelled')
            elif outcome.get('success'):
                output = outcome.get('output') or ''
                self.send_log(task_id, 'info', 'Task completed successfully', exit_code=0)
                self.complete_task(task_id, 'completed', result_text=output)
                logger.info(f'Task {task_id} completed successfully')
            else:
                error = outcome.get('error') or 'Unknown execution error'
                self.send_log(task_id, 'error', f'Task failed: {error}', exit_code=1)
                self.complete_task(task_id, 'failed', error=error)
                logger.error(f'Task {task_id} failed: {error}')
        except Exception as e:
            logger.exception(f'Task {task_id} crashed')
            self.send_log(task_id, 'error', f'Task crashed: {str(e)}', exit_code=-1)
            self.complete_task(task_id, 'failed', error=str(e))
        finally:
            execution.finished.set()

    def _log_level_for_line(self, line):
        """Map a command output line to a log level."""
        return 'warn' if 'warn' in line.lower() else 'error'

    def _start_log_readers(self, execution, process, buffer):
        """Spawn threads that stream a command's stdout/stderr to the buffer."""

        def _read_stream(stream, is_stdout):
            for line in iter(stream.readline, ''):
                line = line.rstrip('\n')
                if is_stdout:
                    with execution._stdout_lock:
                        execution.stdout_lines.append(line)
                buffer.push(self._log_level_for_line(line), line)

        stdout_thread = threading.Thread(
            target=_read_stream, args=(process.stdout, True),
            name=f'odoo-stdout-{execution.task_id}', daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_read_stream, args=(process.stderr, False),
            name=f'odoo-stderr-{execution.task_id}', daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        execution.reader_threads = [stdout_thread, stderr_thread]

    def _status_poller(self, execution, timeout):
        """Watch the execution status for cancellation until the process ends."""
        while not execution.stop_event.is_set():
            # Exit promptly when the process finishes; otherwise wait one check
            # interval and re-read cancel_requested from Odoo.
            if execution.stop_event.wait(STATUS_CHECK_INTERVAL):
                break
            status = self._get_execution_status(execution.task_id)
            if status and status.get('cancel_requested'):
                logger.info(f'Cancel requested for task {execution.task_id}')
                execution.cancel_requested = True
                execution.stop_event.set()

    def _wait_for_process(self, execution, process, timeout):
        """Wait for the process, returning 'done', 'timeout' or 'cancelled'."""
        deadline = time.monotonic() + timeout
        while True:
            if execution.cancel_requested:
                return 'cancelled'
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 'timeout'
            try:
                process.wait(timeout=min(remaining, 1.0))
                return 'done'
            except subprocess.TimeoutExpired:
                continue

    def _terminate_process_group(self, process, grace_seconds=CANCEL_GRACE_SECONDS):
        """Kill the whole process group: SIGTERM, then SIGKILL after grace."""
        if process is None or process.poll() is not None:
            return
        try:
            pgid = os.getpgid(process.pid)
        except ProcessLookupError:
            return
        except OSError as exc:
            logger.debug('Could not resolve process group for pid %s: %s', process.pid, exc)
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError as exc:
            logger.debug('SIGTERM to process group failed: %s', exc)
        try:
            process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            logger.warning('Process group did not exit after grace period; sending SIGKILL')
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                return
            process.wait(timeout=5)

    def _run_agent_cli(self, execution, agent_config, instruction, task_name):
        """Run the agent CLI with streaming logs and live cancellation.

        Returns a dict with at least ``status`` ('completed', 'failed' or
        'cancelled'), ``success`` and either ``output`` or ``error``.
        """
        task_id = execution.task_id
        cmd = self._resolve_command(agent_config, instruction, task_name, task_id)
        agent_name = agent_config.get('name') or 'unknown'
        timeout = int(agent_config.get('timeout_seconds') or DEFAULT_TIMEOUT_SECONDS)

        if not cmd:
            msg = f'No CLI command configured for agent {agent_name}'
            logger.error(msg)
            self.send_log(task_id, 'error', msg)
            return {'success': False, 'status': 'failed', 'error': msg}

        executable = cmd[0]
        if not shutil.which(executable):
            msg = f'CLI not found: {executable}'
            logger.error(msg)
            self.send_log(task_id, 'error', msg, command=' '.join(cmd), exit_code=127)
            return {'success': False, 'status': 'failed', 'error': msg}

        try:
            logger.info(f'Running: {" ".join(cmd)}')
            self.send_log(task_id, 'info', f'Running: {" ".join(cmd)}', command=' '.join(cmd))

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            msg = f'Failed to start command: {exc}'
            logger.error(msg)
            self.send_log(task_id, 'error', msg, command=' '.join(cmd), exit_code=126)
            return {'success': False, 'status': 'failed', 'error': msg}

        execution.process = process

        buffer = _LogBuffer(
            lambda level, message: self.send_log(task_id, level, message),
            flush_interval=LOG_FLUSH_INTERVAL,
            flush_lines=LOG_FLUSH_LINES,
        )
        execution.log_buffer = buffer
        buffer.start()
        self._start_log_readers(execution, process, buffer)

        status_thread = threading.Thread(
            target=self._status_poller,
            args=(execution, timeout),
            name=f'odoo-status-{task_id}',
            daemon=True,
        )
        status_thread.start()

        outcome = self._wait_for_process(execution, process, timeout)

        # Stream any lines produced just before the process exited.
        buffer.flush()

        if outcome == 'cancelled' or execution.cancel_requested:
            self._terminate_process_group(process)
            try:
                self.ack_cancel(task_id)
            except Exception as exc:  # pragma: no cover - best effort ack
                logger.warning('Failed to acknowledge cancellation for task %s: %s', task_id, exc)
            buffer.stop()
            return {'success': False, 'status': 'cancelled', 'error': 'Execution cancelled'}

        if outcome == 'timeout':
            self._terminate_process_group(process)
            buffer.stop()
            error = f'Task timed out after {timeout} seconds'
            logger.error(f'Task {task_id} {error}')
            self.send_log(task_id, 'error', f'Task failed: {error}', exit_code=-1)
            return {'success': False, 'status': 'failed', 'error': error}

        for thread in execution.reader_threads:
            thread.join(timeout=5)
        buffer.stop()

        returncode = process.returncode
        with execution._stdout_lock:
            output = '\n'.join(execution.stdout_lines).rstrip()

        if returncode == 0:
            self.send_log(task_id, 'info', f'Exit code: {returncode}', exit_code=returncode)
            return {'success': True, 'status': 'completed', 'output': output}
        self.send_log(task_id, 'error', f'Exit code: {returncode}', exit_code=returncode)
        return {'success': False, 'status': 'failed', 'error': output or f'Exit code: {returncode}'}

    def _extract_agent_config(self, task):
        """Return Odoo agent config with legacy task fields as fallback."""
        agent = task.get('agent') if isinstance(task.get('agent'), dict) else {}
        return {
            'name': _first_present(agent.get('name'), task.get('agent_name')),
            'engine': _first_present(agent.get('engine'), task.get('agent_engine')),
            'cli_command': _first_present(agent.get('cli_command'), task.get('cli_command')),
            'timeout_seconds': _first_present(agent.get('timeout_seconds'), task.get('timeout_seconds')),
            'model': _first_present(agent.get('model'), task.get('model')),
            'instructions': _first_present(agent.get('instructions'), task.get('agent_instructions')),
            'skills': _first_present(agent.get('skills'), task.get('skills')),
            'mcp_servers': _first_present(agent.get('mcp_servers'), task.get('mcp_servers')),
        }

    def _build_instruction(self, task_name, task_prompt, agent_config, conversation=None, source='task'):
        """Build the instruction sent to the external CLI."""
        if source == 'chat':
            sections = []
            if task_prompt:
                sections.append(f'User message:\n{task_prompt}')
        else:
            sections = [f'Task:\n{task_name}']
            if task_prompt:
                sections.append(f'Prompt:\n{task_prompt}')
        if conversation:
            sections.append(f'Conversation:\n{self._format_conversation(conversation)}')
        if agent_config.get('instructions'):
            sections.append(f'Agent instructions:\n{agent_config["instructions"]}')
        if agent_config.get('skills'):
            sections.append(f'Skills:\n{self._format_config_value(agent_config["skills"])}')
        if agent_config.get('mcp_servers'):
            sections.append(f'MCP servers:\n{self._format_config_value(agent_config["mcp_servers"])}')
        return '\n\n'.join(sections)

    def _format_config_value(self, value):
        if isinstance(value, str):
            return value
        return json.dumps(value, indent=2, sort_keys=True)

    def _format_conversation(self, conversation):
        lines = []
        for message in conversation[-20:]:
            if not isinstance(message, dict):
                continue
            author = message.get('author_type') or 'unknown'
            content = message.get('content') or ''
            if content:
                lines.append(f'{author}: {content}')
        return '\n'.join(lines)

    def _split_cli_command(self, cli_command):
        """Split a configured CLI command into argv tokens."""
        return shlex.split(cli_command, posix=True)

    def _render_cli_tokens(self, tokens, template_values):
        """Replace placeholders after splitting so long values remain one argv item."""
        rendered = []
        for token in tokens:
            for placeholder, value in template_values.items():
                token = token.replace(placeholder, value)
            rendered.append(token)
        return rendered

    def _resolve_command(self, agent_config, instruction, task_name, task_id):
        """Resolve configured command first, then legacy engine/name fallbacks."""
        cli_command = agent_config.get('cli_command')
        model = agent_config.get('model') or ''
        engine = (agent_config.get('engine') or '').lower()
        agent_name = agent_config.get('name') or 'unknown'

        template_values = {
            '{instruction}': instruction,
            '{task_name}': task_name,
            '{task_id}': str(task_id or ''),
            '{model}': model,
        }

        if cli_command:
            tokens = self._split_cli_command(cli_command)
            cmd = self._render_cli_tokens(tokens, template_values)
            if '{instruction}' not in cli_command and '{task_name}' not in cli_command:
                cmd.append(instruction)
            return cmd

        cli_map = {
            'hermes': ['hermes', 'run', '--task', task_name, '--context', instruction],
            'opencode': ['opencode', 'run', instruction],
            'openclaw': ['openclaw', 'agent', '--task', task_name, '--context', instruction],
        }

        legacy_key = None
        for key in cli_map:
            if key == engine or key in agent_name.lower():
                legacy_key = key
                break

        if not legacy_key:
            return None

        cmd = list(cli_map[legacy_key])
        if model and legacy_key in {'opencode', 'openclaw'}:
            cmd.extend(['--model', model])
        return cmd


    def _heartbeat_loop(self):
        """Send heartbeats on every poll interval in its own thread.

        Running off the poll loop means heartbeats keep arriving during long
        executions, so Odoo never marks a live runtime stale.
        """
        while not self._heartbeat_stop.wait(self.poll_interval):
            try:
                self.send_heartbeat()
            except Exception:
                logger.exception('Heartbeat failed')

    def shutdown(self, timeout=10):
        """Stop the heartbeat thread and drain the execution pool."""
        self._heartbeat_stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=2)
        if self._executor is not None:
            self._executor.shutdown(wait=True)

    def run(self):
        """Main loop: heartbeat in its own thread + poll + offloaded execution."""
        logger.info(f'Starting Odoo Agent Runtime: {self.name}')
        logger.info(f'Connecting to: {self.odoo_url}')

        if not self._bootstrap_database_session():
            logger.error(
                'Cannot start runtime because ODOO_DATABASE bootstrap failed. '
                'Verify the database name and Odoo access; this is not an API key error.'
            )
            return False

        # Initial heartbeat doubles as a connection check before the loop.
        if not self.send_heartbeat():
            logger.error('Failed to connect to Odoo. Check URL and API key.')
            return False

        logger.info('Connected to Odoo. Starting poll loop...')
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name='odoo-heartbeat', daemon=True
        )
        self._heartbeat_thread.start()

        while True:
            try:
                tasks = self.poll_tasks()
                if tasks:
                    logger.info(f'Found {len(tasks)} pending execution(s)')

                for task in tasks:
                    self.execute_task(task)

                self._prune_active_tasks()
                time.sleep(self.poll_interval)

            except KeyboardInterrupt:
                logger.info('Shutting down...')
                break
            except Exception as e:
                logger.exception(f'Error in poll loop: {e}')
                time.sleep(self.poll_interval * 2)

        self.shutdown()
        return True


def setup_logging(verbose=False):
    """Configure logging."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )


def load_runtime_dotenv(dotenv_path=None):
    """Load runtime configuration without expanding dollar expressions."""
    return load_dotenv(dotenv_path=dotenv_path, interpolate=False)


def main():
    load_runtime_dotenv()

    parser = argparse.ArgumentParser(description='Odoo Agent Runtime Daemon')
    parser.add_argument('--odoo-url', default=os.getenv('ODOO_URL', 'http://localhost:8069'),
                        help='Odoo instance URL')
    parser.add_argument('--odoo-database', default=os.getenv('ODOO_DATABASE', ''),
                        help='Optional Odoo database for multi-database instances')
    parser.add_argument('--api-key', default=os.getenv('API_KEY', ''),
                        help='Runtime API key')
    parser.add_argument('--name', default=os.getenv('RUNTIME_NAME', get_hostname()),
                        help='Runtime name')
    parser.add_argument('--poll-interval', type=int, default=int(os.getenv('POLL_INTERVAL', '10')),
                        help='Poll interval in seconds')
    parser.add_argument('--max-concurrent', type=int,
                        default=int(os.getenv('MAX_CONCURRENT', str(MAX_CONCURRENT))),
                        help='Maximum concurrent agent executions (default: %(default)s)')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Verbose logging')
    args = parser.parse_args()

    setup_logging(args.verbose)

    if not args.api_key:
        logger.error('API key is required. Set API_KEY env var or pass --api-key.')
        sys.exit(1)

    runtime = OdooAgentRuntime(
        odoo_url=args.odoo_url,
        api_key=args.api_key,
        name=args.name,
        poll_interval=args.poll_interval,
        max_concurrent=args.max_concurrent,
        database=args.odoo_database,
    )

    success = runtime.run()
    sys.exit(0 if success else 1)


if __name__ == '__main__':
    main()
