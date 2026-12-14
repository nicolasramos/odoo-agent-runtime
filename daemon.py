#!/usr/bin/env python3
"""
Odoo Agent Runtime Daemon

Connects to an Odoo instance, polls for pending executions assigned to its agents,
and executes them via the agent CLI configured by Odoo.

Usage:
    python daemon.py --odoo-url https://odoo.example.com --api-key <key> --name my-runtime
"""

import argparse
import glob
import json
import logging
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from urllib.parse import urlencode, urlparse

import requests
from dotenv import load_dotenv

logger = logging.getLogger('odoo-agent-runtime')


DEFAULT_TIMEOUT_SECONDS = 600
ODOO_SESSION_COOKIE = 'session_id'
# {agent_config_file}: prefix shared by _write_agent_config_file (to name
# each one) and _sweep_stale_agent_config_files (to find leftovers from a
# daemon killed before its own finally block could delete one).
AGENT_CONFIG_FILE_PREFIX = 'odoo-agent-config-'
AGENT_CONFIG_FILE_MAX_AGE_SECONDS = 3600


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

    def execute_task(self, task):
        """Execute a task using the configured agent CLI."""
        task_id = task['id']
        task_name = task.get('name') or task.get('task_name') or f'Execution {task_id}'
        task_source = task.get('source') or 'task'
        task_prompt = _first_present(task.get('prompt'), task.get('description'), task.get('task_description'), '')
        agent_config = self._extract_agent_config(task)
        agent_name = agent_config.get('name') or task.get('agent_name') or 'unknown'
        conversation = task.get('conversation') if isinstance(task.get('conversation'), list) else []

        logger.info(f'Starting task {task_id}: {task_name} (agent: {agent_name})')
        self.send_log(task_id, 'info', f'Starting task: {task_name}', command='init')

        if not self.start_task(task_id):
            logger.error(f'Failed to start task {task_id}')
            self.send_log(task_id, 'error', 'Failed to start task', command='start')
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

            result = self._run_agent_cli(agent_config, instruction, task_name, task_id)

            if result['success']:
                output = result.get('output') or ''
                self.send_log(task_id, 'info', 'Task completed successfully', exit_code=0)
                self.complete_task(task_id, 'completed', result_text=output)
                logger.info(f'Task {task_id} completed successfully')
            else:
                error = result.get('error') or 'Unknown execution error'
                self.send_log(task_id, 'error', f'Task failed: {error}', exit_code=1)
                self.complete_task(task_id, 'failed', error=error)
                logger.error(f'Task {task_id} failed: {error}')

        except Exception as e:
            logger.exception(f'Task {task_id} crashed')
            self.send_log(task_id, 'error', f'Task crashed: {str(e)}', exit_code=-1)
            self.complete_task(task_id, 'failed', error=str(e))

    def _extract_agent_config(self, task):
        """Return Odoo agent config with legacy task fields as fallback.

        ``agent`` itself is included untouched under its own key: Odoo's
        ``odoo.agent.to_runtime_config()`` carries more than the handful of
        fields picked out below (for instance ``workspace_enabled``, added by
        odoo_agent_runtime_profile, or ``repositories``/``social_networks``,
        added by other installed modules) -- fields this method has no way to
        anticipate, since any module can extend that payload. A CLI that only
        reads the named keys below sees no difference; one that reads
        ``{agent_config_file}`` (see _write_agent_config_file) gets the whole
        thing.
        """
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
            'agent': agent,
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

    def _write_agent_config_file(self, agent_config):
        """Write *agent_config* as JSON to a fresh temp file, return its path.

        ``agent_config`` already carries the structured data a CLI needs
        (instructions, ``skills`` in Odoo's own order, ``mcp_servers`` --
        which, depending on how the agent's MCP servers are configured in
        Odoo, may carry a secret in their own ``environment``) before
        ``_build_instruction`` flattens it into one text block below. A CLI
        that wants the structure instead of the flattened text reads this file
        rather than re-parsing the instruction string. The caller
        (``_run_agent_cli``) is responsible for deleting it once the command
        has finished, success or failure.

        ``NamedTemporaryFile`` opens through ``mkstemp``, which creates the
        file ``0600`` (owner read/write only) regardless of umask, and with
        an unpredictable name -- no other local user, and nothing guessing
        the path, can read it while it exists.
        """
        handle = tempfile.NamedTemporaryFile(
            mode='w', suffix='.json', prefix=AGENT_CONFIG_FILE_PREFIX, delete=False,
        )
        try:
            json.dump(agent_config, handle)
        except Exception:
            handle.close()
            os.remove(handle.name)
            raise
        else:
            handle.close()
        return handle.name

    def _sweep_stale_agent_config_files(self, max_age_seconds=AGENT_CONFIG_FILE_MAX_AGE_SECONDS):
        """Remove leftover agent-config temp files from a previous, killed run.

        ``_run_agent_cli`` always deletes its own file in a ``finally`` block,
        but a daemon killed with SIGKILL between writing one and reaching that
        ``finally`` has no chance to run it -- called once at startup
        (``run()``) so such files do not accumulate across restarts.
        """
        pattern = os.path.join(tempfile.gettempdir(), f'{AGENT_CONFIG_FILE_PREFIX}*.json')
        now = time.time()
        for path in glob.glob(pattern):
            try:
                if now - os.path.getmtime(path) > max_age_seconds:
                    os.remove(path)
                    logger.info('Removed stale agent config file from a previous run: %s', path)
            except OSError as exc:
                logger.debug('Could not sweep stale agent config file %s: %s', path, exc)

    def _resolve_command(self, agent_config, instruction, task_name, task_id):
        """Resolve configured command first, then legacy engine/name fallbacks.

        Returns ``(cmd, config_file_path)``: *cmd* is the argv list (or
        ``None`` if nothing could be resolved), *config_file_path* is the path
        written by ``_write_agent_config_file`` when ``cli_command`` uses
        ``{agent_config_file}``, or ``None`` when it does not -- the caller
        only needs to clean up a file that was actually created.
        """
        cli_command = agent_config.get('cli_command')
        model = agent_config.get('model') or ''
        engine = (agent_config.get('engine') or '').lower()
        agent_name = agent_config.get('name') or 'unknown'

        if cli_command:
            # Split first: a malformed cli_command (unbalanced quotes) makes
            # shlex.split raise before anything has touched disk, so there is
            # never a config file to clean up for a command that was never
            # going to run anyway.
            tokens = self._split_cli_command(cli_command)

            config_file_path = None
            if '{agent_config_file}' in cli_command:
                config_file_path = self._write_agent_config_file(agent_config)

            template_values = {
                '{instruction}': instruction,
                '{task_name}': task_name,
                '{task_id}': str(task_id or ''),
                '{model}': model,
                '{agent_config_file}': config_file_path or '',
            }
            cmd = self._render_cli_tokens(tokens, template_values)
            if '{instruction}' not in cli_command and '{task_name}' not in cli_command:
                cmd.append(instruction)
            return cmd, config_file_path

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
            return None, None

        cmd = list(cli_map[legacy_key])
        if model and legacy_key in {'opencode', 'openclaw'}:
            cmd.extend(['--model', model])
        return cmd, None

    def _run_agent_cli(self, agent_config, instruction, task_name, task_id=None):
        """Run the agent CLI and return success/error state."""
        agent_name = agent_config.get('name') or 'unknown'
        timeout = int(agent_config.get('timeout_seconds') or DEFAULT_TIMEOUT_SECONDS)

        # Resolved inside the try/finally, not before it: should anything here
        # ever raise after a config file was already written, config_file_path
        # is still in scope and the finally below still cleans it up.
        config_file_path = None
        try:
            cmd, config_file_path = self._resolve_command(agent_config, instruction, task_name, task_id)
            if not cmd:
                msg = f'No CLI command configured for agent {agent_name}'
                logger.error(msg)
                if task_id:
                    self.send_log(task_id, 'error', msg)
                return {'success': False, 'error': msg}

            executable = cmd[0]
            if not shutil.which(executable):
                msg = f'CLI not found: {executable}'
                logger.error(msg)
                if task_id:
                    self.send_log(task_id, 'error', msg, command=' '.join(cmd), exit_code=127)
                return {'success': False, 'error': msg}

            try:
                logger.info(f'Running: {" ".join(cmd)}')
                if task_id:
                    self.send_log(task_id, 'info', f'Running: {" ".join(cmd)}', command=' '.join(cmd))

                process = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    check=False,
                )

                stdout_text = process.stdout.rstrip()
                stderr_text = process.stderr.rstrip()

                if stdout_text and task_id:
                    for line in stdout_text.splitlines():
                        self.send_log(task_id, 'info', line)
                if stderr_text and task_id:
                    for line in stderr_text.splitlines():
                        level = 'warn' if 'warn' in line.lower() else 'error'
                        self.send_log(task_id, level, line)

                if task_id:
                    level = 'info' if process.returncode == 0 else 'error'
                    self.send_log(task_id, level, f'Exit code: {process.returncode}', exit_code=process.returncode)

                if process.returncode == 0:
                    return {'success': True, 'output': stdout_text}
                return {'success': False, 'error': stderr_text or f'Exit code: {process.returncode}'}

            except subprocess.TimeoutExpired:
                return {'success': False, 'error': f'Task timed out after {timeout} seconds'}
        finally:
            # Written fresh for this one execution (_write_agent_config_file):
            # nothing it carries should outlive the command that read it.
            if config_file_path:
                try:
                    os.remove(config_file_path)
                except OSError:
                    logger.debug('Could not remove agent config file %s', config_file_path, exc_info=True)

    def run(self):
        """Main loop: heartbeat + poll + execute."""
        logger.info(f'Starting Odoo Agent Runtime: {self.name}')
        logger.info(f'Connecting to: {self.odoo_url}')
        self._sweep_stale_agent_config_files()

        if not self._bootstrap_database_session():
            logger.error(
                'Cannot start runtime because ODOO_DATABASE bootstrap failed. '
                'Verify the database name and Odoo access; this is not an API key error.'
            )
            return False

        if not self.send_heartbeat():
            logger.error('Failed to connect to Odoo. Check URL and API key.')
            return False

        logger.info('Connected to Odoo. Starting poll loop...')

        while True:
            try:
                self.send_heartbeat()
                tasks = self.poll_tasks()
                if tasks:
                    logger.info(f'Found {len(tasks)} pending execution(s)')

                # Build the set of current task IDs from the single poll result.
                current_ids = {task['id'] for task in tasks}

                for task in tasks:
                    task_id = task['id']
                    if task_id not in self.active_tasks:
                        self.active_tasks[task_id] = task
                        self.execute_task(task)

                # Reuse the same poll result to prune stale active_tasks.
                self.active_tasks = {
                    tid: t for tid, t in self.active_tasks.items()
                    if t['id'] in current_ids
                }

                time.sleep(self.poll_interval)

            except KeyboardInterrupt:
                logger.info('Shutting down...')
                break
            except Exception as e:
                logger.exception(f'Error in main loop: {e}')
                time.sleep(self.poll_interval * 2)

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
        database=args.odoo_database,
    )

    success = runtime.run()
    sys.exit(0 if success else 1)


if __name__ == '__main__':
    main()
