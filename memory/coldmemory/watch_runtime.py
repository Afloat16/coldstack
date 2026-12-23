"""What keeps one long-running `coldmemory watch` well behaved: one instance per store, clean stops, a status file,
and a wait that ends early on file events. The fingerprint scan in watch_cmd stays the only judge of what changed."""

from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import fcntl
import json
import os
import signal
import threading
import time

from . import ingest, ledger

LOCK_NAME = ".watch.lock"
STATUS_NAME = ".watch.json"
ACTIVE_POLL = 1.0
LOCK_TRIES = 5


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _try_lock(fd, mode):
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


@contextmanager
def single_instance(store_path):
    """Hold the store's watch lock. The kernel drops it when the process dies, so a crash never leaves it stuck."""
    fd = os.open(store_path / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        for attempt in range(LOCK_TRIES):
            if _try_lock(fd, fcntl.LOCK_EX):
                break
            if attempt < LOCK_TRIES - 1:
                time.sleep(0.05)
        else:
            pid = read_status(store_path).get("pid")
            raise ValueError(f"another watcher{f' (pid {pid})' if pid else ''} is already running for {store_path}; "
                             "see 'coldmemory watch --status'")
        yield
    finally:
        os.close(fd)


def is_running(store_path):
    try:
        fd = os.open(store_path / LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        return not _try_lock(fd, fcntl.LOCK_SH)
    finally:
        os.close(fd)


def read_status(store_path):
    try:
        found = json.loads((store_path / STATUS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


class Status:
    """The running watcher's last known state, replaced in one step. Losing a write never stops the watcher."""

    def __init__(self, store_path, **fields):
        self.path = store_path / STATUS_NAME
        self.fields = {"pid": os.getpid(), "started_at": now(), "updates": 0, **fields}

    def write(self, state, **fields):
        self.fields.update(fields, state=state)
        with suppress(OSError):
            ledger._write(self.path, json.dumps(self.fields))


def report(store_path, as_json, out):
    """Print the watcher's status. Exit code 0 when it runs, 3 when it does not."""
    running, last = is_running(store_path), read_status(store_path)
    if not running and last and last.get("state") != "stopped":
        last["state"] = "crashed"
    if as_json:
        print(json.dumps({**last, "store": str(store_path), "running": running}), file=out)
        return 0 if running else 3
    if running:
        print(f"ColdMemory watch: running (pid {last.get('pid')}, {last.get('state')}, {last.get('backend')}) "
              f"since {last.get('started_at')}", file=out)
    elif last:
        ending = "did not shut down cleanly" if last["state"] == "crashed" else "stopped cleanly"
        print(f"ColdMemory watch: not running (the last watcher, pid {last.get('pid')}, {ending})", file=out)
    else:
        print("ColdMemory watch: not running", file=out)
    if last.get("last_update_at"):
        print(f"  Last update: {last['last_update_at']} ({last.get('last_elapsed_ms')} ms, "
              f"{last.get('updates')} since start)", file=out)
    if last.get("error"):
        print(f"  Error:       {last['error']}", file=out)
    return 0 if running else 3


class Stop:
    """SIGTERM and SIGINT end a waiting watcher at once. A running update finishes first; a second signal ends it now."""

    def __init__(self):
        self.asked = self.waiting = False
        self._previous = {}

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM):
                self._previous[number] = signal.signal(number, self._handle)
        return self

    def __exit__(self, *_):
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    def _handle(self, *_):
        again, self.asked = self.asked, True
        if self.waiting or again:
            raise KeyboardInterrupt

    @contextmanager
    def wait(self):
        self.waiting = True
        try:
            if self.asked:
                raise KeyboardInterrupt
            yield
        finally:
            self.waiting = False

    def pause(self, seconds):
        with self.wait():
            time.sleep(seconds)


def _wakes(roots, path):
    """False for events on hidden, skipped and non-note files. A wrong False costs one interval, never a missed change."""
    for root in roots:
        if path.startswith(root + os.sep):
            parts = path[len(root) + 1:].split(os.sep)
            name = parts[-1].lower()
            if not any(part.startswith(".") or part in ingest.SKIP_DIRS for part in parts) and (
                    name.endswith(ingest.SUFFIXES) or "." not in name or parts[0] == "raw"):
                return True
    return False


class Waiter:
    """Wait for the next look at the notes: until a file event when `watchfiles` is installed, else by polling,
    faster for a while after a change. With events, every interval still gets a full look."""

    def __init__(self, interval, stop, *, sleep_fn=None, notice=None):
        self.interval, self.stop, self.sleep_fn, self.notice = interval, stop, sleep_fn, notice
        self.delay, self.roots, self.events = interval, None, None
        self.watch = None
        if sleep_fn is None:
            try:
                from watchfiles import watch
            except ImportError:
                pass
            else:
                self.watch = watch

    @property
    def backend(self):
        return "watchfiles" if self.watch else "polling"

    def changed(self):
        self.delay = min(self.interval, ACTIVE_POLL)

    def next(self, roots):
        """True when file events, not the clock, ended the wait."""
        if self.watch:
            roots = tuple(sorted(root for root in roots if os.path.isdir(root)))
            if roots != self.roots:
                self.close()
                self.roots = roots
                if roots:
                    self.events = self.watch(*roots, watch_filter=None, yield_on_timeout=True, step=50,
                                             debounce=200, rust_timeout=int(self.interval * 1000),
                                             ignore_permission_denied=True)
                    return True
            if self.events is not None:
                deadline = time.monotonic() + self.interval
                try:
                    with self.stop.wait():
                        while True:
                            if any(_wakes(self.roots, path) for _, path in next(self.events)):
                                return True
                            if time.monotonic() >= deadline:
                                return False
                except (OSError, RuntimeError, StopIteration) as error:
                    self.close()
                    self.watch = None
                    if self.notice:
                        self.notice(f"file events unavailable, polling instead: {error}")
        delay, self.delay = self.delay, min(self.interval, self.delay * 2)
        if self.sleep_fn is not None:
            self.sleep_fn(delay)
        else:
            self.stop.pause(delay)
        return False

    def close(self):
        if self.events is not None:
            self.events.close()
            self.events = None
