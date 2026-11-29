# Deployment

The app runs natively under systemd on the API's VM, without containers. A
release is the `ortopol` wheel plus its hash-locked dependencies, exported from
`uv.lock`, installed into its own virtualenv on the system Python 3.14.

How the VM itself was prepared (OpenStack resources, access, hardening, storage,
log rotation) is documented outside the repo, because it includes access details.

```sh
deploy/deploy.sh eouser@<host>
```

`deploy.sh` builds the wheel and `requirements.txt` locally and copies them to the
server. There `install-release.sh` (as root):

1. builds `/opt/ortopol/releases/<UTC time>-<version>[-g<commit>]/.venv`, root-owned
   and read-only to the app;
2. installs the units from `systemd/` and, on the first deploy only,
   `/etc/ortopol/ortopol.env`;
3. points `/opt/ortopol/current` at the new release, runs `ortopol-migrate.service`,
   restarts the API and any running workers, and checks `/health`;
4. points `current` back at the previous release if the migration or the health
   check fails, and keeps the 5 newest releases.

Rolling back by hand: point `current` at an older release, then restart.

```sh
sudo ln -sfn releases/<id> /opt/ortopol/current
sudo systemctl restart ortopol-api.service
sudo systemctl try-restart 'ortopol-worker@*.service'
```

Migrations only move forward, so roll back to a release whose schema matches.

## Units

| Unit | Runs | State after deploy |
|---|---|---|
| `ortopol-api.service` | `ortopol serve`, on `127.0.0.1:8000` | enabled |
| `ortopol-worker@N.service` | `ortopol worker`, one per conversion slot | not enabled: `systemctl enable --now ortopol-worker@{1..N}` |
| `ortopol-migrate.service` | `ortopol migrate` | started by each deploy only |
| `ortopol-reap.timer` | `ortopol reap`, every minute | disabled |
| `ortopol-sync.timer` | `ortopol sync`, Mondays 03:00 UTC | disabled |
| `ortopol-gc.timer` | `ortopol gc`, daily 04:00 UTC | disabled |

Enable a timer with `systemctl enable --now ortopol-<name>.timer`. Start workers
only together with `ortopol-reap.timer`: the reaper is what frees the sheets of a
worker that hangs or dies (D39).

Before enabling `ortopol-gc.timer`, see what it would delete:

```sh
sudo systemd-run --pipe --wait --quiet -p User=ortopol \
  -p EnvironmentFile=/etc/ortopol/ortopol.env -p WorkingDirectory=/var/lib/ortopol \
  /opt/ortopol/current/.venv/bin/ortopol gc --dry-run
```

All of them run as the `ortopol` user, with settings from `/etc/ortopol/ortopol.env`
and a systemd sandbox. The filesystem is read-only except `ORTOPOL_DATA_DIR` and
`ORTOPOL_TMP_DIR`, for the units that write there. Logs go to journald:
`journalctl -u ortopol-api`.

## Server layout

| Path | What | Owner, mode |
|---|---|---|
| `/opt/ortopol/current` | symlink to the running release | root |
| `/etc/ortopol/ortopol.env` | `ORTOPOL_*` settings | root:ortopol, 0640 |
| `/srv/ortopol/data` | `ORTOPOL_DATA_DIR`, COGs, on the XFS data volume | ortopol, 0750 |
| `/var/lib/ortopol/tmp` | `ORTOPOL_TMP_DIR`, conversion scratch, on the root disk | ortopol, 0700 |
| `/srv/ortopol/backups` | nightly `pg_dump` (`ortopol-pg-backup.timer`, 14 days) | postgres, 0700 |

