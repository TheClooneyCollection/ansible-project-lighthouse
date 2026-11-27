"""Exercise deployment outcomes without git, systemd, HTTP or real sleeps."""
from dataclasses import replace
import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'files' / 'edcr_auto_update.py'
SPEC = importlib.util.spec_from_file_location('edcr_auto_update', SOURCE)
updater = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = updater
SPEC.loader.exec_module(updater)


class Host:
    """A tiny host model: deployments change revision, process and schema state."""
    def __init__(self):
        self.head = 'old'
        self.target = 'new'
        self.state = {}
        self.clock = 0
        self.messages = []
        self.requests = []
        self.process = 'old'
        self.timer = True
        self.snapshot_busy_until = 0
        self.schema = 1
        self.code_schema = 1
        self.backup = None
        self.restored = False
        self.prepared = False
        self.fail_sync = set()
        self.smoke = 'ok'
        self.unhealthy = set()
        self.churn = False
        self.no_log = False
        self.restart_failure = False
        self.restart_count = 0
        self.http_error = False
        self.fail_stop = False
        self.fail_restore = False
        self.fail_reset = set()
        self.startup_restart = False
        self.child_environments = []
        self.runs = [dict(name='Tests', head_sha='new', event='push', run_number=1,
                          run_attempt=1, id=1, status='completed', conclusion='success')]
        self.config = updater.Config('owner/repo', 'main', '/checkout', '/venv', '/db',
                                     'edcr', '/state', '/uv', 'listener.service',
                                     'snapshot.timer', 'snapshot.service', 'Tests', 40, '')

    def run(self, args):
        if args[:3] == ['git', '-C', '/checkout']:
            command = args[3:]
            if command == ['rev-parse', 'HEAD']:
                return self.head
            if command == ['fetch', 'origin', 'main']:
                return ''
            if command == ['rev-parse', 'FETCH_HEAD^{commit}']:
                return self.target
            if command[:2] == ['reset', '--hard']:
                if command[2] in self.fail_reset:
                    raise RuntimeError('reset failed')
                self.head = command[2]
                return ''
        if args[0] == 'runuser':
            environment = {'EDCR_WEBHOOK': 'secret', 'EDCR_REF': 'main'}
            values = args[args.index('env') + 1:]
            if values[0] == '-i':
                environment.clear()
                values = values[1:]
            for value in values:
                if '=' not in value:
                    break
                key, contents = value.split('=', 1)
                environment[key] = contents
            self.child_environments.append(environment)
            if 'sync' in args:
                if self.head in self.fail_sync:
                    raise RuntimeError('sync failed')
                return ''
            if '--check' in args:
                if self.smoke == 'fail':
                    raise RuntimeError('import failed')
                if self.smoke == 'malformed':
                    return 'unexpected'
                return f'schema db={self.schema} code={self.code_schema}'
        if args[0] == 'systemctl':
            command, unit = args[1:3]
            if command == 'show':
                if unit == 'snapshot.service':
                    active = 'activating' if self.clock < self.snapshot_busy_until else 'inactive'
                    return 'ActiveState=' + active
                active = self.process not in self.unhealthy and self.process is not None
                churn = self.churn and self.clock >= 30 and self.process == 'new'
                early = self.startup_restart and self.clock >= 5 and self.process == 'new'
                return (f'ActiveState={"active" if active else "activating"}\n'
                        f'MainPID={2 if churn else 1}\nNRestarts={int(churn or early)}\n'
                        f'InvocationID={self.process}-{self.restart_count}')
            if unit == 'snapshot.timer':
                self.timer = command == 'start'
                return ''
            if unit == 'listener.service' and command == 'stop':
                if self.fail_stop:
                    raise RuntimeError('stop failed')
                self.process = None
                return ''
            if unit == 'listener.service' and command == 'restart':
                self.restart_count += 1
                self.process = self.head
                if self.head == 'new':
                    if self.restart_failure:
                        self.process = None
                        raise RuntimeError('restart job failed')
                    if self.schema < self.code_schema:
                        self.backup = self.schema
                        self.schema = self.code_schema
                return ''
        if args[0] == 'journalctl':
            if self.startup_restart and self.process == 'new' and self.clock < 10:
                return ''
            return '' if self.no_log and self.process == 'new' else 'Listening to EDDN'
        raise AssertionError('unexpected command: ' + repr(args))

    def http_get(self, url):
        self.requests.append(url)
        if self.http_error:
            raise RuntimeError('offline')
        return {'workflow_runs': self.runs}

    def sleep(self, seconds):
        self.clock += seconds

    def save_state(self, state):
        self.state = dict(state)

    def prepare_backup(self, version):
        self.prepared = True
        self.backup = None

    def restore_database(self, before, after):
        if self.fail_restore:
            raise RuntimeError('restore failed')
        if self.backup is not None:
            self.schema = self.backup
            self.restored = True
            self.backup = None

    def update(self):
        return updater.Updater(self.config, run=self.run, http_get=self.http_get,
                               sleep=self.sleep, now=lambda: self.clock,
                               load_state=lambda: dict(self.state), save_state=self.save_state,
                               prepare_backup=self.prepare_backup, restore_database=self.restore_database,
                               report=self.messages.append).update()


