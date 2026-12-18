"""Snapshot a ColdMemory store into one verified archive, check it, and restore it without losing the old copy.

An archive is a gzip tar holding SNAPSHOT_MANIFEST.json and the store under vault/. The manifest lists every file
with its SHA-256, size and mode. SQLite files are copied with SQLite's online backup, under the store's own ledger,
bundle and index locks, so a snapshot taken while agents write is consistent. Lock, temp, socket and SQLite
sidecar files are left out; ColdMemory recreates them.
"""

import contextlib
import fcntl
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

MANIFEST = "SNAPSHOT_MANIFEST.json"
ROOT = "vault"
FORMAT = "coldmemory-snapshot"
VERSION = 1
SQLITE_HEADER = b"SQLite format 3\x00"
EXCLUSIVE_LOCKS = (".lock", "lock")
SHARED_LOCKS = (".publish.lock",)
SKIP_SUFFIXES = (".lock", ".tmp", "-wal", "-shm", "-journal")
SKIP_DIR_PREFIXES = (".stage-", ".train-", ".runs-", "coldmemory-idx-")
SQLITE_TIMEOUT = 30.0
CHUNK = 1 << 20


class SnapshotError(ValueError):
    pass


def _sha256_stream(stream):
    digest, size = hashlib.sha256(), 0
    while block := stream.read(CHUNK):
        digest.update(block)
        size += len(block)
    return digest.hexdigest(), size


def _skipped(name):
    return name in EXCLUSIVE_LOCKS or name.endswith(SKIP_SUFFIXES)


def _walk(vault):
    """(relative path, absolute path, lstat) for every regular file to archive, plus every kept directory."""
    files, dirs = [], []
    for top, names, leaves in os.walk(vault):
        names[:] = sorted(n for n in names if not n.startswith(SKIP_DIR_PREFIXES)
                          and not os.path.islink(os.path.join(top, n)))
        for name in names:
            dirs.append(Path(top, name).relative_to(vault).as_posix())
        for name in sorted(leaves):
            path = Path(top, name)
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and not _skipped(name):
                files.append((path.relative_to(vault).as_posix(), path, info))
    return files, dirs


@contextlib.contextmanager
def _store_locks(vault):
    """Hold every ledger and bundle lock exclusively and every index publish lock shared.

    The others are only tried while one is held, and a miss releases them all before waiting on the busy one, so
    a writer that holds one lock while waiting for another can never deadlock with a snapshot."""
    wanted = []
    for top, names, leaves in os.walk(vault):
        names[:] = sorted(n for n in names if not os.path.islink(os.path.join(top, n)))
        for name in sorted(leaves):
            if name in EXCLUSIVE_LOCKS:
                wanted.append((Path(top, name), fcntl.LOCK_EX))
            elif name in SHARED_LOCKS:
                wanted.append((Path(top, name), fcntl.LOCK_SH))
    held, busy = {}, None
    try:
        while True:
            if busy is not None:
                path, mode = wanted[busy]
                held[busy] = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                fcntl.flock(held[busy], mode)
            for index, (path, mode) in enumerate(wanted):
                if index in held:
                    continue
                held[index] = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    fcntl.flock(held[index], mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    busy = index
                    break
            else:
                break
            for fd in held.values():
                os.close(fd)
            held = {}
        yield
    finally:
        for fd in held.values():
            os.close(fd)


def _is_sqlite(path):
    with open(path, "rb") as handle:
        return handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER


def _sqlite_copy(source, target):
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _inside(child, parent):
    child, parent = Path(child).resolve(), Path(parent).resolve()
    return child == parent or parent in child.parents


def create(vault, out):
    """Write a verified archive of the store at vault to out, atomically. Returns the manifest."""
    vault, out = Path(vault).expanduser().absolute(), Path(out).expanduser().absolute()
    if not vault.is_dir():
        raise SnapshotError(f"no store folder at {vault}")
    if _inside(out, vault):
        raise SnapshotError("write the snapshot outside the store folder")
    if out.is_dir():
        raise SnapshotError(f"--out {out} is a folder; give a file name, for example {out / 'backup.cmbackup.tar.gz'}")
    out.parent.mkdir(parents=True, exist_ok=True)
    files = {}
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=out.parent) as work:
        fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)
        try:
            with os.fdopen(fd, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
                    with _store_locks(vault):
                        listed, dirs = _walk(vault)
                        for index, (rel, path, info) in enumerate(listed):
                            source = path
                            if _is_sqlite(path):
                                source = Path(work, str(index))
                                _sqlite_copy(path, source)
                            with open(source, "rb") as handle:
                                digest, size = _sha256_stream(handle)
                                handle.seek(0)
                                member = tarfile.TarInfo(f"{ROOT}/{rel}")
                                member.size, member.mode, member.mtime = size, stat.S_IMODE(info.st_mode), info.st_mtime
                                tar.addfile(member, handle)
                            files[rel] = {"sha256": digest, "size": size, "mode": stat.S_IMODE(info.st_mode)}
                    manifest = {"format": FORMAT, "version": VERSION, "coldmemory": __version__,
                                "created": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                                "dirs": dirs, "files": files}
                    body = json.dumps(manifest, indent=1, sort_keys=True).encode()
                    member = tarfile.TarInfo(MANIFEST)
                    member.size, member.mode, member.mtime = len(body), 0o600, time.time()
                    tar.addfile(member, io.BytesIO(body))
                raw.flush()
                os.fsync(raw.fileno())
            os.chmod(tmp, 0o600)
            verify(tmp)
            os.replace(tmp, out)
            _fsync_dir(out.parent)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
    return manifest


def _member_path(name):
    """The store-relative path of one archive member, or an error for any name that could leave the store."""
    if "\\" in name or "\x00" in name:
        raise SnapshotError(f"unsafe name in archive: {name!r}")
    parts = name.split("/")
    if len(parts) < 2 or parts[0] != ROOT or any(p in ("..", ".", "") for p in parts):
        raise SnapshotError(f"unsafe path in archive: {name!r}")
    return "/".join(parts[1:])


def _read_manifest(data):
    try:
        manifest = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SnapshotError(f"{MANIFEST} is not valid JSON: {error}") from None
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
        raise SnapshotError(f"{MANIFEST} is not a ColdMemory snapshot v{VERSION} manifest")
    files, dirs = manifest.get("files"), manifest.get("dirs")
    if not isinstance(files, dict) or not isinstance(dirs, list):
        raise SnapshotError(f"{MANIFEST} has no file list")
    for rel, entry in files.items():
        _member_path(f"{ROOT}/{rel}")
        if (not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str)
                or not isinstance(entry.get("size"), int) or not isinstance(entry.get("mode"), int)):
            raise SnapshotError(f"{MANIFEST} entry for {rel} is malformed")
    for rel in dirs:
        if not isinstance(rel, str):
            raise SnapshotError(f"{MANIFEST} has a malformed folder entry")
        _member_path(f"{ROOT}/{rel}")
    return manifest