The database is local PostgreSQL 18 with PostGIS 3.6. The app connects over the
Unix socket with peer authentication, so the OS user `ortopol` is the database role
`ortopol`, with no password. The `postgis` extension is created by the `postgres`
superuser, so `0001_init.sql`'s `CREATE EXTENSION IF NOT EXISTS` is a no-op for the
app role. See [PostgreSQL](#postgresql).

## Server prerequisites (done once)

- `uv` in `/usr/local/bin`, the same version as development
- the system user `ortopol` (nologin, no sudo) and its directories, as in the
  table above
- PostgreSQL, set up as in [PostgreSQL](#postgresql)

## PostgreSQL

Ubuntu's `postgresql-18` and `postgresql-18-postgis-3` packages (18.6 and 3.6.2 on
2026-11-28, the versions of dev's `postgis/postgis:18-3.6` image). The cluster is
`18/main` on the root disk, which measured ~112k 4k IOPS against ~3,000 for each
Cinder volume. Backups go to the data volume.

`deploy.sh` doesn't touch Postgres. The files in `postgres/` are copies of what the
server runs, installed by hand:

| File | Installed as | What |
|---|---|---|
| `50-ortopol.conf` | `/etc/postgresql/18/main/conf.d/`, postgres, 0644 | every setting that differs from the package's `postgresql.conf` |
| `roles.sql` | run once as `postgres` | roles, database, extensions, grants, per-role settings |
| `ortopol-pg-backup` | `/usr/local/sbin/`, root, 0755 | the nightly dump |
| `ortopol-pg-backup.service`, `.timer` | `/etc/systemd/system/`, root, 0644 | runs it at 02:30 UTC |

`pg_hba.conf` and `pg_ident.conf` are as the package created them: peer on the
socket, SCRAM on loopback. After changing a file on the server, copy it back here.

### Settings

`50-ortopol.conf`, for 4 vCPU and 30 GB shared with the API's COG reads:

| Setting | Value | Why |
|---|---|---|
| `listen_addresses` | `localhost` | nothing connects from outside yet |
| `tcp_keepalives_idle` / `_interval` / `_count` | 60 s / 10 s / 6 | a worker whose machine vanished loses its session, and its sheet lock, after ~2 min instead of ~2 h 11 min ([Claiming](../docs/architecture.md#claiming)). Doesn't apply on the Unix socket, where `SHOW` reads 0 |
| `shared_buffers` | 4 GB | the whole database fits, and the page cache keeps the rest for COGs |
| `effective_cache_size` | 16 GB | planner hint only |
| `work_mem`, `maintenance_work_mem` | 32 MB, 1 GB | |
| `random_page_cost`, `effective_io_concurrency` | 1.1, 200 | the local root disk |
| `max_wal_size`, `wal_compression` | 4 GB, lz4 | fewer checkpoints during bulk loads |
| `log_min_duration_statement` | 1 s | slow queries, in `/var/log/postgresql/` |
| `log_lock_waits`, `log_autovacuum_min_duration` | on, 10 s | |
| `shared_preload_libraries` | `pg_stat_statements` | query statistics, see below |
| `track_io_timing` | on | I/O time per query; `pg_test_timing` measured 38 ns per call on the VM's kvm-clock |
| `jit` | off | PostGIS function costs can push small tile lookups over `jit_above_cost`. Not measured: the catalog was empty when this was set |

The per-role settings are in `roles.sql`. `ortopol` and `ortopol_monitor` have
`idle_in_transaction_session_timeout = 1min`: the app's transactions are a few
statements with no I/O in between, so a minute idle inside one is a bug. The server
ends the session, which also frees its sheet lock (D39). Code must not hold a
transaction open across a download or a WFS page. `postgres` has no timeout, so
`pg_dump` and maintenance sessions aren't affected.

`shared_preload_libraries`, `shared_buffers`, `listen_addresses` and
`max_connections` need a restart; the other settings need only a reload:

```sh
sudo systemctl reload postgresql@18-main     # or restart
sudo -u postgres psql -XAt -c "select name, error from pg_file_settings where error is not null"
```

A restart breaks the API pool's open connections, and each one fails one request
(`AdminShutdown`) before the pool replaces it. Restart `ortopol-api` after Postgres
to avoid that.

Not done yet, needed before workers connect from other machines (D41):
`max_connections` (100, too few for ~100 workers plus the API, reaper and monitor),
`listen_addresses` on the private address, a real TLS certificate instead of
`ssl-cert-snakeoil`, and `hostssl` lines in `pg_hba.conf`.

### Roles

| Role | Connects | Can |
|---|---|---|
| `postgres` | socket, peer, from the OS user `postgres` | superuser; owns the extensions |
| `ortopol` | socket, peer, from the OS user `ortopol`; or SSH tunnel to `127.0.0.1:5432`, SCRAM password (remote workers) | owns the database and every table; runs `ortopol migrate` |
| `ortopol_monitor` | SSH tunnel to `127.0.0.1:5432`, SCRAM password | `SELECT` on `public`, including tables `ortopol` creates later, and `pg_read_all_stats`; at most 3 sessions, 15 s `statement_timeout` |

The monitor's password is in the gitignored `cloud/monitor.env`, for
`cloud/monitor_workers.sh` and `tools/queue_tui.py`. Its privileges refuse every
write. `default_transaction_read_only` is a second guard only, since a session can
turn it off.

`ortopol`'s password is only for workers on other machines, in the gitignored
`cloud/worker.env`. Services on the VM still use peer auth. Remote workers must
use this role, not one of their own, because the reaper can only terminate
sessions of its own role (D39). Set or rotate the password with
`sudo -u postgres psql -X -c '\password ortopol'`.

### Remote worker over SSH

`cloud/remote_worker.sh [SLOTS]` runs workers on another machine, such as a
workstation, without opening Postgres to the network. It runs on the host, not
in the devcontainer, which has no `/dev/fuse`. It:

- mounts the VM's `/srv/ortopol` with sshfs, running the sftp server as `ortopol`
  through `eouser`'s sudo, so COGs are created as `ortopol`. The worker's
  `data_dir` is `<mount>/data`. While nothing is mounted, `<mount>/data` is a
  placeholder file (the mount hides it, fuse3 allows that), so a worker started
  without the mount fails before claiming a sheet rather than publishing to the
  local disk. A read-only mount point would do the same, but `fusermount3`
  refuses to mount on one;
- tunnels to `127.0.0.1:5432` as `ortopol` with its SCRAM password;
- refuses to start unless the checkout matches the VM's release and is clean,
  and if any `ORTOPOL_COG_*` is set (a different `profile_version`);
- installs its own venv under `~/.cache/ortopol`, not the checkout's `.venv`;
- stops all the workers when one exits, and unmounts on the way out.

Stopping abandons the jobs in progress, which count as attempts, the same as
on the VM. If the machine sleeps, the reaper frees its sheets after 10 min.
Not measured: how sshfs behaves when the link dies mid-publish. The intent is
that `ServerAliveInterval=15` × 3 ends the connection before the worker's
60 s watchdog.

### Query statistics

```sql
-- as ortopol_monitor or postgres, in the ortopol database
SELECT calls, round(total_exec_time) AS total_ms, round(mean_exec_time::numeric, 2) AS mean_ms,
       round(shared_blk_read_time) AS read_ms, left(query, 80) AS query
FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20;
```

Statistics survive a clean restart (`pg_stat_statements.save` is on). Only
`postgres` can reset them, with `SELECT pg_stat_statements_reset()`.

### Backups

`ortopol-pg-backup.timer` runs at 02:30 UTC (up to 15 min later) and writes
`ortopol-<UTC time>.dump` (`pg_dump -Fc`) and `globals-<UTC time>.sql` (roles,
without passwords) to `/srv/ortopol/backups`, keeping 14 days. A dump is written as
`.partial` and renamed when complete. Run one now with
`sudo systemctl start ortopol-pg-backup.service`; the journal logs `backup ok` and
the size. There's no WAL archiving, so a restore loses up to a day of queue state.

Restoring onto a fresh cluster, tested 2026-11-28 with a scratch cluster on the
VM:

```sh
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -f roles.sql
sudo -u postgres pg_restore -d ortopol --exit-on-error /srv/ortopol/backups/ortopol-<UTC time>.dump
```

`ortopol migrate` against the restored database then reported the schema up to
date. `roles.sql` is the source for the roles. The `globals` file is there to check
it against, and would fail on roles that already exist.

### Fresh server

With `postgres/` copied to the server, from that directory:

```sh
sudo apt install postgresql-18 postgresql-18-postgis-3
sudo install -o postgres -g postgres -m 644 50-ortopol.conf /etc/postgresql/18/main/conf.d/
sudo systemctl restart postgresql@18-main
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -f roles.sql
sudo -u postgres psql -X -c '\password ortopol_monitor'
sudo install -d -o postgres -g postgres -m 700 /srv/ortopol/backups
sudo install -m 755 ortopol-pg-backup /usr/local/sbin/
sudo install -m 644 ortopol-pg-backup.service ortopol-pg-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ortopol-pg-backup.timer
```

`roles.sql` was checked this way on a scratch cluster, followed by `ortopol
migrate`: its roles, settings, grants, default privileges, extensions and table
owners matched the live cluster exactly.
