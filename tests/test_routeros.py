"""MikroTik/RouterOS hosts: export + binary backup file over a fake RouterOS (tests/fakerouteros)."""
import asyncio
import os
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import backup, db, routeros
from app.main import DEFAULT_HOST, ROUTEROS_DEFAULTS, app

FAKE_ROUTER = Path(__file__).parent / "fakerouteros"
EXPORT = """/interface bridge
add name=bridge-lan
/interface wireguard
add listen-port=13231 name=wg0 private-key="SECRET-KEY="
/ip address
add address=192.168.88.1/24 interface=bridge-lan
""" + "".join(f"/ip firewall address-list add address=10.0.0.{i} list=test\n" for i in range(30))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def router(tmp_path, monkeypatch):
    home = tmp_path / "router"
    home.mkdir()
    (home / "export.rsc").write_text(EXPORT)
    monkeypatch.setenv("FAKESSH_FORCED", str(FAKE_ROUTER))
    monkeypatch.setenv("FAKESSH_HOME", str(home))
    monkeypatch.delenv("FAKEROS_EXPORT_ERROR", raising=False)
    return home


def make_router(name, **over):
    return db.create_host({**DEFAULT_HOST, **ROUTEROS_DEFAULTS, "name": name, "address": "router.test", **over})


def log_of(run_id):
    return open(f"{os.environ['BACKUPKRAKE_CONFIG_DIR']}/logs/{run_id}.log").read()


# --- pure helpers ------------------------------------------------------------

def test_normalize_export_drops_timestamp_and_crlf():
    raw = b"# 2026-11-25 14:04:38 by RouterOS 7.25\r\n# software id = X\r\n/ip address\r\nadd address=1.2.3.4/24\r\n"
    assert routeros.normalize_export(raw) == "# software id = X\n/ip address\nadd address=1.2.3.4/24\n"
    v6 = b"# nov/25/2026 14:04:38 by RouterOS 6.49.10\r\n/system identity\r\nset name=r\r\n"
    assert routeros.normalize_export(v6) == "/system identity\nset name=r\n"


def test_system_facts_keep_only_stable_values():
    res = b"   uptime: 3d\r\n  version: 7.25 (stable)\r\nfree-memory: 1MiB\r\n board-name: L009UiGS\r\n"
    rb = b"bad command name routerboard (line 1 column 9)\r\n"
    assert routeros.system_facts(res, rb) == "version: 7.25 (stable)\nboard-name: L009UiGS\n"


def test_error_line_and_export_issue():
    assert routeros.error_line(b"bad command name export (line 1 column 2)\r\n").startswith("bad command name")
    assert routeros.error_line(b"/ip address\r\nadd address=1.2.3.4/24\r\n") is None
    assert routeros.export_issue("# only a comment\n", None, 50) == "export contains no configuration"
    big = "/ip address\n" + "add address=x\n" * 40
    assert routeros.export_issue(big, big, 50) is None
    assert "fewer lines" in routeros.export_issue("/ip address\nadd address=x\n", big, 50)
    assert routeros.export_issue("/ip address\nadd address=x\n", big, 0) is None


def test_parse_file_time_formats():
    assert routeros.parse_file_time(b" 0 name=a.backup last-modified=2026-11-25 03:00:01\r\n") == \
        datetime(2026, 11, 25, 3, 0, 1)
    assert routeros.parse_file_time(b' 0 name="a.backup" creation-time=nov/25/2026 03:00:01\r\n') == \
        datetime(2026, 11, 25, 3, 0, 1)
    assert routeros.parse_file_time(b" 0 name=a.backup size=1\r\n") is None
    assert routeros.file_listed(b" 0 name=a.backup type=backup\r\n", "a.backup")
    assert not routeros.file_listed(b" 0 name=a.backup.old type=backup\r\n", "a.backup")


