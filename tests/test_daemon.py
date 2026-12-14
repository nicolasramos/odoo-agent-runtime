import glob
import json
import os
import tempfile
import time
import unittest
from http.cookiejar import Cookie
from unittest.mock import MagicMock

import requests

import daemon
from daemon import OdooAgentRuntime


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


class ExtractAgentConfigTests(unittest.TestCase):

    def setUp(self):
        self.runtime = OdooAgentRuntime(
            odoo_url='https://odoo.example.com', api_key='k', name='r',
        )

    def test_the_full_agent_payload_survives_under_its_own_key(self):
        # odoo.agent.to_runtime_config() carries more than the few fields this
        # method picks out by name -- fields added by any installed module
        # (workspace_enabled, repositories, social_networks...) that this
        # method has no way to anticipate. A CLI reading {agent_config_file}
        # needs all of it, not just the handful of named keys below.
        task = {
            'agent': {
                'name': 'Writer',
                'engine': 'claude',
                'cli_command': 'invitu-agent-engine --config-file {agent_config_file}',
                'timeout_seconds': 1200,
                'model': 'opus',
                'instructions': 'Be helpful.',
                'skills': [{'id': 1, 'name': 'Writing'}],
                'mcp_servers': [{'id': 1, 'name': 'odoo'}],
                'workspace_enabled': True,
                'repositories': [{'name': 'odoo-addons', 'url': 'git@example.com:x.git'}],
            },
        }

        agent_config = self.runtime._extract_agent_config(task)

        self.assertEqual(agent_config['name'], 'Writer')  # named keys: unchanged
        self.assertEqual(agent_config['agent'], task['agent'])  # full payload: new
        self.assertTrue(agent_config['agent']['workspace_enabled'])
        self.assertEqual(agent_config['agent']['repositories'], task['agent']['repositories'])

    def test_named_keys_still_fall_back_to_legacy_task_fields(self):
        # Backward compatibility: older Odoo versions without an 'agent' dict
        # at all must still resolve the named keys from the legacy top-level
        # task fields, same as before this change.
        task = {'agent_name': 'Legacy', 'cli_command': 'opencode run {instruction}'}

        agent_config = self.runtime._extract_agent_config(task)

        self.assertEqual(agent_config['name'], 'Legacy')
        self.assertEqual(agent_config['cli_command'], 'opencode run {instruction}')
        self.assertEqual(agent_config['agent'], {})


