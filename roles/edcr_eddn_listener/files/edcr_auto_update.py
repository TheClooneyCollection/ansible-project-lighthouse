#!/usr/bin/env python3
"""CI-gated EDCR deployment; installed independently of the tracked checkout."""

from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Config:
    repo: str
    ref: str
    checkout: str
    venv: str
    db: str
    user: str
    state_dir: str
    uv: str
    listener: str
    snapshot_timer: str
    snapshot_service: str
    workflow: str
    health_timeout: float
    webhook: str

    @classmethod
    def from_env(cls, env):
        return cls(**{key: (float(env['EDCR_' + key.upper()]) if key == 'health_timeout'
                            else env['EDCR_' + key.upper()])
                      for key in cls.__dataclass_fields__})


class Updater:
    def __init__(self, config, *, run, http_get, sleep, now, load_state,
                 save_state, prepare_backup, restore_database, report):
        self.c = config
        self.run = run
        self.http_get = http_get
        self.sleep = sleep
        self.now = now
        self.load_state = load_state
        self.save_state = save_state
        self.prepare_backup = prepare_backup
        self.restore_database = restore_database
        self.report = report

    def command(self, *args):
        return self.run(list(args)).strip()

    def git(self, *args):
        return self.command('git', '-C', self.c.checkout, *args)

    def uv(self, *args):
        return self.command('runuser', '-u', self.c.user, '--', 'env', '-i',
                            'PATH=/usr/local/bin:/usr/bin:/bin',
                            'HOME=' + self.c.state_dir,
                            'UV_PROJECT_ENVIRONMENT=' + self.c.venv,
                            self.c.uv, *args)

    def sync(self):
        self.uv('sync', '--frozen', '--no-dev')

    def systemctl(self, *args):
        return self.command('systemctl', *args)

    def service_status(self, unit):
        return dict(line.split('=', 1) for line in self.systemctl(
            'show', unit, '--property=ActiveState,MainPID,NRestarts,InvocationID').splitlines()
                    if '=' in line)

    def healthy(self, initial_restarts):
        deadline = self.now() + self.c.health_timeout
        while self.now() < deadline:
            status = self.service_status(self.c.listener)
            if initial_restarts is None or status.get('NRestarts') != initial_restarts:
                return False
            invocation = status.get('InvocationID', '')
            if status.get('ActiveState') == 'active' and status.get('MainPID', '0') != '0' and invocation:
                journal = self.command('journalctl', '--no-pager', '-o', 'cat',
                                       '_SYSTEMD_INVOCATION_ID=' + invocation)
                if 'Listening to' in journal:
                    if self.now() + 30 > deadline:
                        return False
                    self.sleep(30)
                    after = self.service_status(self.c.listener)
                    return (after.get('ActiveState') == 'active' and
                            after.get('NRestarts') == initial_restarts and
                            all(after.get(key) == status.get(key)
                                for key in ('MainPID', 'NRestarts', 'InvocationID')))
            self.sleep(min(5, max(0, deadline - self.now())))
        return False

    def wait_snapshot(self):
        deadline = self.now() + self.c.health_timeout
        while self.service_status(self.c.snapshot_service).get('ActiveState') in (
                'active', 'activating', 'deactivating', 'reloading'):
            if self.now() >= deadline:
                raise RuntimeError('snapshot service did not finish before timeout')
            self.sleep(5)

    def ci(self, target):
        query = urlencode({'head_sha': target, 'event': 'push', 'per_page': 100})
        data = self.http_get('https://api.github.com/repos/' + self.c.repo + '/actions/runs?' + query)
        runs = [run for run in data['workflow_runs']
                if run['name'] == self.c.workflow and run['head_sha'] == target
                and run['event'] == 'push']
        if not runs:
            return 'pending'
        latest = max(runs, key=lambda run: (run['run_number'], run.get('run_attempt', 1), run['id']))
        if latest['status'] != 'completed':
            return 'pending'
        return 'success' if latest['conclusion'] == 'success' else 'failed'

    def restart_healthy(self):
        self.systemctl('restart', self.c.listener)
        initial = self.service_status(self.c.listener)
        return self.healthy(initial.get('NRestarts'))

    def recover(self, state):
        recovery = state['needs_rollback']
        previous = recovery['previous']
        try:
            if recovery['restarted']:
                self.systemctl('stop', self.c.listener)
                if recovery['migration']:
                    self.restore_database(recovery['before'], recovery['after'])
            self.git('reset', '--hard', previous)
            self.sync()
            if recovery['restarted'] and not self.restart_healthy():
                raise RuntimeError('previous listener also failed health check')
            del state['needs_rollback']
            state['deployed'] = previous
            self.save_state(state)
            self.report('rolled back: ' + state['rejected'] + ' -> ' + previous)
        except Exception as error:
            # The durable marker is checked before HEAD/rejected skip checks.
            self.report('CRITICAL: rollback failed; will retry: ' + str(error))
            raise

    def mark_rollback(self, state, target, previous, *, restarted, migration, before, after):
        state['rejected'] = target
        state['needs_rollback'] = dict(previous=previous, restarted=restarted,
                                       migration=migration, before=before, after=after)
        self.save_state(state)

    def update(self):
        state = self.load_state()
        if state.get('needs_rollback'):
            # Resume recovery even when HEAD still equals the rejected candidate.
            self.systemctl('stop', self.c.snapshot_timer)
            try:
                self.wait_snapshot()
                self.recover(state)
                return 0
            finally:
                self.systemctl('start', self.c.snapshot_timer)
        previous = self.git('rev-parse', 'HEAD')
        self.git('fetch', 'origin', self.c.ref)
        target = self.git('rev-parse', 'FETCH_HEAD^{commit}')
        if target == previous or target == state.get('rejected'):
            self.report('skip: already deployed or rejected ' + target)
            return 0
        gate = self.ci(target)
        if gate != 'success':
            if gate == 'failed':
                state['rejected'] = target
                self.save_state(state)
            self.report('skip: CI ' + gate + ' for ' + target)
            return 0

        state.update(deployed=previous, previous=previous)
        try:
            self.git('reset', '--hard', target)
            self.sync()
            check = self.uv('run', '--no-sync', 'python3', 'tools/eddn_listen.py',
                            '--db', self.c.db, '--check')
            match = re.search(r'^schema db=(\d+) code=(\d+)$', check, re.MULTILINE)
            if not match:
                raise RuntimeError('smoke check did not report schema versions')
            before, after = map(int, match.groups())
            if before > after:
                raise RuntimeError('database newer than candidate')
        except Exception as error:
            # The listener is still running: put its checkout and dependencies back.
            self.mark_rollback(state, target, previous, restarted=False,
                               migration=False, before=0, after=0)
            self.report('rollback before restart: ' + target + ': ' + str(error))
            self.recover(state)
            return 1

        timer_stopped = False
        restarted = False
        migration = before < after
        try:
            self.systemctl('stop', self.c.snapshot_timer)
            timer_stopped = True
            self.wait_snapshot()
            if migration:
                self.prepare_backup(after)
            restarted = True  # restart may stop the old process then fail
            if not self.restart_healthy():
                raise RuntimeError('candidate failed health check')
            state.update(deployed=target, previous=previous, rejected=None)
            self.save_state(state)
            self.report('updated: ' + previous + ' -> ' + target)
            return 0
        except Exception as error:
            self.report('rollback: ' + target + ': ' + str(error))
            self.mark_rollback(state, target, previous, restarted=restarted,
                               migration=migration, before=before, after=after)
            self.recover(state)
            return 1
        finally:
            if timer_stopped:
                self.systemctl('start', self.c.snapshot_timer)


