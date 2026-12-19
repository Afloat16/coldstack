import fcntl
import gzip
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest
import speed

from coldmemory import ledger, owner_memory
from coldmemory import snapshot as snap
from coldmemory.snapshot import SnapshotError

ROOT = Path(__file__).resolve().parent.parent
QUESTION = "When do production deploys run?"


def _env(base):
    dirs = {name: base / name for name in ("home", "data", "config", "state", "cache", "t")}
    for path in dirs.values():
        path.mkdir(exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(dirs["home"]),
        "XDG_DATA_HOME": str(dirs["data"]),
        "XDG_CONFIG_HOME": str(dirs["config"]),
        "XDG_STATE_HOME": str(dirs["state"]),
        "XDG_CACHE_HOME": str(dirs["cache"]),
        "TMPDIR": str(dirs["t"]),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "COLDMEMORY_NO_USAGE_LOG": "1",
    }


def _cli(env, *argv):
    return subprocess.run([sys.executable, "-m", "coldmemory", *argv], capture_output=True, text=True, env=env,
                          cwd=env["HOME"], timeout=120, check=False)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """A real store from `coldmemory init`, with a ledger decision, owner rules and a WAL event database."""
    base = tmp_path_factory.mktemp("built")
    env = _env(base)
    notes = base / "notes"
    notes.mkdir()
    (notes / "deploy-policy.md").write_text("# Deploy policy\n\nProduction deploys run Thursday at 14:00 UTC.\n",
                                            encoding="utf-8")
    done = _cli(env, "init", str(notes), "--clients", "none", "--apply")
    assert done.returncode == 0, done.stderr
    store = Path(env["XDG_DATA_HOME"]) / "coldmemory"
    done = _cli(env, "decide", "--store", str(store), "deploy-freeze", "No deploys during the December freeze.")
    assert done.returncode == 0, done.stderr
    folder = ledger.book(store)
    owner_memory.promote(folder, "plain-english", "Talk to me in plain English.", source="chat:1")
    owner_memory.promote(folder, "ask-before-push", "Don't push until I've looked.", source="chat:2")
    db = sqlite3.connect(folder / "events.sqlite")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS t (n INTEGER PRIMARY KEY, v TEXT)")
    db.executemany("INSERT INTO t (v) VALUES (?)", [(f"row {i}",) for i in range(50)])
    db.commit()
    db.close()
    os.chmod(folder / "events.sqlite", 0o600)
    return env, store


@pytest.fixture
def store(built, tmp_path):
    copy = tmp_path / "store"
    shutil.copytree(built[1], copy, symlinks=True)
    return copy


@pytest.fixture
def archive(store, tmp_path):
    out = tmp_path / "out" / "backup.cmbackup.tar.gz"
    snap.create(store, out)
    return out


def _members(path):
    with tarfile.open(path, "r:gz") as tar:
        return [(m, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()]


def _write(path, members):
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for member, data in members:
            if data is None:
                tar.addfile(member)
            else:
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))


def _rewrite(src, dst, change):
    _write(dst, change(_members(src)))
    return dst


def _info(name, kind=tarfile.REGTYPE, link=""):
    member = tarfile.TarInfo(name)
    member.type, member.linkname, member.mode = kind, link, 0o600
    return member


def _manifest(path):
    return json.loads(dict((m.name, d) for m, d in _members(path))[snap.MANIFEST])


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(Path(root).rglob("*")) if p.is_file()
            and not snap._skipped(p.name)}


def _leftovers(parent):
    return sorted(p.name for p in Path(parent).iterdir() if ".restore-" in p.name or ".pre-restore-" in p.name
                  or ".failed-" in p.name or p.name.endswith(".tmp") or p.name.startswith(".snapshot-"))


# create

def test_create_lists_every_file_with_its_sha256(store, archive):
    manifest = _manifest(archive)
    on_disk = _tree(store)
    assert set(manifest["files"]) == set(on_disk)
    for rel, data in on_disk.items():
        if not data.startswith(snap.SQLITE_HEADER):
            assert manifest["files"][rel]["sha256"] == hashlib.sha256(data).hexdigest()
            assert manifest["files"][rel]["size"] == len(data)
    assert manifest["format"] == snap.FORMAT and manifest["version"] == snap.VERSION


