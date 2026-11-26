"""Backups of MikroTik routers (RouterOS 7), host scope "routeros".

RouterOS has no rsync and no forced commands in authorized_keys, so these hosts work differently
from the others. The backup key logs in as a dedicated RouterOS user whose group has no `write`
policy (read-only by permission, not by forced command), and a run:

  * reads the configuration with `/export terse [show-sensitive]` over SSH exec,
  * records version and hardware facts from `/system resource print` / `/system routerboard print`,
  * optionally downloads a binary `.backup` file that the router creates with its own scheduler
    (SFTP via scp; the backup user stays read-only), and warns if that file is stale.

Files land in the usual snapshot layout. A file identical to the one in the previous snapshot is
replaced by a hard link, as `--link-dest` does for rsync hosts, so the timestamp line of the export
is dropped: otherwise every export would differ.
"""
import asyncio
import os
import re
from datetime import datetime
from pathlib import Path

from . import config, runner, sshkeys

EXPORT_FILE = "export.rsc"
SYSTEM_FILE = "system.txt"
MAX_BACKUP_AGE_DAYS = 2   # warn when the router's .backup file is older than this
MIN_LINES_FOR_DROP_CHECK = 20

BACKUP_FILE_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,126}\.backup$")

# `/export` starts with "# 2026-11-25 14:04:38 by RouterOS 7.25" (v6: "# nov/25/2026 ...").
_STAMP_RE = re.compile(r"^# .* by RouterOS ")
# What RouterOS prints instead of a result when a command fails. Its exit code is 0 either way.
_ERROR_RE = re.compile(
    r"^\s*(bad command name|expected end of command|syntax error|failure:|input does not match|"
    r"no such item|not enough permissions|invalid value)", re.IGNORECASE)
# Facts that identify the system; values like uptime or free memory change on every run.
_SYSTEM_KEYS = (
    "version", "build-time", "factory-software", "architecture-name", "board-name", "platform",
    "routerboard", "model", "serial-number", "firmware-type", "factory-firmware",
    "current-firmware", "upgrade-firmware",
)
_FILE_TIME_RE = re.compile(r"\b(?:last-modified|creation-time)=(\S+ \d{1,2}:\d{2}:\d{2})")
_FILE_TIME_FMTS = ("%Y-%m-%d %H:%M:%S", "%b/%d/%Y %H:%M:%S")


class RouterOSError(Exception):
    pass


def is_routeros(host: dict) -> bool:
    return host.get("scope") == "routeros"


def export_command(host: dict) -> str:
    return "/export terse show-sensitive" if host.get("ros_show_sensitive") else "/export terse"


def setup_commands(user: str = "backupkrake") -> str:
    """RouterOS commands that create the read-only backup user (shown in the host form)."""
    user = user or "backupkrake"
    return (
        "/user group add name=backupkrake policy=ssh,read,sensitive,ftp\n"
        f"/user add name={user} group=backupkrake address=<backupkrake-IP>/32 password=<long random password>\n"
        f"/user ssh-keys import user={user} public-key-file=backupkrake.pub"
    )


def scheduler_command(file: str = "backupkrake.backup") -> str:
    """RouterOS scheduler that creates the binary backup file this host downloads."""
    name = (file or "backupkrake.backup").removesuffix(".backup")
    return (
        "/system scheduler add name=backupkrake-backup interval=1d start-time=01:30:00 \\\n"
        f"    on-event=\"/system backup save name={name} password=<backup password>\""
    )


def _lines(data: bytes) -> list[str]:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def error_line(output: bytes | str) -> str | None:
    lines = _lines(output.encode() if isinstance(output, str) else output)
    for line in lines[:5]:
        if _ERROR_RE.match(line):
            return line.strip()
    return None


def normalize_export(data: bytes) -> str:
    """Unix line endings, without the timestamp line, ending in a newline."""
    lines = _lines(data)
    if lines and _STAMP_RE.match(lines[0]):
        lines = lines[1:]
    return "\n".join(lines).strip("\n") + "\n"


