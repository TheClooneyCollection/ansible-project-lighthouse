# EDCR EDDN listener

The role bootstraps a root-owned EDControlRoom checkout, installs its dependencies
as the service user, and runs the listener and hourly snapshot timer. An existing
checkout is never moved by Ansible's git task (`update: false`). Subsequent updates
belong to `/usr/local/lib/edcr_auto_update.py`, installed independently of that
checkout and run with the system Python standard library as root.

## Automatic updates

`edcr-auto-update.timer` starts five minutes after boot and checks ten minutes after
the previous run finishes, with up to 60 seconds jitter. The ref is
`edcr_eddn_listener_version` (default `main`; a pinned tag also works). Only that
ref's tip with a successful push-triggered `Tests` workflow deploys. A missing or
running workflow waits; a failed workflow or rejected deployment is skipped until
the tip changes. Rerunning CI on a rejected SHA does not clear that rejection:
push a new commit, or delete `/var/lib/edcr-auto-update/state.json` while the updater is idle to retry.
Do not delete state with a pending `needs_rollback` marker; repair the recovery
failure first and rerun the updater.
The API uses no token, so temporary network errors/rate limits defer the update.

The updater fetches, resets to the approved commit, syncs dependencies and runs
`tools/eddn_listen.py --db ... --check`. A failed smoke check restores the old
checkout/dependencies without stopping the listener. Before restart it pauses the
snapshot timer and waits for any in-flight snapshot to finish. Health requires
`Listening to` in the current systemd invocation's journal, then 30 seconds with
an active listener and unchanged PID and invocation ID. The restart count must
remain unchanged from immediately after restart, including the startup wait.
The health timeout is 600 seconds by default (including the stability window).

On failed health the updater stops the listener, restores `<db>.pre-v<to>` when
`--check` predicted a schema migration, drops stale WAL/SHM files, restores the old
commit and dependencies, and restarts and checks again. A missing backup is safe
only when the database has not advanced; otherwise recovery stops with a critical
error instead of running old code against the upgraded database. An unhealthy
previous listener keeps its systemd restart-on-failure policy. The snapshot timer
is resumed when recovery finishes. Updates, skips and rollbacks go to the journal.

State (`deployed`, `previous`, `rejected`, and pending `needs_rollback`) and the
exclusive flock lock live in `/var/lib/edcr-auto-update/` (root 0700), outside the
service-user-owned listener state directory. Failed recovery is retried on the
next invocation before any already-deployed/rejected skip, even if HEAD still
points to the rejected candidate. Service-user commands receive a clean
environment without the webhook or other `EDCR_*` settings. The updater uses umask 0022 so checkout files written by root
remain readable by the listener. The root-owned environment file
`/etc/edcr-auto-update.env` has mode 0600. Set
`edcr_eddn_listener_auto_update_discord_webhook` in vault to enable best-effort
Discord notifications; the default empty value sends nothing. Other defaults:

- `edcr_eddn_listener_auto_update: true`
- `edcr_eddn_listener_auto_update_interval: 10min`
- `edcr_eddn_listener_auto_update_ci_workflow: Tests`
- `edcr_eddn_listener_auto_update_health_timeout_s: 600`
- `edcr_eddn_listener_auto_update_repo: TheClooneyCollection/EDControlRoom`

A normal role deployment starts `edcr-auto-update.service` through the same lock
once units and pending listener handlers are applied. Check mode does not invoke
it. The initial clone is bootstrap, not a CI-gated upgrade. Deploy this role only
after the tracked ref includes the `--check` contract and migration backup support.

## Operator commands

```sh
sudo journalctl -u edcr-auto-update.service -u edcr-eddn-listen.service
sudo systemctl start edcr-auto-update.service
sudo systemctl disable --now edcr-auto-update.timer
# Resume:
sudo systemctl enable --now edcr-auto-update.timer
```

Pausing the timer does not interrupt an update already in progress. To keep it
paused across Ansible runs, set `edcr_eddn_listener_auto_update: false`; this also
skips the manual deployment-triggered update. A running update should be allowed
to complete its rollback/health checks. Avoid manual checkout changes or running
snapshot jobs while an update is in progress.

## Local validation (no hosts)

```sh
python3 -m unittest discover -s roles/edcr_eddn_listener/tests
ANSIBLE_LOCAL_TEMP=./.ansible/tmp ansible-playbook --syntax-check main.yml
ANSIBLE_LOCAL_TEMP=./.ansible/tmp ANSIBLE_GALAXY_CACHE_DIR=./.ansible/galaxy_cache ./scripts/lint.sh
```