def restore_database(db, before, after):
    backup = Path(str(db) + '.pre-v' + str(after))
    if backup.exists():
        for suffix in ('-wal', '-shm'):
            Path(str(db) + suffix).unlink(missing_ok=True)
        os.replace(backup, db)
        return
    # Startup can fail before the migration created its backup. Never run old
    # code against an upgraded DB if that backup has disappeared.
    if db.exists():
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            current = connection.execute('PRAGMA user_version').fetchone()[0]
        if current > max(before, 1):
            raise RuntimeError('migration backup missing; refusing unsafe database rollback')


def main():
    config = Config.from_env(os.environ)
    # Keep updater bookkeeping separate from the listener database and venv.
    state_dir = Path('/var/lib/edcr-auto-update')
    state_dir.mkdir(mode=0o700, exist_ok=True)
    state_path = state_dir / 'state.json'

    def report(message):
        print(message, flush=True)
        if config.webhook:
            try:
                request = Request(config.webhook, json.dumps({'content': message}).encode(),
                                  {'Content-Type': 'application/json'}, method='POST')
                with urlopen(request, timeout=20):
                    pass
            except Exception as error:
                print('notification failed: ' + str(error), flush=True)

    def run(args):
        result = subprocess.run(args, cwd=config.checkout, check=False, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=max(300, config.health_timeout))
        if result.returncode:
            raise RuntimeError(f'{args[0]} exited {result.returncode}: {result.stderr.strip()}')
        return result.stdout

    def http_get(url):
        request = Request(url, headers={'Accept': 'application/vnd.github+json',
                                       'User-Agent': 'edcr-auto-update'})
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    def save_state(state):
        pending = state_path.with_suffix('.tmp')
        pending.write_text(json.dumps(state) + '\n')
        os.replace(pending, state_path)

    with (state_dir / 'update.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            report('skip: another updater holds the lock')
            return 0
        updater = Updater(
            config, run=run, http_get=http_get, sleep=time.sleep, now=time.monotonic,
            load_state=lambda: json.loads(state_path.read_text()) if state_path.exists() else {},
            save_state=save_state,
            prepare_backup=lambda version: Path(config.db + '.pre-v' + str(version)).unlink(missing_ok=True),
            restore_database=lambda before, after: restore_database(Path(config.db), before, after),
            report=report)
        try:
            return updater.update()
        except Exception as error:
            report('ERROR: update failed: ' + str(error))
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