def system_facts(*outputs: bytes) -> str:
    """The stable `key: value` lines of `/system resource print` and `/system routerboard print`."""
    facts = []
    for out in outputs:
        if error_line(out):
            continue  # e.g. no routerboard menu on CHR / x86
        for line in _lines(out):
            key, sep, value = line.strip().partition(":")
            if sep and key.strip() in _SYSTEM_KEYS and value.strip():
                facts.append(f"{key.strip()}: {value.strip()}")
    return "\n".join(facts) + "\n" if facts else ""


def export_issue(text: str, prev_text: str | None, drop_pct: float) -> str | None:
    """What looks wrong with an export, or None. The generic plausibility check ignores
    snapshots this small, so RouterOS exports get their own: a real configuration has
    menu lines, and losing most of its lines from one backup to the next is suspicious."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not any(ln.startswith("/") for ln in lines):
        return "export contains no configuration"
    if not prev_text or drop_pct <= 0:
        return None
    prev = [ln for ln in prev_text.splitlines() if ln.strip() and not ln.startswith("#")]
    if len(prev) >= MIN_LINES_FOR_DROP_CHECK:
        drop = 100.0 * (len(prev) - len(lines)) / len(prev)
        if drop >= drop_pct:
            return (f"looks incomplete: export has {drop:.0f} % fewer lines than the previous backup "
                    f"({len(prev):,} → {len(lines):,})")
    return None


def parse_file_time(output: bytes) -> datetime | None:
    for line in _lines(output):
        if m := _FILE_TIME_RE.search(line):
            for fmt in _FILE_TIME_FMTS:
                try:
                    return datetime.strptime(m.group(1).title() if "/" in m.group(1) else m.group(1), fmt)
                except ValueError:
                    pass
    return None


def file_listed(output: bytes, name: str) -> bool:
    return any(f'name="{name}"' in line or f"name={name} " in line + " " for line in _lines(output))


async def _capture(ctx: runner.RunContext | None, host: dict, command: str, timeout: float = 300) -> tuple[int, bytes, str]:
    argv = sshkeys.ssh_argv(host, command)
    if ctx is not None:
        return await ctx.capture(argv, timeout=timeout)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 255, b"", f"timed out after {timeout:.0f}s"
    return proc.returncode, out, err.decode("utf-8", errors="replace")


async def check_reachable(host: dict, offline_patterns: tuple[str, ...]) -> str | None:
    """None if the router answers, else the ssh error line (only "not there" errors count)."""
    rc, _, err = await _capture(None, host, "/system identity print", timeout=60)
    if rc == 0:
        return None
    for line in err.splitlines():
        if any(p in line for p in offline_patterns):
            return line.strip()
    return None


async def test_connection(host: dict) -> tuple[bool, str]:
    """Read the identity and a few lines of the export (without secrets)."""
    rc, out, err = await _capture(None, host, "/system identity print", timeout=60)
    text = (out.decode("utf-8", errors="replace") + err).strip()
    if rc != 0:
        return False, text[-8000:]
    if bad := error_line(out):
        return False, f"{text}\n\nRouterOS refused the command: {bad}"
    rc, out, err = await _capture(None, host, "/export terse", timeout=120)
    export = normalize_export(out) if rc == 0 else ""
    if rc != 0 or error_line(out) or not export.strip():
        return False, f"{text}\n\n/export failed:\n{(err or out.decode('utf-8', 'replace')).strip()[-4000:]}"
    preview = "\n".join(export.splitlines()[:8])
    return True, f"{text}\n\n/export works ({len(export.splitlines()):,} lines), first lines:\n{preview}"


async def _download(ctx: runner.RunContext, host: dict, remote: str, local: Path) -> tuple[bool, str]:
    rc, out, err = await ctx.capture(sshkeys.scp_argv(host, remote, local), timeout=1800)
    return rc == 0, (err or out.decode("utf-8", errors="replace")).strip()


def _link_if_unchanged(path: Path, prev_dir: Path | None) -> bool:
    """Replace ``path`` with a hard link to the same file in the previous snapshot if identical."""
    if prev_dir is None:
        return False
    old = prev_dir / path.name
    try:
        if not old.is_file() or old.is_symlink() or old.stat().st_size != path.stat().st_size:
            return False
        if old.read_bytes() != path.read_bytes():
            return False
        tmp = path.with_name(path.name + ".link")
        os.link(old, tmp)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


async def collect(host: dict, ctx: runner.RunContext, partial: Path, prev_dir: Path | None,
                  drop_pct: float) -> tuple[dict, list[str], str | None]:
    """Fill ``partial`` with this run's files. Returns (stats, warnings, plausibility issue).
    Raises RouterOSError if the export can't be read (the run fails)."""
    for old in partial.iterdir():  # a leftover .partial from an earlier failed run
        if old.is_file() or old.is_symlink():
            old.unlink()

    # 1. Configuration export. Captured, never logged: with show-sensitive it holds secrets.
    rc, out, err = await _capture(ctx, host, export_command(host))
    if rc != 0:
        raise RouterOSError(f"/export failed (ssh exit code {rc}){': ' + err.strip() if err.strip() else ''}")
    if bad := error_line(out):
        hint = " (the backup user's group needs the 'sensitive' policy)" if "permission" in bad.lower() else ""
        raise RouterOSError(f"RouterOS refused /export: {bad}{hint}")
    export = normalize_export(out)
    if not export.strip():
        raise RouterOSError("/export returned nothing")
    (partial / EXPORT_FILE).write_text(export)
    ctx.log(f"export: {len(export.splitlines()):,} lines"
            f"{' including secrets' if host.get('ros_show_sensitive') else ' (secrets hidden)'}")
    prev_export = None
    if prev_dir is not None and (prev_dir / EXPORT_FILE).is_file():
        prev_export = (prev_dir / EXPORT_FILE).read_text(errors="replace")
    issue = export_issue(export, prev_export, drop_pct)

    # 2. Version and hardware, needed to pick the right RouterOS version for a restore.
    outputs = []
    for cmd in ("/system resource print", "/system routerboard print"):
        rc, out, _ = await _capture(ctx, host, cmd, timeout=60)
        if rc == 0:
            outputs.append(out)
    if facts := system_facts(*outputs):
        (partial / SYSTEM_FILE).write_text(facts)

    # 3. Binary backup file created by the router's own scheduler.
    warnings = []
    remote = (host.get("ros_backup_file") or "").strip()
    if remote:
        rc, out, _ = await _capture(ctx, host, f'/file print terse where name="{remote}"', timeout=60)
        if rc != 0 or not file_listed(out, remote):
            warnings.append(f"{remote} not found on the router")
            ctx.log(f"binary backup: {remote} not found on the router (is its scheduler set up?)")
        else:
            modified = parse_file_time(out)
            ok, msg = await _download(ctx, host, remote, partial / Path(remote).name)
            if not ok:
                warnings.append(f"download of {remote} failed")
                ctx.log(f"binary backup: download failed: {msg}")
                (partial / Path(remote).name).unlink(missing_ok=True)
            else:
                ctx.log(f"binary backup: downloaded {remote}"
                        f"{f' (created {modified:%Y-%m-%d %H:%M})' if modified else ''}")
            if modified is None:
                ctx.log("binary backup: couldn't read the file's date, age not checked")
            elif (age := (datetime.now() - modified).total_seconds() / 86400) > MAX_BACKUP_AGE_DAYS:
                warnings.append(f"{remote} is {age:.0f} days old")
                ctx.log(f"binary backup: {remote} is {age:.1f} days old; is the router's scheduler running?")

    files = [p for p in sorted(partial.iterdir()) if p.is_file()]
    stats = {"files": len(files), "files_transferred": 0, "total_size": 0, "transferred_size": 0}
    for p in files:
        size = p.stat().st_size
        stats["total_size"] += size
        if not _link_if_unchanged(p, prev_dir):
            stats["files_transferred"] += 1
            stats["transferred_size"] += size
    unchanged = stats["files"] - stats["files_transferred"]
    if unchanged:
        ctx.log(f"{unchanged} file{'s' if unchanged != 1 else ''} unchanged since the previous snapshot (hard-linked)")
    return stats, warnings, issue
