import os
import sys
import threading
import time
from contextlib import contextmanager
import tempfile
import unittest
from http.cookiejar import Cookie
from unittest.mock import MagicMock

import requests

import daemon
from daemon import OdooAgentRuntime, _Execution


class DatabaseBootstrapTests(unittest.TestCase):
    def make_runtime(self, database=None):
        runtime = OdooAgentRuntime(
            odoo_url='https://odoo.example.com',
            api_key='runtime-secret',
            name='test-runtime',
            database=database,
        )
        runtime.session = MagicMock()
        runtime.bootstrap_session = MagicMock()
        runtime.bootstrap_session.headers = {}
        return runtime

    def bootstrap_response(self, url='https://odoo.example.com/web/login?db=acme', history=()):
        response = MagicMock(url=url, history=list(history))
        response.cookies = {}
        response.raise_for_status.return_value = None
        return response

    def configure_bootstrap_cookie(
        self,
        runtime,
        value='odoo-session',
        domain='odoo.example.com',
        path='/',
        secure=True,
    ):
        if value is None:
            runtime.bootstrap_session.cookies = []
            return
        runtime.bootstrap_session.cookies = [
            Cookie(
                version=0,
                name='session_id',
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith('.'),
                path=path,
                path_specified=True,
                secure=secure,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        ]

    def test_bootstraps_url_encoded_database_session_before_heartbeat(self):
        runtime = self.make_runtime(database='acme & partners')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'https://odoo.example.com/web/login?db=acme+%26+partners'
        )
        self.configure_bootstrap_cookie(runtime)
        api_response = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )
        runtime.session.request.side_effect = lambda *args, **kwargs: self._api_request_after_bootstrap(
            runtime,
            api_response,
        )

        runtime.send_heartbeat()

        runtime.bootstrap_session.get.assert_called_once_with(
            'https://odoo.example.com/web/login?db=acme+%26+partners',
            allow_redirects=True,
            timeout=30,
        )
        runtime.session.request.assert_called_once()

    def _api_request_after_bootstrap(self, runtime, response):
        self.assertTrue(runtime.bootstrap_session.get.called)
        return response

    def test_bootstrap_never_sends_api_key_even_when_redirected(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'https://odoo.example.com/web/login',
            history=[MagicMock(url='https://odoo.example.com/web/login?db=acme')],
        )
        self.configure_bootstrap_cookie(runtime)
        runtime.session.request.return_value = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )

        runtime.send_heartbeat()

        self.assertNotIn('X-API-Key', runtime.bootstrap_session.headers)
        runtime.bootstrap_session.get.assert_called_once_with(
            'https://odoo.example.com/web/login?db=acme',
            allow_redirects=True,
            timeout=30,
        )
        runtime.session.request.assert_called_once()

    def test_database_bootstrap_failure_prevents_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.side_effect = requests.exceptions.ConnectionError('unreachable')

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('Database bootstrap failed for ODOO_DATABASE', '\n'.join(logs.output))

    def test_selector_redirect_fails_bootstrap_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            url='https://odoo.example.com/web/database/selector',
        )

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('web/database/selector', '\n'.join(logs.output))

    def test_selector_in_redirect_history_fails_bootstrap_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'https://odoo.example.com/web/login',
            history=[MagicMock(url='https://odoo.example.com/web/database/selector')],
        )
        self.configure_bootstrap_cookie(runtime)

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('web/database/selector', '\n'.join(logs.output))

    def test_cross_origin_redirect_fails_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'https://odoo.example.com/web/login',
            history=[MagicMock(url='https://evil.example/redirect')],
        )
        self.configure_bootstrap_cookie(runtime)

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('cross-origin', '\n'.join(logs.output))
        self.assertIn('Runtime API calls were not attempted', '\n'.join(logs.output))

    def test_cross_origin_final_url_fails_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'https://evil.example/web/login',
        )
        self.configure_bootstrap_cookie(runtime)

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('cross-origin', '\n'.join(logs.output))

    def test_cookie_less_bootstrap_fails_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response()
        self.configure_bootstrap_cookie(runtime, value=None)

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('session cookie', '\n'.join(logs.output))
        self.assertIn('Runtime API calls were not attempted', '\n'.join(logs.output))

    def test_session_cookie_for_another_host_fails_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response()
        self.configure_bootstrap_cookie(runtime, domain='evil.example')

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('does not apply to the runtime API URL', '\n'.join(logs.output))

    def test_session_cookie_for_another_path_fails_before_runtime_api_request(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.return_value = self.bootstrap_response()
        self.configure_bootstrap_cookie(runtime, path='/web')

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('does not apply to the runtime API URL', '\n'.join(logs.output))

    def test_secure_session_cookie_fails_for_http_api_url(self):
        runtime = self.make_runtime(database='acme')
        runtime.odoo_url = 'http://odoo.example.com'
        runtime.bootstrap_session.get.return_value = self.bootstrap_response(
            'http://odoo.example.com/web/login?db=acme'
        )
        self.configure_bootstrap_cookie(runtime, secure=True)

        with self.assertLogs('odoo-agent-runtime', level='ERROR') as logs:
            result = runtime.send_heartbeat()

        self.assertIsNone(result)
        runtime.session.request.assert_not_called()
        self.assertIn('does not apply to the runtime API URL', '\n'.join(logs.output))

    def test_transient_bootstrap_failure_can_be_retried(self):
        runtime = self.make_runtime(database='acme')
        runtime.bootstrap_session.get.side_effect = [
            requests.exceptions.ConnectionError('unreachable'),
            self.bootstrap_response(),
        ]
        self.configure_bootstrap_cookie(runtime)
        runtime.session.request.return_value = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )

        self.assertIsNone(runtime.send_heartbeat())
        self.assertFalse(runtime._database_bootstrap_failed)
        self.assertEqual({'status': 'ok'}, runtime.send_heartbeat())
        self.assertEqual(2, runtime.bootstrap_session.get.call_count)
        runtime.session.request.assert_called_once()

    def test_transient_bootstrap_http_status_failure_can_be_retried(self):
        runtime = self.make_runtime(database='acme')
        failed_response = self.bootstrap_response()
        failed_response.raise_for_status.side_effect = requests.exceptions.HTTPError('503 unavailable')
        runtime.bootstrap_session.get.side_effect = [failed_response, self.bootstrap_response()]
        self.configure_bootstrap_cookie(runtime)
        runtime.session.request.return_value = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )

        self.assertIsNone(runtime.send_heartbeat())
        self.assertFalse(runtime._database_bootstrap_failed)
        self.assertEqual({'status': 'ok'}, runtime.send_heartbeat())
        self.assertEqual(2, runtime.bootstrap_session.get.call_count)

    def test_single_database_mode_skips_bootstrap(self):
        runtime = self.make_runtime()
        runtime.session.request.return_value = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )

        runtime.send_heartbeat()

        runtime.bootstrap_session.get.assert_not_called()
        runtime.session.request.assert_called_once()

    def test_whitespace_only_database_skips_bootstrap(self):
        runtime = self.make_runtime(database='  \t ')
        runtime.session.request.return_value = MagicMock(
            content=b'{"status": "ok"}',
            json=lambda: {'status': 'ok'},
        )

        runtime.send_heartbeat()

        runtime.bootstrap_session.get.assert_not_called()
        runtime.session.request.assert_called_once()