def _scan(archive, sink=None):
    """Check every member of archive against its manifest; with sink, also hand each file to sink(rel, stream, mtime)."""
    seen, members = {}, set()
    manifest = None
    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            for member in tar:
                if member.name in members:
                    raise SnapshotError(f"duplicate entry in archive: {member.name}")
                members.add(member.name)
                if member.issym() or member.islnk():
                    raise SnapshotError(f"link in archive: {member.name}")
                if not member.isfile():
                    raise SnapshotError(f"non-file entry in archive: {member.name}")
                if member.name == MANIFEST:
                    manifest = _read_manifest(tar.extractfile(member).read())
                    continue
                rel = _member_path(member.name)
                stream = tar.extractfile(member)
                if sink is None:
                    seen[rel] = _sha256_stream(stream)
                else:
                    seen[rel] = sink(rel, stream, member.mtime)
            # Tar stops at its end marker. Gzip checks the trailer only at EOF.
            while tar.fileobj.read(CHUNK):
                pass
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, zlib.error) as error:
        raise SnapshotError(f"archive is corrupt or unreadable: {error}") from None
    if manifest is None:
        raise SnapshotError(f"archive has no {MANIFEST}")
    _compare(manifest, seen)
    return manifest


def _compare(manifest, seen):
    listed = manifest["files"]
    missing = sorted(set(listed) - set(seen))
    extra = sorted(set(seen) - set(listed))
    changed = sorted(rel for rel in set(listed) & set(seen)
                     if (listed[rel]["sha256"], listed[rel]["size"]) != tuple(seen[rel]))
    problems = [f"{label}: {', '.join(names)}" for label, names in
                (("missing", missing), ("not in manifest", extra), ("checksum mismatch", changed)) if names]
    if problems:
        raise SnapshotError("snapshot failed verification; " + "; ".join(problems))


def verify(archive):
    """Read every byte of archive and check it against the manifest. Returns the manifest."""
    archive = Path(archive)
    if not archive.is_file():
        raise SnapshotError(f"no snapshot at {archive}")
    return _scan(archive)