def test_create_keeps_the_ledger_rules_bundle_and_index(archive):
    files = _manifest(archive)["files"]
    assert "_ledger/private/deploy-freeze.md" in files
    assert "_ledger/private/rules/plain-english.md" in files
    assert "_ledger/private/events.sqlite" in files
    assert any(rel.startswith(".coldmemory-index/") and rel.endswith(".sqlite") for rel in files)
    assert any(rel.endswith("/memory.json") for rel in files)


def test_create_skips_lock_temp_sidecar_and_socket_files(store, tmp_path, monkeypatch):
    (store / ".junk.tmp").write_text("partial")
    (store / "extra.sqlite-wal").write_text("wal")
    (store / "extra.sqlite-shm").write_text("shm")
    (store / "extra-journal").write_text("journal")
    (store / ".stage-abc").mkdir()
    (store / ".stage-abc" / "half.md").write_text("half")
    sock = socket.socket(socket.AF_UNIX)
    monkeypatch.chdir(store)
    sock.bind("w.sock")
    try:
        out = tmp_path / "b.tar.gz"
        snap.create(store, out)
    finally:
        sock.close()
    files = set(_manifest(out)["files"])
    assert not any(rel.endswith((".lock", ".tmp", "-wal", "-shm", "-journal", "w.sock")) for rel in files)
    assert not any(Path(rel).name == "lock" or rel.startswith(".stage-") for rel in files)


