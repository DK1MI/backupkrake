# Backupkrake – notes for working on this repo

Central, pull-based backup server for Linux/Unix hosts with a web UI, shipped as a Docker image
(`ghcr.io/dk1mi/backupkrake`). The user manual is in `docs/` (MkDocs, published to GitHub Pages at https://backupkrake.rz01.org/, custom domain set in the repo's Pages settings); the
README is a short landing page. This file covers how the
code is put together and what to watch out for when changing it.

## Stack and layout

Python 3.13 (Docker image) / FastAPI + Jinja2 templates + a little vanilla JS, SQLite, APScheduler 3.x.
No frontend build step and no CDN: everything is in `app/static/`. The container runs as **root on
purpose**, because storing the clients' uid/gid needs it.

| Module | Role |
|---|---|
| `app/main.py` | All routes, form parsing/validation, login (single admin, session cookie), template filters |
| `app/backup.py` | rsync pull into `hosts/<name>/<YYYY-MM-DD_HHMMSS>.partial` → rename; `--link-dest` hardlinks; retention; path probing; `rsync_hint()` error explanations; backup-window watchdog |
| `app/routeros.py` | MikroTik hosts (scope `routeros`): `/export` over SSH exec, `system.txt` facts, optional `.backup` download via scp/SFTP with an age check, hardlinking of unchanged files, export sanity check |
| `app/restore.py` | Push-restore with the separate restore key; staging/original/custom targets; dry runs |
| `app/offsite.py` | Offsite *targets* (list in setting `offsite_targets`, migrated from the old single `offsite` setting); restic upload of the selected hosts' latest snapshots + `/config` export; init/check/unlock/restore; one lock per target |
| `app/verify.py` | Plausibility check after each backup (pure `plausibility()`, called from `backup._transfer`); content check against the client (`verify` run: dry-run `rsync --checksum` into the latest snapshot, `ItemCounter` parses itemize lines); offsite restore test (`restic check --read-data-subset` + `restic dump` of random files, SHA-256 against the local snapshot) |
| `app/usage.py` | Per-host storage figures from runs' rsync stats (`transferred_size` = new data thanks to `--link-dest`); server-rendered SVG bar-chart geometry, full copies capped; hourly `/data` samples (`disk_samples` table) and the least-squares fill-up forecast |
| `app/presets.py` | Database/container pre-command presets for the host form; each is a `( set -e; … )` block so they combine with `&&` and a failed dump aborts the backup |
| `app/notify.py` | ntfy/Pushover delivery, run-finished hook, overdue-host check, heartbeat; hourly `housekeeping()` |
| `app/runner.py` | Run rows + per-run log files, subprocess streaming, cancel/stop (`interrupted` vs `cancelled`), `finish_hooks` |
| `app/scheduler.py` | Cron jobs per host, offsite job, hourly housekeeping job, `times_outside_window()` |
| `app/progress.py` | Parses rsync `--info=progress2` / restic progress lines into live progress state |
| `app/windows.py` | Backup-window parsing and maths (pure functions) |
| `app/retention.py` | GFS keep selection (pure function) |
| `app/search.py` | Find files across a host's snapshots; versions = distinct inodes (hard links), lstat-only walk with result/time limits |
| `app/browse.py` | Snapshot browsing/downloads; walks paths with `lstat`, never follows symlinks |
| `app/sshkeys.py` | Server keys, `authorized_keys` lines, ssh options, remote specs |
| `app/db.py` | SQLite schema, `MIGRATIONS` list (ALTER TABLE ADD COLUMN on startup), settings store (JSON values) |
| `app/config.py` | Paths and `BACKUPKRAKE_*` env vars |

## Design decisions and invariants

- **Two SSH keys.** The backup key is authorized on clients as `command="rrsync -ro /"` (read-only) and the
  restore key as `rrsync -wo /` (write-only). Never make restores use the backup key, or the reverse.
- **Offsite sftp:** restic's sftp backend runs plain `ssh`, which in the container would use root's
  non-persistent `~/.ssh`. `offsite.restic_argv()` adds `-o sftp.args=…` with a third key
  (`id_ed25519_offsite`) and `/config/ssh/known_hosts`. Every restic call must go through it.
- **Host scope.** `system` hosts log in as root and use absolute paths. `home` hosts log in as a normal
  user and use paths relative to `$HOME`; their key line is `rrsync -ro .`, which works because ssh runs
  forced commands in `$HOME`. Relative paths also work with an unrestricted key. Home-scope restores go
  to `~/.backupkrake-restore/…`, or `.` for the original location.
- **RouterOS hosts** (`scope == "routeros"`) skip rsync entirely: `backup._do_backup` branches to
  `_do_routeros_backup`, which shares `_finalize()` (rename, `latest`, retention, plausibility) with the
  rsync path. There are no forced commands on RouterOS; read-only comes from the router user's group
  (`ssh,read,sensitive,ftp`, no `write`). Rules:
  - The export may contain secrets, so it's read with `RunContext.capture()` (stdout not logged), never
    `exec()`. The connection test uses `/export terse` without `show-sensitive`.
  - RouterOS exits 0 on command errors; `routeros.error_line()` detects them from the output.
  - The first export line (timestamp) is dropped, so unchanged configs give identical files, which are
    hard-linked to the previous snapshot. `system.txt` keeps only stable keys (no uptime).
  - The binary `.backup` is created by the router's scheduler, not by Backupkrake (that would need
    `write`); a missing or > 2 days old file makes the run a `warning`.
  - Restores, the content check, pre/post commands and rsync options don't apply; the form clears them,
    the routes refuse them, and a host can't be switched to or from `routeros`.