def verify_tree(manifest, root):
    """Check a restored folder holds exactly the manifest's files, byte for byte, and no links."""
    seen = {}
    for top, names, leaves in os.walk(root):
        for name in names + leaves:
            path = Path(top, name)
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise SnapshotError(f"link or special file in restored store: {path}")
        for name in leaves:
            path = Path(top, name)
            if _skipped(name):
                continue
            with open(path, "rb") as handle:
                seen[path.relative_to(root).as_posix()] = _sha256_stream(handle)
    _compare(manifest, seen)


def _empty(path):
    return not path.exists() or (path.is_dir() and not path.is_symlink() and not any(path.iterdir()))


def restore(archive, target, *, force=False, _after_swap=None):
    """Restore archive into target. Never touches target before the archive verifies; with force, the old store
    is kept beside target until the new one verifies in place, and put back on any failure."""
    archive = Path(archive).expanduser().absolute()
    target = Path(target).expanduser().absolute()
    if target.is_symlink():
        raise SnapshotError(f"{target} is a link; restore into a real folder")
    if target.exists() and not target.is_dir():
        raise SnapshotError(f"{target} is not a folder")
    if not _empty(target) and not force:
        raise SnapshotError(f"{target} is not empty; pass --force to replace it (the old store is kept until the "
                            "restore verifies)")
    if _inside(archive, target):
        raise SnapshotError("keep the snapshot outside the folder being restored")
    manifest = verify(archive)
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))
    rollback = None
    try:
        os.chmod(stage, 0o700)
        for rel in manifest["dirs"]:
            (stage / rel).mkdir(mode=0o700, parents=True, exist_ok=True)

        def write(rel, stream, mtime):
            path = stage / rel
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            digest, size = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as handle:
                while block := stream.read(CHUNK):
                    digest.update(block)
                    size += len(block)
                    handle.write(block)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(path, manifest["files"][rel]["mode"] & 0o700 if rel in manifest["files"] else 0o600)
            os.utime(path, (mtime, mtime))
            return digest.hexdigest(), size

        _scan(archive, sink=write)
        verify_tree(manifest, stage)
        if target.exists():
            if _empty(target):
                target.rmdir()
            else:
                spare = Path(tempfile.mkdtemp(prefix=f".{target.name}.pre-restore-", dir=target.parent))
                spare.rmdir()
                os.rename(target, spare)
                rollback = spare
        os.rename(stage, target)
        stage = None
        _fsync_dir(target.parent)
        if _after_swap:
            _after_swap(target)
        verify_tree(manifest, target)
    except BaseException:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if rollback is not None:
            if target.exists():
                failed = Path(tempfile.mkdtemp(prefix=f".{target.name}.failed-", dir=target.parent))
                failed.rmdir()
                os.rename(target, failed)
                shutil.rmtree(failed, ignore_errors=True)
            os.rename(rollback, target)
            _fsync_dir(target.parent)
        raise
    if rollback is not None:
        shutil.rmtree(rollback)
    return manifest


def _summary(manifest):
    total = sum(entry["size"] for entry in manifest["files"].values())
    return f"{len(manifest['files'])} files, {total} bytes, taken {manifest['created']}"


def run(args):
    try:
        if args.action == "create":
            manifest = create(args.store, args.out)
            print(f"snapshot written to {args.out}: {_summary(manifest)}")
        elif args.action == "verify":
            manifest = verify(args.archive)
            print(f"snapshot verified: {_summary(manifest)}")
        else:
            manifest = restore(args.archive, args.target, force=args.force)
            print(f"restored {args.target}: {_summary(manifest)}")
    except (SnapshotError, sqlite3.Error) as error:
        print(f"coldmemory snapshot: {error}", file=sys.stderr)
        return 1
    return 0


def register(subparsers):
    from .hook_cmd import default_store

    sub = subparsers.add_parser("snapshot", help="back up, check and restore a store: coldmemory snapshot --help")
    actions = sub.add_subparsers(dest="action", required=True)
    make = actions.add_parser("create", help="write a verified snapshot archive of a store")
    make.add_argument("--store", default=str(default_store()), help="default: %(default)s")
    make.add_argument("--out", required=True, help="archive to write, for example backup.cmbackup.tar.gz")
    check = actions.add_parser("verify", help="check every byte of a snapshot archive against its manifest")
    check.add_argument("archive")
    back = actions.add_parser("restore", help="restore a verified snapshot into an empty or replaced folder")
    back.add_argument("archive")
    back.add_argument("--target", required=True, help="folder to restore into")
    back.add_argument("--force", action="store_true",
                      help="replace a non-empty folder; the old copy is kept until the restore verifies")
    for parser in (make, check, back):
        parser.set_defaults(run=run)