class AgentConfigFilePlaceholderTests(unittest.TestCase):
    """{agent_config_file}: only materialized, and only cleaned up, when used."""

    def setUp(self):
        self.runtime = OdooAgentRuntime(
            odoo_url='https://odoo.example.com', api_key='k', name='r',
        )
        self.agent_config = {
            'name': 'Writer',
            'cli_command': 'invitu-agent-engine --execution-id {task_id} '
                           '--config-file {agent_config_file}',
            'instructions': 'Be helpful.',
            'skills': [{'id': 1, 'name': 'Writing', 'category': 'development'}],
            'mcp_servers': [{'id': 1, 'name': 'odoo', 'transport': 'http'}],
        }

    def test_placeholder_is_replaced_with_a_real_file_path(self):
        cmd, config_file_path = self.runtime._resolve_command(
            self.agent_config, instruction='ignored', task_name='Task', task_id=42,
        )
        self.addCleanup(os.remove, config_file_path)
        self.assertIsNotNone(config_file_path)
        self.assertTrue(os.path.isfile(config_file_path))
        self.assertNotIn('{agent_config_file}', cmd)
        self.assertIn(config_file_path, cmd)

    def test_file_content_is_the_full_structured_agent_config(self):
        _, config_file_path = self.runtime._resolve_command(
            self.agent_config, instruction='ignored', task_name='Task', task_id=42,
        )
        self.addCleanup(os.remove, config_file_path)
        with open(config_file_path) as handle:
            written = json.load(handle)
        self.assertEqual(written, self.agent_config)

    def test_no_file_is_written_when_the_placeholder_is_not_used(self):
        agent_config = dict(self.agent_config, cli_command='claude --print {instruction}')
        cmd, config_file_path = self.runtime._resolve_command(
            agent_config, instruction='Do the thing', task_name='Task', task_id=42,
        )
        self.assertIsNone(config_file_path)
        self.assertEqual(cmd, ['claude', '--print', 'Do the thing'])

    def test_run_agent_cli_deletes_the_config_file_after_a_successful_run(self):
        captured = {}
        original_resolve = self.runtime._resolve_command

        def _spying_resolve(*args, **kwargs):
            cmd, config_file_path = original_resolve(*args, **kwargs)
            captured['path'] = config_file_path
            return cmd, config_file_path

        self.runtime._resolve_command = _spying_resolve
        self.agent_config['cli_command'] = (
            f'{os.sys.executable} -c "import sys; sys.exit(0)" {{agent_config_file}}'
        )

        result = self.runtime._run_agent_cli(
            self.agent_config, instruction='ignored', task_name='Task', task_id=None,
        )

        self.assertTrue(result['success'])
        self.assertIsNotNone(captured['path'])
        self.assertFalse(os.path.isfile(captured['path']))

    def test_run_agent_cli_deletes_the_config_file_even_when_the_command_fails(self):
        captured = {}

        original_resolve = self.runtime._resolve_command

        def _spying_resolve(*args, **kwargs):
            cmd, config_file_path = original_resolve(*args, **kwargs)
            captured['path'] = config_file_path
            return cmd, config_file_path

        self.runtime._resolve_command = _spying_resolve
        self.agent_config['cli_command'] = (
            f'{os.sys.executable} -c "import sys; sys.exit(1)" {{agent_config_file}}'
        )

        result = self.runtime._run_agent_cli(
            self.agent_config, instruction='ignored', task_name='Task', task_id=None,
        )

        self.assertFalse(result['success'])
        self.assertIsNotNone(captured['path'])
        self.assertFalse(os.path.isfile(captured['path']))

    def test_file_permissions_are_owner_only(self):
        import stat

        _, config_file_path = self.runtime._resolve_command(
            self.agent_config, instruction='ignored', task_name='Task', task_id=42,
        )
        try:
            mode = stat.S_IMODE(os.stat(config_file_path).st_mode)
            self.assertEqual(mode, 0o600)
        finally:
            os.remove(config_file_path)

    def test_a_malformed_cli_command_never_writes_a_file_at_all(self):
        # shlex.split on unbalanced quotes raises ValueError. It must do so
        # before {agent_config_file} is ever written -- a command that was
        # never going to run should never leave a file to clean up.
        self.agent_config['cli_command'] = 'invitu-agent-engine --config-file "{agent_config_file}'
        pattern = os.path.join(tempfile.gettempdir(), f'{daemon.AGENT_CONFIG_FILE_PREFIX}*.json')
        before = set(glob.glob(pattern))

        with self.assertRaises(ValueError):
            self.runtime._resolve_command(
                self.agent_config, instruction='ignored', task_name='Task', task_id=42,
            )

        after = set(glob.glob(pattern))
        self.assertEqual(after - before, set())

    def test_run_agent_cli_propagates_a_resolve_command_failure_without_a_nameerror(self):
        # _resolve_command is called from inside _run_agent_cli's own
        # try/finally (not before it), with config_file_path pre-initialized
        # to None: if _resolve_command raises before ever assigning it (the
        # only case today -- shlex.split fails before any file is written),
        # the finally block still runs safely instead of raising its own
        # NameError on top of the original exception.
        self.agent_config['cli_command'] = 'invitu-agent-engine --config-file "{agent_config_file}'
        with self.assertRaises(ValueError):
            self.runtime._run_agent_cli(
                self.agent_config, instruction='ignored', task_name='Task', task_id=None,
            )

    def test_a_failed_write_does_not_leave_a_partial_file_behind(self):
        from unittest.mock import patch

        pattern = os.path.join(tempfile.gettempdir(), f'{daemon.AGENT_CONFIG_FILE_PREFIX}*.json')
        before = set(glob.glob(pattern))

        with patch('daemon.json.dump', side_effect=ValueError('not serializable')):
            with self.assertRaises(ValueError):
                self.runtime._write_agent_config_file(self.agent_config)

        after = set(glob.glob(pattern))
        self.assertEqual(after - before, set())


class StaleAgentConfigFileSweepTests(unittest.TestCase):

    def setUp(self):
        self.runtime = OdooAgentRuntime(
            odoo_url='https://odoo.example.com', api_key='k', name='r',
        )

    def _make_file(self, age_seconds):
        handle = tempfile.NamedTemporaryFile(
            mode='w', suffix='.json', prefix=daemon.AGENT_CONFIG_FILE_PREFIX, delete=False,
        )
        handle.write('{}')
        handle.close()
        old_time = time.time() - age_seconds
        os.utime(handle.name, (old_time, old_time))
        return handle.name

    def test_an_old_leftover_file_is_removed(self):
        path = self._make_file(age_seconds=daemon.AGENT_CONFIG_FILE_MAX_AGE_SECONDS + 60)
        self.runtime._sweep_stale_agent_config_files()
        self.assertFalse(os.path.isfile(path))

    def test_a_fresh_file_is_left_alone(self):
        path = self._make_file(age_seconds=5)
        try:
            self.runtime._sweep_stale_agent_config_files()
            self.assertTrue(os.path.isfile(path))
        finally:
            os.remove(path)

    def test_a_file_not_matching_the_prefix_is_never_touched(self):
        handle = tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False)
        handle.write('{}')
        handle.close()
        old_time = time.time() - (daemon.AGENT_CONFIG_FILE_MAX_AGE_SECONDS + 60)
        os.utime(handle.name, (old_time, old_time))
        try:
            self.runtime._sweep_stale_agent_config_files()
            self.assertTrue(os.path.isfile(handle.name))
        finally:
            os.remove(handle.name)


if __name__ == '__main__':
    unittest.main()