def test_backup_file_names():
    ok = ("backupkrake.backup", "flash/nightly.backup")
    bad = ("../x.backup", "x.rsc", "-x.backup", "a b.backup", 'x".backup')
    assert all(routeros.BACKUP_FILE_RE.match(n) for n in ok)
    assert not any(routeros.BACKUP_FILE_RE.match(n) for n in bad)


# --- end to end --------------------------------------------------------------

def test_export_snapshot_and_dedupe(router):
    host_id = make_router("ros-basic")
    rid = run(backup.run_backup(host_id))
    r = db.get_run(rid)
    assert r["status"] == "success", log_of(rid)
    snap1 = backup.host_dir("ros-basic") / r["snapshot"]
    export = (snap1 / "export.rsc").read_text()
    assert "by RouterOS" not in export and "\r" not in export
    assert 'private-key="SECRET-KEY="' in export
    system = (snap1 / "system.txt").read_text()
    assert "version: 7.25 (stable)" in system and "model: L009UiGS" in system and "uptime" not in system
    assert "SECRET-KEY" not in log_of(rid), "the export (with secrets) must not end up in the run log"
    assert r["stats"]["files"] == 2 and r["stats"]["transferred_size"] == r["stats"]["total_size"] > 0

    time.sleep(1.1)
    rid2 = run(backup.run_backup(host_id))
    r2 = db.get_run(rid2)
    assert r2["status"] == "success" and "no changes" in r2["summary"]
    assert r2["stats"]["transferred_size"] == 0
    snap2 = backup.host_dir("ros-basic") / r2["snapshot"]
    for f in ("export.rsc", "system.txt"):
        assert os.stat(snap2 / f).st_ino == os.stat(snap1 / f).st_ino, f

    time.sleep(1.1)
    (router / "export.rsc").write_text(EXPORT + "/system identity\nset name=changed\n")
    r3 = db.get_run(run(backup.run_backup(host_id)))
    snap3 = backup.host_dir("ros-basic") / r3["snapshot"]
    assert os.stat(snap3 / "export.rsc").st_ino != os.stat(snap2 / "export.rsc").st_ino
    assert os.stat(snap3 / "system.txt").st_ino == os.stat(snap2 / "system.txt").st_ino
    assert r3["stats"]["files_transferred"] == 1


def test_export_without_secrets(router):
    rid = run(backup.run_backup(make_router("ros-nosecrets", ros_show_sensitive=0)))
    r = db.get_run(rid)
    assert r["status"] == "success"
    export = (backup.host_dir("ros-nosecrets") / r["snapshot"] / "export.rsc").read_text()
    assert "SECRET-KEY" not in export and "/ip address" in export
    assert "show-sensitive" not in log_of(rid)


def test_binary_backup_file(router):
    (router / "backupkrake.backup").write_bytes(os.urandom(4096))
    host_id = make_router("ros-binary", ros_backup_file="backupkrake.backup")
    rid = run(backup.run_backup(host_id))
    r = db.get_run(rid)
    assert r["status"] == "success", log_of(rid)
    snap = backup.host_dir("ros-binary") / r["snapshot"]
    assert (snap / "backupkrake.backup").read_bytes() == (router / "backupkrake.backup").read_bytes()
    assert r["stats"]["files"] == 3

    # stale file: still downloaded, but the run warns
    old = time.time() - 5 * 86400
    os.utime(router / "backupkrake.backup", (old, old))
    time.sleep(1.1)
    r = db.get_run(run(backup.run_backup(host_id)))
    assert r["status"] == "warning" and "backupkrake.backup is 5 days old" in r["summary"]
    assert (backup.host_dir("ros-binary") / r["snapshot"] / "backupkrake.backup").exists()

    # missing file: export still saved, run warns
    (router / "backupkrake.backup").unlink()
    time.sleep(1.1)
    r = db.get_run(run(backup.run_backup(host_id)))
    assert r["status"] == "warning" and "not found on the router" in r["summary"]
    snap = backup.host_dir("ros-binary") / r["snapshot"]
    assert (snap / "export.rsc").exists() and not (snap / "backupkrake.backup").exists()