- **rrsync quirks:**
  - It aborts the whole transfer if any source path is missing, so `probe_paths()` checks each path
    first and skips missing ones (noted in the summary, not a warning).
  - It refuses `..` in paths.
- **Progress:** `runner.exec(progress=Tracker(...))` reads output in chunks split on `\r`/`\n`.
  Progress lines go to `ctx.progress` (served by `/runs/<id>/log`), not to the log; a summary line is
  logged about once a minute. rsync's own `%` counts transferred bytes, which is useless for incremental
  runs, so progress counts **files checked** instead:
  - `to-chk` (complete file list) gives an exact figure.
  - `ir-chk` (still scanning) gives an estimate against the previous run's file count, or no percentage.
  - rsync prints a bogus early `to-chk=0/N`; such lines are ignored, and 100 % is set on exit code 0.
  - restic needs `RESTIC_PROGRESS_FPS` to print progress without a terminal.
- **ACLs/xattrs (`-A -X`)** are a per-host option. rsync builds without ACL support (common on BSDs)
  refuse the whole run. The connection test uses the same flags so it catches this.
- **rsync exit codes 23/24** still produce a snapshot (status `warning`). Other failures keep the
  `.partial` directory; the next run renames it and resumes.
- **Post-command:** once the pre-command succeeded, the post-command *always* runs, even after a
  cancel, window end or error (`exec(..., uninterruptible=True)`). Don't break this; it may restart a
  service the pre-command stopped.
- **Per-host lock** (`backup.host_lock`) serializes backups *and* restores for a host. A global
  semaphore (`BACKUPKRAKE_MAX_PARALLEL`) limits concurrent backups. `backup.in_use` keeps snapshots that
  are being read from being pruned.
- **Cron:** always build triggers with `scheduler.cron_trigger()`, never `CronTrigger.from_crontab()`:
  APScheduler 3 numbers weekdays from Monday = 0, cron from Sunday = 0.
- **Backup windows** apply to `trigger == "schedule"` only. Runs started outside the window are
  recorded as `skipped`; a watchdog stops runs at the window's end (`interrupted`). Neither
  status sends notifications; the overdue check covers hosts that never finish.
- **Offsite** backs up `.` with `cwd` = the snapshot dir, plus `--ignore-ctime` and an explicit
  `--parent`. Hardlinking bumps ctime, and the path differs per snapshot, so without these restic would
  re-read every file. `/config` goes up as restic host `_backupkrake-config`; host names can't start
  with `_`, so it can't collide. The DB is copied with SQLite's backup API, not the file.
- **Verification:** a plausibility issue turns the backup into `warning` and is stored in
  `stats["plausibility"]`; `notify.build_message` always reports those, independent of `on_warning`.
  The restore test (`offsite-verify` run) holds `offsite._lock` and reads files with `restic dump`, not
  `restore --include`, because include patterns would treat `*`/`[` in file names as globs.
  The content check flags only files with `>fc........` (content differs, size and mtime equal);
  other itemized changes are normal edits since the backup. Its itemize lines are consumed through
  `exec(line_filter=…)` so they don't flood the log. It reuses `backup.window_guard()` and the host lock.
- **Pins and notes** live in the `snapshot_meta` table (rows only for snapshots that have one;
  `ON DELETE CASCADE` with the host). `apply_retention()` leaves pinned snapshots out *before* selecting
  what to keep, so they don't use up GFS slots; it drops the meta rows of snapshots it prunes.
  `delete_snapshot(…, host_id)` refuses pinned ones.
- **Unreachable hosts:** `_do_backup` calls `check_reachable()` (rsync `--list-only` of the first
  path) before the pre-command; only ssh's `OFFLINE_PATTERNS` count, auth errors don't. With
  `retry_minutes` and a `schedule`/`retry` trigger the run ends `skipped` (`stats.unreachable`) and
  `scheduler.schedule_retry()` adds a one-off `retry-<id>` DateTrigger job, bounded by the next cron run
  and the backup window. Retry jobs live in memory only; any successful backup cancels them.