class DeploymentTests(unittest.TestCase):
    def test_green_tip_runs_and_records_previous_revision(self):
        host = Host()
        self.assertEqual(host.update(), 0)
        self.assertEqual((host.head, host.process), ('new', 'new'))
        self.assertEqual(host.state, dict(deployed='new', previous='old', rejected=None))
        self.assertTrue(host.timer)
        self.assertEqual(host.clock, 30)
        self.assertIn('head_sha=new', host.requests[0])
        self.assertFalse(host.restored)

    def test_current_or_rejected_tip_skips_network_and_restart(self):
        for current in (True, False):
            with self.subTest(current=current):
                host = Host()
                if current:
                    host.target = 'old'
                else:
                    host.state['rejected'] = 'new'
                self.assertEqual(host.update(), 0)
                self.assertFalse(host.requests)
                self.assertEqual(host.process, 'old')
                self.assertEqual(host.restart_count, 0)

    def test_pending_missing_wrong_commit_and_wrong_workflow_wait(self):
        for change in ({'status': 'in_progress'}, {'name': 'Lint'},
                       {'head_sha': 'unrelated'}, {'event': 'pull_request'}, None):
            with self.subTest(change=change):
                host = Host()
                if change is None:
                    host.runs = []
                else:
                    host.runs[0].update(change)
                self.assertEqual(host.update(), 0)
                self.assertEqual(host.head, 'old')
                self.assertNotIn('rejected', host.state)

    def test_failed_ci_is_rejected_until_a_new_tip(self):
        host = Host()
        host.runs[0]['conclusion'] = 'failure'
        self.assertEqual(host.update(), 0)
        self.assertEqual(host.state['rejected'], 'new')
        host.target = 'next'
        host.runs[0].update(head_sha='next', conclusion='success')
        self.assertEqual(host.update(), 0)
        self.assertEqual(host.head, 'next')

    def test_newest_attempt_blocks_old_success(self):
        host = Host()
        host.runs.append(dict(host.runs[0], run_attempt=2, status='in_progress'))
        self.assertEqual(host.update(), 0)
        self.assertEqual(host.head, 'old')

    def test_api_error_does_not_change_checkout_or_reject_tip(self):
        host = Host()
        host.http_error = True
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            host.update()
        self.assertEqual(host.head, 'old')
        self.assertEqual(host.state, {})

    def test_sync_or_smoke_failure_leaves_running_listener_alone(self):
        for failure in ('sync', 'fail', 'malformed', 'newer-db'):
            with self.subTest(failure=failure):
                host = Host()
                if failure == 'sync':
                    host.fail_sync.add('new')
                elif failure == 'newer-db':
                    host.schema = 2
                else:
                    host.smoke = failure
                self.assertEqual(host.update(), 1)
                self.assertEqual((host.head, host.process), ('old', 'old'))
                self.assertEqual(host.restart_count, 0)
                self.assertEqual(host.state['rejected'], 'new')
                self.assertTrue(host.timer)

    def test_snapshot_finishes_before_listener_restart(self):
        host = Host()
        host.snapshot_busy_until = 10
        self.assertEqual(host.update(), 0)
        self.assertEqual(host.clock, 40)
        self.assertTrue(host.timer)

    def test_snapshot_timeout_rolls_back_without_restarting_listener(self):
        host = Host()
        host.snapshot_busy_until = 1000
        self.assertEqual(host.update(), 1)
        self.assertEqual((host.head, host.process), ('old', 'old'))
        self.assertEqual(host.restart_count, 0)
        self.assertTrue(host.timer)

    def test_unhealthy_or_unstable_candidate_rolls_back_without_db_restore(self):
        for failure in ('inactive', 'churn', 'no-log', 'restart'):
            with self.subTest(failure=failure):
                host = Host()
                if failure == 'inactive':
                    host.unhealthy.add('new')
                elif failure == 'churn':
                    host.churn = True
                elif failure == 'no-log':
                    host.no_log = True
                else:
                    host.restart_failure = True
                self.assertEqual(host.update(), 1)
                self.assertEqual((host.head, host.process), ('old', 'old'))
                self.assertEqual(host.state['rejected'], 'new')
                self.assertFalse(host.restored)
                self.assertTrue(host.timer)

    def test_service_user_commands_do_not_receive_updater_secrets(self):
        host = Host()
        self.assertEqual(host.update(), 0)
        self.assertTrue(host.child_environments)
        for environment in host.child_environments:
            self.assertFalse(any(key.startswith('EDCR_') for key in environment))
            self.assertEqual(environment['HOME'], '/state')
            self.assertEqual(environment['UV_PROJECT_ENVIRONMENT'], '/venv')
            self.assertIn('/usr/bin', environment['PATH'])

    def test_restart_during_startup_rejects_an_eventually_stable_candidate(self):
        host = Host()
        host.startup_restart = True
        self.assertEqual(host.update(), 1)
        self.assertEqual((host.head, host.process), ('old', 'old'))
        self.assertEqual(host.state['rejected'], 'new')

    def test_failed_recovery_retries_before_already_deployed_or_rejected_skip(self):
        for failure in ('stop', 'restore', 'reset', 'sync'):
            with self.subTest(failure=failure):
                host = Host()
                host.code_schema = 2
                host.unhealthy.add('new')
                host.fail_stop = failure == 'stop'
                host.fail_restore = failure == 'restore'
                if failure == 'reset':
                    host.fail_reset.add('old')
                if failure == 'sync':
                    host.fail_sync.add('old')
                with self.assertRaisesRegex(RuntimeError, 'failed'):
                    host.update()
                self.assertIn('needs_rollback', host.state)
                self.assertEqual(host.state['rejected'], 'new')
                if failure in ('stop', 'restore', 'reset'):
                    self.assertEqual(host.head, 'new')
                host.fail_stop = host.fail_restore = False
                host.fail_reset.clear()
                host.fail_sync.clear()
                # Recovery works without network, even with rejected HEAD.
                host.http_error = True
                self.assertEqual(host.update(), 0)
                self.assertEqual((host.head, host.process, host.schema), ('old', 'old', 1))
                self.assertNotIn('needs_rollback', host.state)
                self.assertEqual(host.state['deployed'], 'old')
                self.assertTrue(host.timer)

    def test_smoke_rollback_sync_failure_is_retried_without_listener_restart(self):
        host = Host()
        host.fail_sync.update(('old', 'new'))
        with self.assertRaisesRegex(RuntimeError, 'sync failed'):
            host.update()
        self.assertIn('needs_rollback', host.state)
        host.fail_sync.clear()
        self.assertEqual(host.update(), 0)
        self.assertEqual((host.head, host.process), ('old', 'old'))
        self.assertEqual(host.restart_count, 0)
        self.assertNotIn('needs_rollback', host.state)

    def test_short_deadline_does_not_waive_stability_window(self):
        host = Host()
        host.config = replace(host.config, health_timeout=20)
        with self.assertRaisesRegex(RuntimeError, 'previous listener'):
            host.update()
        self.assertEqual(host.head, 'old')
        self.assertEqual(host.state['rejected'], 'new')
        self.assertTrue(host.timer)

    def test_migration_failure_restores_db_then_previous_revision(self):
        host = Host()
        host.code_schema = 2
        host.unhealthy.add('new')
        self.assertEqual(host.update(), 1)
        self.assertEqual(host.schema, 1)
        self.assertTrue(host.restored)
        self.assertTrue(host.prepared)
        self.assertEqual((host.head, host.process), ('old', 'old'))
        self.assertTrue(host.timer)

    def test_successful_migration_keeps_new_schema_and_backup(self):
        host = Host()
        host.code_schema = 2
        self.assertEqual(host.update(), 0)
        self.assertEqual(host.schema, 2)
        self.assertEqual(host.backup, 1)
        self.assertFalse(host.restored)

    def test_unhealthy_rollback_is_reported_and_restart_policy_left_running(self):
        host = Host()
        host.unhealthy.update(('old', 'new'))
        with self.assertRaisesRegex(RuntimeError, 'previous listener'):
            host.update()
        self.assertEqual(host.process, 'old')
        self.assertTrue(host.timer)
        self.assertTrue(any('CRITICAL' in message for message in host.messages))


class DatabaseRestoreTests(unittest.TestCase):
    def test_backup_replaces_database_and_removes_wal_files(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'market.db'
            db.write_bytes(b'new')
            Path(str(db) + '.pre-v2').write_bytes(b'old')
            for suffix in ('-wal', '-shm'):
                Path(str(db) + suffix).write_bytes(b'stale')
            updater.restore_database(db, 1, 2)
            self.assertEqual(db.read_bytes(), b'old')
            self.assertFalse(Path(str(db) + '-wal').exists())
            self.assertFalse(Path(str(db) + '-shm').exists())
            self.assertFalse(Path(str(db) + '.pre-v2').exists())

    def test_absent_backup_is_safe_only_if_database_has_not_advanced(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'market.db'
            updater.restore_database(db, 1, 2)
            with sqlite3.connect(db) as connection:
                connection.execute('PRAGMA user_version = 1')
            updater.restore_database(db, 1, 2)
            with sqlite3.connect(db) as connection:
                connection.execute('PRAGMA user_version = 2')
            with self.assertRaisesRegex(RuntimeError, 'backup missing'):
                updater.restore_database(db, 1, 2)


if __name__ == '__main__':
    unittest.main()