def test_refused_export_fails(router, monkeypatch):
    monkeypatch.setenv("FAKEROS_EXPORT_ERROR", "not enough permissions (9)")
    host_id = make_router("ros-denied")
    r = db.get_run(run(backup.run_backup(host_id)))
    assert r["status"] == "failed"
    assert "RouterOS refused /export" in r["summary"] and "sensitive" in r["summary"]
    assert backup.list_snapshots("ros-denied") == []


def test_unreachable_router(router, tmp_path, monkeypatch):
    flag = tmp_path / "offline"
    flag.touch()
    monkeypatch.setenv("FAKESSH_OFFLINE", str(flag))
    r = db.get_run(run(backup.run_backup(make_router("ros-offline"))))
    assert r["status"] == "failed" and "host unreachable" in r["summary"]


def test_connection_test(router):
    host = db.get_host(make_router("ros-conn"))
    ok, out = run(backup.test_connection(host))
    assert ok, out
    assert "fakerouter" in out and "/export works" in out and "SECRET-KEY" not in out


# --- web ---------------------------------------------------------------------

@pytest.fixture
def client():
    with TestClient(app) as c:
        r = c.post("/login", data={"username": "admin", "password": "test-pw"}, follow_redirects=False)
        assert r.status_code == 303
        yield c
    db.init()  # TestClient closed the DB; later modules' module-scoped fixtures need it open


def test_web_routeros_host(client, router):
    page = client.get("/hosts/new?scope=routeros").text
    assert "MikroTik router" in page and "/user group add name=backupkrake" in page
    assert "/system backup save" in page

    form = {"scope": "routeros", "name": "ros-web", "address": "router.lan", "user": "backupkrake", "port": "22",
            "paths": "", "schedule": "0 3 * * *", "enabled": "1", "keep_last": "3", "keep_daily": "7",
            "keep_weekly": "4", "keep_monthly": "12", "ros_show_sensitive": "1", "ros_backup_file": "../x.backup"}
    r = client.post("/hosts/new", data=form)
    assert "Binary backup file must be" in r.text

    form["ros_backup_file"] = "backupkrake.backup"
    form["pre_cmd"] = "rm -rf /"  # must not be stored for a router
    r = client.post("/hosts/new", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text
    url = r.headers["location"]
    host = db.get_host(int(url.rsplit("/", 1)[1]))
    assert host["scope"] == "routeros" and host["pre_cmd"] == "" and host["ros_backup_file"] == "backupkrake.backup"

    detail = client.get(url).text
    assert "MikroTik" in detail and "Verify against client" not in detail
    assert "Backups should work" in client.post(url + "/test").text

    (router / "backupkrake.backup").write_bytes(b"x" * 100)
    rid = run(backup.run_backup(host["id"]))
    snap = db.get_run(rid)["snapshot"]
    detail = client.get(url).text
    assert "Restore…" not in detail
    assert client.get(f"{url}/restore/{snap}").status_code == 400
    assert "export.rsc" in client.get(f"{url}/browse/{snap}").text
    assert client.post(url + "/verify", follow_redirects=False).status_code == 303

    # the host kind is shown next to the host in run lists, on the run page and the dashboard
    tag = 'title="MikroTik router: configuration export and binary backup">MikroTik</span>'
    for page in ("/runs", url, f"/runs/{rid}", "/"):
        assert tag in client.get(page).text, page
    assert db.list_runs(host_id=host["id"])[0]["host_scope"] == "routeros"

    # switching an existing router to another kind (or back) is refused
    r = client.post(url + "/edit", data={**form, "scope": "system", "paths": "/etc", "user": "root"})
    assert "switched to or from MikroTik router" in r.text
    assert db.get_host(host["id"])["scope"] == "routeros"

    key = client.get("/setup/backupkrake.pub")
    assert key.status_code == 200 and key.text.startswith("ssh-ed25519 ")
    assert "attachment" in key.headers["content-disposition"]