def test_create_does_not_follow_symlinks(store, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("outside the store")
    (store / "link.md").symlink_to(secret)
    (store / "linkdir").symlink_to(tmp_path)
    out = tmp_path / "b.tar.gz"
    snap.create(store, out)
    files = _manifest(out)["files"]
    assert "link.md" not in files and not any(rel.startswith("linkdir") for rel in files)
    assert all(m.isfile() for m, _ in _members(out))


def test_create_refuses_an_archive_inside_the_store(store):
    with pytest.raises(SnapshotError, match="outside the store"):
        snap.create(store, store / "b.tar.gz")


def test_create_refuses_a_missing_store(tmp_path):
    with pytest.raises(SnapshotError, match="no store"):
        snap.create(tmp_path / "nope", tmp_path / "b.tar.gz")


def test_create_writes_an_owner_only_archive(archive):
    assert (archive.stat().st_mode & 0o777) == 0o600


def test_create_leaves_no_temp_files(archive):
    assert _leftovers(archive.parent) == []


def test_create_failure_leaves_no_archive_and_keeps_the_old_one(store, tmp_path, monkeypatch):
    out = tmp_path / "b.tar.gz"
    out.write_bytes(b"previous backup")

    def boom(path):
        raise SnapshotError("simulated")

    monkeypatch.setattr(snap, "verify", boom)
    with pytest.raises(SnapshotError):
        snap.create(store, out)
    assert out.read_bytes() == b"previous backup"
    assert _leftovers(tmp_path) == []


def test_create_records_file_modes(store, tmp_path):
    (store / "readonly.md").write_text("x")
    os.chmod(store / "readonly.md", 0o400)
    out = tmp_path / "b.tar.gz"
    snap.create(store, out)
    assert _manifest(out)["files"]["readonly.md"]["mode"] == 0o400


def test_create_captures_uncheckpointed_wal_rows(store, tmp_path):
    path = store / "_ledger/private/events.sqlite"
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("INSERT INTO t (v) VALUES ('only in the wal')")
    db.commit()
    assert Path(f"{path}-wal").stat().st_size > 0
    out = tmp_path / "b.tar.gz"
    snap.create(store, out)
    db.close()
    target = tmp_path / "restored"
    snap.restore(out, target)
    copy = sqlite3.connect(target / "_ledger/private/events.sqlite")
    assert copy.execute("SELECT count(*) FROM t WHERE v='only in the wal'").fetchone() == (1,)
    assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not Path(target / "_ledger/private/events.sqlite-wal").exists()


def test_create_proceeds_once_a_held_lock_is_released(store, tmp_path):
    fd = os.open(store / "_ledger/private/.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    released = threading.Event()

    def release():
        released.set()
        os.close(fd)

    timer = threading.Timer(0.3, release)
    timer.start()
    started = time.monotonic()
    snap.create(store, tmp_path / "b.tar.gz")
    assert released.is_set()
    timer.join()
    speed.record("wait for release", (time.monotonic() - started) * 1000)
    snap.verify(tmp_path / "b.tar.gz")


def test_create_never_deadlocks_with_a_writer_that_nests_two_locks(store, tmp_path):
    held_first, wanted_second = store / "notes/lock", store / "_ledger/private/.lock"
    first = os.open(held_first, os.O_RDWR)
    fcntl.flock(first, fcntl.LOCK_EX)

    def writer():
        time.sleep(0.2)
        second = os.open(wanted_second, os.O_RDWR)
        fcntl.flock(second, fcntl.LOCK_EX)
        os.close(second)
        os.close(first)

    thread = threading.Thread(target=writer)
    thread.start()
    snap.create(store, tmp_path / "b.tar.gz")
    thread.join(timeout=10)
    assert not thread.is_alive()
    snap.verify(tmp_path / "b.tar.gz")


# verify

def test_verify_accepts_a_fresh_archive(archive):
    manifest = snap.verify(archive)
    assert manifest["files"]


@pytest.mark.parametrize("where", [0.25, 0.5, 0.75])
def test_verify_rejects_a_flipped_byte_that_changes_the_contents(archive, where):
    """Gzip can store the same bytes in more than one way, so a flipped bit may leave the contents as they were."""
    good = archive.read_bytes()
    data = bytearray(good)
    data[int(len(data) * where)] ^= 0x01
    archive.write_bytes(bytes(data))
    try:
        snap.verify(archive)
    except SnapshotError:
        return
    assert gzip.decompress(data) == gzip.decompress(good)


def test_verify_rejects_an_invalid_gzip_checksum(archive):
    data = bytearray(archive.read_bytes())
    data[-8] ^= 1
    archive.write_bytes(data)
    with pytest.raises(SnapshotError, match="corrupt"):
        snap.verify(archive)


def test_verify_rejects_a_truncated_archive(archive):
    archive.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
    with pytest.raises(SnapshotError, match="corrupt"):
        snap.verify(archive)


def test_verify_rejects_a_file_that_is_not_an_archive(tmp_path):
    bogus = tmp_path / "b.tar.gz"
    bogus.write_bytes(b"not a tarball at all")
    with pytest.raises(SnapshotError, match="corrupt"):
        snap.verify(bogus)


def test_verify_rejects_a_one_bit_flip_inside_a_stored_file(archive, tmp_path):
    def flip(members):
        out = []
        for member, data in members:
            if member.name == "vault/_ledger/private/deploy-freeze.md":
                data = bytes([data[0] ^ 0x01]) + data[1:]
            out.append((member, data))
        return out

    bad = _rewrite(archive, tmp_path / "bad.tar.gz", flip)
    with pytest.raises(SnapshotError, match="checksum mismatch: _ledger/private/deploy-freeze.md"):
        snap.verify(bad)


def test_verify_rejects_a_missing_file(archive, tmp_path):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz",
                   lambda ms: [(m, d) for m, d in ms if m.name != "vault/_ledger/private/deploy-freeze.md"])
    with pytest.raises(SnapshotError, match="missing: _ledger/private/deploy-freeze.md"):
        snap.verify(bad)


def test_verify_rejects_an_unlisted_extra_file(archive, tmp_path):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz", lambda ms: ms + [(_info("vault/planted.md"), b"hi")])
    with pytest.raises(SnapshotError, match="not in manifest: planted.md"):
        snap.verify(bad)


@pytest.mark.parametrize("name", ["vault/../evil.md", "../evil.md", "vault/a/../../evil.md", "/etc/evil",
                                  "vault/./x.md", "elsewhere/x.md", "vault"])
def test_verify_rejects_unsafe_member_paths(archive, tmp_path, name):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz", lambda ms: ms + [(_info(name), b"x")])
    with pytest.raises(SnapshotError, match="unsafe"):
        snap.verify(bad)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_verify_rejects_links(archive, tmp_path, kind):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz",
                   lambda ms: ms + [(_info("vault/link.md", kind, "/etc/passwd"), None)])
    with pytest.raises(SnapshotError, match="link in archive"):
        snap.verify(bad)