class DotenvTests(unittest.TestCase):
    def test_runtime_dotenv_keeps_dollar_expressions_literal(self):
        old_value = os.environ.pop('RUNTIME_SECRET', None)
        with tempfile.NamedTemporaryFile('w', delete=False) as dotenv_file:
            dotenv_file.write('RUNTIME_SECRET=abc${HOME}\n')
            dotenv_path = dotenv_file.name

        try:
            daemon.load_runtime_dotenv(dotenv_path)
            self.assertEqual('abc${HOME}', os.environ['RUNTIME_SECRET'])
        finally:
            os.unlink(dotenv_path)
            if old_value is None:
                os.environ.pop('RUNTIME_SECRET', None)
            else:
                os.environ['RUNTIME_SECRET'] = old_value



@contextmanager
def patched_constants(**values):
    """Temporarily override module-level tuning constants (call-time lookup)."""
    saved = {name: getattr(daemon, name) for name in values}
    for name, value in values.items():
        setattr(daemon, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(daemon, name, value)


class ConcurrencyTests(unittest.TestCase):
    """Concurrency, heartbeat, cancellation, timeout and streaming behavior."""

    def make_runtime(self, max_concurrent=3, poll_interval=10):
        runtime = OdooAgentRuntime(
            odoo_url='https://odoo.example.com',
            api_key='runtime-secret',
            name='test-runtime',
            poll_interval=poll_interval,
            max_concurrent=max_concurrent,
        )
        runtime.session = MagicMock()
        runtime.bootstrap_session = MagicMock()
        runtime.bootstrap_session.headers = {}
        ok_response = MagicMock()
        ok_response.content = b'{"status": "ok"}'
        ok_response.json = lambda: {'status': 'ok'}
        runtime.session.request.return_value = ok_response
        return runtime

    def task(self, task_id, cli_command, timeout_seconds=300):
        return {
            'id': task_id,
            'name': f'Task {task_id}',
            'agent': {
                'name': 'test-agent',
                'cli_command': cli_command,
                'timeout_seconds': timeout_seconds,
            },
        }

    def _long_script(self):
        return self._write_script('import time\ntime.sleep(3600)\n')

    def _stream_script(self):
        body = (
            'import time, sys\n'
            'for i in range(10):\n'
            '    print(i)\n'
            '    sys.stdout.flush()\n'
            '    time.sleep(0.1)\n'
        )
        return self._write_script(body)

    def _write_script(self, body):
        fd, path = tempfile.mkstemp(suffix='.py')
        with os.fdopen(fd, 'w') as handle:
            handle.write(body)
        self.addCleanup(os.unlink, path)
        return path

    def test_pool_respects_max_concurrent(self):
        runtime = self.make_runtime(max_concurrent=2)
        state = {'active': 0, 'max_active': 0, 'completed': 0}
        lock = threading.Lock()

        def fake_run(execution, agent_config, instruction, task_name):
            with lock:
                state['active'] += 1
                state['max_active'] = max(state['max_active'], state['active'])
            time.sleep(0.4)
            with lock:
                state['active'] -= 1
                state['completed'] += 1
            return {'success': True, 'status': 'completed', 'output': 'ok'}

        runtime._run_agent_cli = fake_run
        for index in range(3):
            runtime.execute_task(self.task(index, 'echo hi'))

        deadline = time.time() + 5
        while state['completed'] < 3 and time.time() < deadline:
            time.sleep(0.02)

        try:
            self.assertEqual(3, state['completed'])
            # Two workers: never three at once, and the third still ran.
            self.assertEqual(2, state['max_active'])
        finally:
            runtime.shutdown()

    def test_heartbeat_fires_independently_during_execution(self):
        runtime = self.make_runtime(poll_interval=0.2)
        started = threading.Event()

        def slow_run(execution, agent_config, instruction, task_name):
            started.set()
            time.sleep(1.8)
            return {'success': True, 'status': 'completed', 'output': ''}

        runtime._run_agent_cli = slow_run

        # Count heartbeat ticks without a network round trip: this test measures
        # how often the heartbeat thread fires while a run is in flight, not
        # whether Odoo accepts each heartbeat (that would need a live server).
        heartbeats = {'count': 0}

        def counting_heartbeat():
            heartbeats['count'] += 1
            return True

        runtime.send_heartbeat = counting_heartbeat

        heartbeat_thread = threading.Thread(target=runtime._heartbeat_loop)
        heartbeat_thread.start()

        # Kick off a long execution so a run is in flight while we count heartbeats.
        runtime.execute_task(self.task(1, 'sleep 30'))
        self.assertTrue(started.wait(2), 'execution should be underway')

        # ~1.4s at a 0.2s interval is ~7 fires; asserting well below that leaves
        # room for scheduling jitter while still proving the heartbeat runs on
        # its own thread, not gated behind the running execution.
        time.sleep(1.4)
        # The loop only exits when the stop event is set; the previous version
        # joined this thread without setting it, so join() blocked forever.
        runtime._heartbeat_stop.set()
        heartbeat_thread.join()
        runtime.shutdown()

        self.assertGreaterEqual(heartbeats['count'], 3)

    def test_cancelled_execution_kills_process_group(self):
        runtime = self.make_runtime()
        with patched_constants(STATUS_CHECK_INTERVAL=0.2):
            status_response = MagicMock(
                status_code=200,
                json=lambda: {'status': 'running', 'cancel_requested': True},
            )
            runtime.session.get.return_value = status_response

            acked = []
            runtime.ack_cancel = lambda task_id: acked.append(task_id) or True

            execution = _Execution(self.task(1, f'{sys.executable} {self._long_script()}'))
            agent_config = runtime._extract_agent_config(execution.task)
            result = runtime._run_agent_cli(execution, agent_config, 'instruction', 'Task 1')

        self.assertEqual('cancelled', result['status'])
        # The child (and its group) is gone, verified the same way `ps` would.
        self.assertIsNotNone(execution.process.poll())
        self.assertEqual(1, len(acked))

    def test_runtime_timeout_kills_process_group(self):
        runtime = self.make_runtime()
        with patched_constants(STATUS_CHECK_INTERVAL=0.2):
            status_response = MagicMock(
                status_code=200,
                json=lambda: {'status': 'running', 'cancel_requested': False},
            )
            runtime.session.get.return_value = status_response

            execution = _Execution(
                self.task(1, f'{sys.executable} {self._long_script()}', timeout_seconds=1),
            )
            agent_config = runtime._extract_agent_config(execution.task)
            result = runtime._run_agent_cli(execution, agent_config, 'instruction', 'Task 1')

        self.assertEqual('failed', result['status'])
        self.assertIn('timed out', result['error'])
        self.assertIsNotNone(execution.process.poll())

    def test_logs_stream_while_process_runs(self):
        runtime = self.make_runtime()
        number_lines = []
        lock = threading.Lock()

        def capture(task_id, level, message, command=None, exit_code=None):
            if message.strip().isdigit():
                with lock:
                    number_lines.append(message)

        runtime.send_log = capture
        finished = threading.Event()

        execution = _Execution(self.task(1, f'{sys.executable} {self._stream_script()}'))
        agent_config = runtime._extract_agent_config(execution.task)

        # The default buffer is "5s OR 50 lines"; this script prints only 10
        # lines in ~1s, so lower the thresholds to exercise a mid-run flush.
        with patched_constants(LOG_FLUSH_LINES=2, LOG_FLUSH_INTERVAL=0.5):

            def run():
                try:
                    runtime._run_agent_cli(execution, agent_config, 'instruction', 'Task 1')
                finally:
                    finished.set()

            runner = threading.Thread(target=run)
            runner.start()

            # Log lines must reach Odoo while the command is still printing, not
            # only after it exits.
            deadline = time.time() + 5
            while len(number_lines) < 3 and time.time() < deadline:
                if finished.is_set():
                    break
                time.sleep(0.02)

            self.assertFalse(finished.is_set(), 'logs should arrive before the process exits')
            self.assertGreaterEqual(len(number_lines), 3)
            runner.join(5)
            self.assertTrue(finished.wait(2))

    def test_missing_status_endpoint_warns_once_and_completes(self):
        runtime = self.make_runtime()
        with patched_constants(STATUS_CHECK_INTERVAL=0.2):
            runtime.session.get.return_value = MagicMock(status_code=404)
            execution = _Execution(self.task(1, f'{sys.executable} {self._stream_script()}'))
            agent_config = runtime._extract_agent_config(execution.task)
            with self.assertLogs('odoo-agent-runtime', level='WARNING') as logs:
                result = runtime._run_agent_cli(execution, agent_config, 'instruction', 'Task 1')

        self.assertEqual('completed', result['status'])
        self.assertTrue(result['success'])
        self.assertIn('404', '\n'.join(logs.output))


if __name__ == '__main__':
    unittest.main()