- **Offsite targets:** each run of a target is created with `run_owner(target)`, i.e. host_id NULL and
  host_name = the target's name, which is how lists, the dashboard and notifications attribute it.
  Renaming a target therefore detaches its old runs from it. `get_settings()`/`save_settings()`/
  `run_offsite()` without a target id mean the first target (kept for simple callers and tests).
  A target's `window` reuses `backup.window_guard()`; scheduler jobs are `target-<id>`.
- **Restore with `--delete`** passes the host's excludes so excluded paths (docker, caches) are
  protected, and deleting is refused for whole-snapshot restores.
- **Static files:** reference them in templates as `{{ static('style.css') }}`, never as a plain
  `/static/…` path. `static()` appends a content hash so browsers load the new file after an update.
- **Sessions:** Starlette only saves the session on key *assignment*. `flash()` reassigns the list on
  purpose; don't mutate session values in place.
- **Schema changes:** add the column to `SCHEMA` *and* to `MIGRATIONS` in `db.py`, and to `HOST_FIELDS`
  if it is a host column; `DEFAULT_HOST` in `main.py` needs a default too.

## Tests

```sh
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q            # ~110 tests, ~4 min; needs rsync, rrsync and restic installed
```

- Tests run **real rsync, real rrsync and a real local restic repository**. `tests/fakessh` stands in
  for ssh: it drops ssh options and runs the remote command locally. Env vars:
  - `FAKESSH_FORCED`: emulates the backup key's forced command, e.g. `rrsync -ro <dir>`
  - `FAKESSH_FORCED_RESTORE`: the restore key's forced command; unset means "not authorized"
  - `FAKESSH_HOME`: directory the remote side starts in, like a login home
  - `ssh -s … sftp` (scp's SFTP mode) runs a local `sftp-server` in `FAKESSH_HOME`
- `tests/fakerouteros` is a fake RouterOS for `FAKESSH_FORCED`: it answers the commands Backupkrake sends
  (CRLF output, like RouterOS), serves `export.rsc` from `FAKESSH_HOME`, and `FAKEROS_EXPORT_ERROR` makes
  `/export` print an error with exit code 0.
- `conftest.py` points all paths at a temp dir and disables the scheduler. `TestClient` closes the DB
  on exit; an autouse fixture reopens it.
- Notification tests use a local HTTP server (`Recorder`) instead of ntfy/Pushover.

## CI and releases

`.github/workflows/ci.yml` runs the tests on every push and PR. After that it builds the image,
smoke-tests the container (`/healthz`, login page, tools present), and pushes amd64 + arm64 to GHCR.
Pushes happen on `main` (`latest`, `sha-…`) and on `v*` tags (`X.Y.Z`, `X.Y`), never for PRs.
The GHCR package is public.

Release: tag `vX.Y.Z` on `main` and push the tag. The README quick start and the manual
(`docs/installation.md`, `docs/operations.md`) pin an image version;
bump it when releasing.

## Manual (`docs/`)

- **Keep it in sync.** A change to the UI, a default, a status or a behaviour updates the matching chapter
  in the same commit. Field names and button labels in the manual are quoted exactly as the templates
  show them.
- Build and check locally: `python -m venv .venv-docs && .venv-docs/bin/pip install -r requirements-docs.txt`,
  then `.venv-docs/bin/mkdocs build --strict` (broken links and anchors fail) or `mkdocs serve`.
- `.github/workflows/docs.yml` builds on PRs and deploys to Pages on `main`. Pages must be set to
  "GitHub Actions" as its source in the repository settings.
- The logo and screenshot are copied into `docs/assets/`; MkDocs can't reference files outside `docs/`.

## Open items

- The page JavaScript (scope switching in `host_form.html`, the restore form's target toggle, and
  `renderProgress` in `app.js`) has no automated tests. `renderProgress` was checked manually in
  headless Chrome.

## Feature plan agreed 2026-11-15 (all done in v0.4–v0.6)

1. ~~**Retry / catch-up for hosts that are off**~~ – done (v0.5).
2. ~~**Disk space alerts and forecast**~~ – done (v0.4).
3. ~~**Pinned snapshots**~~ – done (v0.4).
4. ~~**Find a file across snapshots**~~ – done (v0.6).
5. ~~**Presets for consistent database/container backups**~~ – done (v0.5).
6. ~~**Second offsite target and per-host offsite selection**~~ – done (v0.6).
7. ~~**Per-host disk usage chart**~~ – done (v0.4).

Not chosen for now: Wake-on-LAN/shutdown, email notifications, Prometheus `/metrics`, duplicating
hosts, JSON import/export of host settings, per-time-of-day bandwidth limits.