@pytest.mark.parametrize("kind", [tarfile.DIRTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_verify_rejects_non_file_entries(archive, tmp_path, kind):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz", lambda ms: ms + [(_info("vault/odd", kind), None)])
    with pytest.raises(SnapshotError, match="non-file"):
        snap.verify(bad)


def test_verify_rejects_a_duplicate_entry(archive, tmp_path):
    def dup(members):
        first = next((m, d) for m, d in members if m.name.startswith("vault/"))
        return members + [(_info(first[0].name), b"shadow")]

    bad = _rewrite(archive, tmp_path / "bad.tar.gz", dup)
    with pytest.raises(SnapshotError, match="duplicate"):
        snap.verify(bad)


def test_verify_rejects_an_archive_without_a_manifest(archive, tmp_path):
    bad = _rewrite(archive, tmp_path / "bad.tar.gz", lambda ms: [(m, d) for m, d in ms if m.name != snap.MANIFEST])
    with pytest.raises(SnapshotError, match="no SNAPSHOT_MANIFEST"):
        snap.verify(bad)


@pytest.mark.parametrize("body,match", [
    (b"{not json", "not valid JSON"),
    (b'{"format": "other", "version": 1, "files": {}, "dirs": []}', "not a ColdMemory snapshot"),
    (b'{"format": "coldmemory-snapshot", "version": 1, "files": [], "dirs": []}', "no file list"),
    (b'{"format": "coldmemory-snapshot", "version": 1, "dirs": [], '
     b'"files": {"../x": {"sha256": "0", "size": 0, "mode": 384}}}', "unsafe"),
    (b'{"format": "coldmemory-snapshot", "version": 1, "dirs": ["../up"], "files": {}}', "unsafe"),
])
def test_verify_rejects_a_bad_manifest(archive, tmp_path, body, match):
    swap = lambda ms: [(m, body if m.name == snap.MANIFEST else d) for m, d in ms]
    bad = _rewrite(archive, tmp_path / "bad.tar.gz", swap)
    with pytest.raises(SnapshotError, match=match):
        snap.verify(bad)


def test_verify_rejects_a_missing_archive(tmp_path):
    with pytest.raises(SnapshotError, match="no snapshot"):
        snap.verify(tmp_path / "absent.tar.gz")


# restore

def test_restore_into_a_new_folder_is_byte_identical(store, archive, tmp_path):
    target = tmp_path / "new" / "store"
    snap.restore(archive, target)
    original, restored = _tree(store), _tree(target)
    assert set(original) == set(restored)
    for rel, data in original.items():
        if not data.startswith(snap.SQLITE_HEADER):
            assert restored[rel] == data, rel
    assert _leftovers(target.parent) == []


def test_restore_keeps_modes_mtimes_and_private_folders(store, archive, tmp_path):
    target = tmp_path / "restored"
    snap.restore(archive, target)
    rel = "_ledger/private/deploy-freeze.md"
    assert (target / rel).stat().st_mode & 0o777 == (store / rel).stat().st_mode & 0o777
    assert int((target / rel).stat().st_mtime) == int((store / rel).stat().st_mtime)
    assert all(p.stat().st_mode & 0o077 == 0 for p in [target, *target.rglob("*")] if p.is_dir())


def test_restore_into_an_existing_empty_folder(archive, tmp_path):
    target = tmp_path / "empty"
    target.mkdir()
    snap.restore(archive, target)
    snap.verify_tree(_manifest(archive), target)


def test_restore_refuses_a_non_empty_folder_without_force(archive, tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "keep.md").write_text("mine")
    with pytest.raises(SnapshotError, match="--force"):
        snap.restore(archive, target)
    assert _tree(target) == {"keep.md": b"mine"}
    assert _leftovers(tmp_path) == []


def test_restore_with_force_replaces_and_drops_the_rollback(store, archive, tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")
    snap.restore(archive, target, force=True)
    assert not (target / "old.md").exists()
    snap.verify_tree(_manifest(archive), target)
    assert _leftovers(tmp_path) == []


def test_restore_never_touches_the_target_for_a_tampered_archive(archive, tmp_path):
    def flip(members):
        return [(m, (b"X" + d[1:]) if m.name.endswith("deploy-freeze.md") else d) for m, d in members]

    bad = _rewrite(archive, tmp_path / "bad.tar.gz", flip)
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")
    with pytest.raises(SnapshotError, match="checksum mismatch"):
        snap.restore(bad, target, force=True)
    assert _tree(target) == {"old.md": b"old store"}
    assert _leftovers(tmp_path) == []


def test_restore_rolls_back_when_a_step_fails_after_the_swap(archive, tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")

    def crash(path):
        assert (path / "_ledger/private/deploy-freeze.md").exists()
        raise OSError("disk pulled mid-restore")

    with pytest.raises(OSError, match="disk pulled"):
        snap.restore(archive, target, force=True, _after_swap=crash)
    assert _tree(target) == {"old.md": b"old store"}
    assert _leftovers(tmp_path) == []


def test_restore_rolls_back_when_the_swapped_store_fails_verification(archive, tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")

    def corrupt(path):
        (path / "_ledger/private/deploy-freeze.md").write_text("tampered after swap")

    with pytest.raises(SnapshotError, match="checksum mismatch"):
        snap.restore(archive, target, force=True, _after_swap=corrupt)
    assert _tree(target) == {"old.md": b"old store"}
    assert _leftovers(tmp_path) == []


def test_restore_cleans_up_when_extraction_fails(archive, tmp_path, monkeypatch):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")
    real, calls = os.fsync, []

    def flaky(fd):
        calls.append(fd)
        if len(calls) == 3:
            raise OSError("no space left on device")
        return real(fd)

    monkeypatch.setattr(snap.os, "fsync", flaky)
    with pytest.raises(OSError, match="no space"):
        snap.restore(archive, target, force=True)
    assert _tree(target) == {"old.md": b"old store"}
    assert _leftovers(tmp_path) == []


def test_restore_keeps_the_old_store_when_moving_it_aside_fails(archive, tmp_path, monkeypatch):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "old.md").write_text("old store")
    real = os.rename

    def refuse(src, dst):
        if Path(src) == target and ".pre-restore-" in Path(dst).name:
            raise OSError("something took the rollback name")
        return real(src, dst)

    monkeypatch.setattr(snap.os, "rename", refuse)
    with pytest.raises(OSError, match="rollback name"):
        snap.restore(archive, target, force=True)
    assert _tree(target) == {"old.md": b"old store"}
    assert _leftovers(tmp_path) == []


def test_restore_refuses_a_symlinked_target(archive, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "alias").symlink_to(real)
    with pytest.raises(SnapshotError, match="is a link"):
        snap.restore(archive, tmp_path / "alias", force=True)
    assert list(real.iterdir()) == []


def test_restore_refuses_an_archive_inside_the_target(archive, tmp_path):
    target = tmp_path / "t"
    target.mkdir()
    inside = target / "b.tar.gz"
    shutil.copy(archive, inside)
    with pytest.raises(SnapshotError, match="outside the folder"):
        snap.restore(inside, target, force=True)
    assert inside.exists()


def test_restore_refuses_a_file_target(archive, tmp_path):
    target = tmp_path / "file"
    target.write_text("x")
    with pytest.raises(SnapshotError, match="not a folder"):
        snap.restore(archive, target, force=True)


# continuity after restore

def test_cli_round_trip_gives_identical_ask_and_brief(built, tmp_path):
    env, store = built
    out = tmp_path / "backup.cmbackup.tar.gz"
    target = tmp_path / "moved" / "store"
    for argv in (("snapshot", "create", "--store", str(store), "--out", str(out)),
                 ("snapshot", "verify", str(out)),
                 ("snapshot", "restore", str(out), "--target", str(target))):
        done = _cli(env, *argv)
        assert done.returncode == 0, done.stderr
    assert "snapshot verified" in _cli(env, "snapshot", "verify", str(out)).stdout
    before = _cli(env, "ask", "--store", str(store), QUESTION)
    after = _cli(env, "ask", "--store", str(target), QUESTION)
    assert before.returncode == after.returncode == 0
    assert "Thursday at 14:00 UTC" in before.stdout
    assert after.stdout == before.stdout
    before = _cli(env, "brief", "--store", str(store), "--scope", "private")
    after = _cli(env, "brief", "--store", str(target), "--scope", "private")
    assert before.returncode == after.returncode == 0
    assert after.stdout == before.stdout and before.stdout.strip()


def test_owner_rules_and_decisions_survive_a_restore(store, archive, tmp_path):
    target = tmp_path / "restored"
    snap.restore(archive, target)
    old, new = ledger.book(store), ledger.book(target)
    assert [(r.key, r.quote) for r in owner_memory.rules(old)] == [(r.key, r.quote) for r in owner_memory.rules(new)]
    assert {r.key for r in owner_memory.rules(new)} == {"plain-english", "ask-before-push"}
    assert owner_memory.card(old) == owner_memory.card(new)
    assert ({k: d.quote for k, d in ledger.active_at(old).items()}
            == {k: d.quote for k, d in ledger.active_at(new).items()})
    assert ledger.active_at(new)["deploy-freeze"].quote == "No deploys during the December freeze."


def test_restored_store_accepts_new_writes(archive, tmp_path):
    target = tmp_path / "restored"
    snap.restore(archive, target)
    folder = ledger.book(target)
    ledger.decide(folder, "after-restore", "Writes work after a restore.", source="test")
    assert ledger.active_at(folder)["after-restore"].quote == "Writes work after a restore."


def test_cli_verify_reports_tampering_with_exit_one(built, archive, tmp_path):
    env, _ = built
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    archive.write_bytes(bytes(data))
    done = _cli(env, "snapshot", "verify", str(archive))
    assert done.returncode == 1 and "coldmemory snapshot:" in done.stderr


def test_cli_restore_refuses_a_non_empty_target(built, archive, tmp_path):
    env, _ = built
    target = tmp_path / "busy"
    target.mkdir()
    (target / "keep.md").write_text("mine")
    done = _cli(env, "snapshot", "restore", str(archive), "--target", str(target))
    assert done.returncode == 1 and "--force" in done.stderr
    assert (target / "keep.md").read_text() == "mine"


# concurrent writers

def test_snapshots_during_live_sqlite_writes_are_consistent(store, tmp_path):
    path = store / "_ledger/private/events.sqlite"
    stop, errors = threading.Event(), []

    def writer():
        db = sqlite3.connect(path, timeout=30)
        try:
            while not stop.is_set():
                with db:
                    db.execute("INSERT INTO t (v) VALUES ('a')")
                    db.execute("INSERT INTO t (v) VALUES ('b')")
        except Exception as error:
            errors.append(error)
        finally:
            db.close()

    thread = threading.Thread(target=writer)
    thread.start()
    counts = []
    try:
        for i in range(5):
            out = tmp_path / f"b{i}.tar.gz"
            snap.create(store, out)
            target = tmp_path / f"r{i}"
            snap.restore(out, target)
            copy = sqlite3.connect(target / "_ledger/private/events.sqlite")
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            count, = copy.execute("SELECT count(*) FROM t").fetchone()
            top, = copy.execute("SELECT max(n) FROM t").fetchone()
            copy.close()
            assert count == top and count % 2 == 0
            counts.append(count)
    finally:
        stop.set()
        thread.join()
    assert not errors
    assert counts == sorted(counts) and counts[-1] > 50


def test_snapshots_during_live_ledger_writes_are_consistent(store, tmp_path):
    folder = ledger.book(store)
    stop, errors, written = threading.Event(), [], []

    def writer():
        n = 0
        try:
            while not stop.is_set():
                ledger.decide(folder, f"live-{n % 5}", f"Live decision number {n}.", source="test")
                written.append(n)
                n += 1
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        while not written:
            time.sleep(0.01)
        for i in range(4):
            out = tmp_path / f"b{i}.tar.gz"
            snap.create(store, out)
            target = tmp_path / f"r{i}"
            snap.restore(out, target)
            active = ledger.active_at(ledger.book(target))
            assert active["deploy-freeze"].quote == "No deploys during the December freeze."
            for key, decision in active.items():
                if key.startswith("live-"):
                    assert decision.quote.startswith("Live decision number ")
            assert not list(ledger.book(target).glob(".*.tmp"))
    finally:
        stop.set()
        thread.join()
    assert not errors
