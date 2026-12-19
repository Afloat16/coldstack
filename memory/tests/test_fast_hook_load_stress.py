import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coldmemory import __main__, card_router, live_cards
from coldmemory.event_log import EventStore, scan_reality_paths
from coldmemory.watch_socket import WatchSocket, socket_path

FAST_HOOK = str(Path(__main__.__file__).with_name('fast_hook.py'))
CALLERS, CALLS = 20, 200


@pytest.fixture
def short_store():
    """A store whose socket path is short: with a long one and no watcher, the hook never tries the socket."""
    with tempfile.TemporaryDirectory(prefix='c', dir='/tmp') as directory:
        _store(Path(directory))
        assert socket_path(directory) == Path(directory).resolve() / '_ledger/private/watch.sock'
        yield Path(directory)


def _store(tmp_path):
    notes = tmp_path / 'notes'
    notes.mkdir()
    (notes / 'proof.md').write_text('Status: READY\n')
    store = EventStore(tmp_path)
    try:
        scan_reality_paths(store, [notes])
        live_cards.materialize_views(store, tmp_path / '_ledger/private/views')
    finally:
        store.close()


def _call(tmp_path, index, *extra):
    command = [sys.executable, '-I', '-S', FAST_HOOK, '--store', str(tmp_path), '--no-capture', '--no-meter', *extra]
    event = json.dumps(dict(hook_event_name='UserPromptSubmit', session_id='load-' + str(index), prompt='proof status'))
    start = time.perf_counter()
    done = subprocess.run(command, input=event, text=True, capture_output=True, check=True, timeout=30,
                          env=dict(os.environ, COLDMEMORY_NO_USAGE_LOG='1'))
    elapsed = time.perf_counter() - start
    assert 'READY' in json.loads(done.stdout)['hookSpecificOutput']['additionalContext'], done.stderr
    return elapsed


def _percentiles(values):
    ordered = sorted(values)
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000
    return dict(p50_ms=round(pick(.5), 2), p95_ms=round(pick(.95), 2), p99_ms=round(pick(.99), 2))


def test_parallel_hook_callers_get_one_request_each(tmp_path):
    _store(tmp_path)
    server = WatchSocket(tmp_path)
    lock, served, routed = threading.Lock(), [], []
    original_raw, original_route = server.raw_hook, server.route

    def raw_hook(*args, **kwargs):
        start = time.perf_counter()
        try:
            return original_raw(*args, **kwargs)
        finally:
            with lock:
                served.append(time.perf_counter() - start)

    def route(request):
        with lock:
            routed.append(request)
        return original_route(request)

    server.raw_hook, server.route = raw_hook, route
    server.start()
    assert server.server.request_queue_size >= CALLERS
    try:
        with ThreadPoolExecutor(CALLERS) as pool:
            client = list(pool.map(lambda i: _call(tmp_path, i), range(CALLS)))
    finally:
        server.close()
    metrics = dict(client=_percentiles(client), server=_percentiles(served), served=len(served), routed=len(routed))
    print('fast_hook load', json.dumps(metrics))
    assert len(served) == CALLS and len(routed) == CALLS, metrics


def test_slow_watcher_answer_is_awaited_not_repeated(tmp_path):
    _store(tmp_path)
    server = WatchSocket(tmp_path)
    original_raw, original_route = server.raw_hook, server.route
    routed = []

    def slow_raw_hook(*args, **kwargs):
        time.sleep(.06)
        return original_raw(*args, **kwargs)

    server.raw_hook = slow_raw_hook
    server.route = lambda request: routed.append(request) or original_route(request)
    server.start()
    try:
        _call(tmp_path, 0)
    finally:
        server.close()
    assert len(routed) == 1


def test_server_waits_as_long_as_the_hook_client(tmp_path, monkeypatch):
    _store(tmp_path)
    server = WatchSocket(tmp_path)
    server.start()
    handler, timeouts = server.server.RequestHandlerClass, queue.Queue()
    original = handler.finish

    def finish(self):
        timeouts.put(self.connection.gettimeout())
        original(self)

    monkeypatch.setattr(handler, 'finish', finish)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(socket_path(tmp_path)))
        assert timeouts.get(timeout=30) >= .5
    finally:
        server.close()


def test_stale_socket_falls_back_without_waiting(short_store):
    path = socket_path(short_store)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()
    elapsed = _call(short_store, 0)
    assert path.exists() and elapsed < 30


def test_silent_socket_is_bounded_by_the_hook_deadline(short_store):
    path = socket_path(short_store)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
        silent.bind(str(path))
        silent.listen(1)
        start = time.perf_counter()
        _call(short_store, 0, '--deadline', '2')
        elapsed = time.perf_counter() - start
        silent.settimeout(1)
        asked = silent.accept()[0]
        with asked:
            assert asked.recv(7) == b'CMHOOK2'
    assert elapsed < 30


def test_warm_reply_keeps_cards_when_the_host_is_slow(tmp_path, monkeypatch):
    _store(tmp_path)
    server = WatchSocket(tmp_path)
    server.refresh()
    real = time.monotonic
    calls = [0]

    def preempted():
        calls[0] += 1
        return real() + .005 * calls[0]

    slow = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith('_')})
    slow.monotonic = preempted
    monkeypatch.setattr(card_router, 'time', slow)
    monkeypatch.setattr(live_cards, 'time', slow)
    event = json.dumps(dict(hook_event_name='UserPromptSubmit', session_id='slow', prompt='proof status'))
    output = server.raw_hook(['--store', str(tmp_path), '--no-capture', '--no-meter'], event)
    assert calls[0] > 3 and b'READY' in output[0]
