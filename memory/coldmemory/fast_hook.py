"""Lean hook transport: python -I -S fast_hook.py <hook arguments>."""

import _socket
import os
import sys


def main():
    argv = sys.argv[1:]
    raw = sys.stdin.buffer.read()
    if not any(arg == '--store' or arg.startswith('--store=') for arg in argv):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import importlib
        argv = ['--store', importlib.import_module('coldmemory.active_store').resolve(), *argv]
    try:
        store = argv[argv.index('--store') + 1]
        root = os.path.join(os.path.realpath(os.path.expanduser(store)), '_ledger', 'private')
        address = os.path.join(root, 'watch.sock')
        if len(os.fsencode(address)) > 95:
            with open(os.path.join(root, 'watch.sock.path'), encoding='utf-8') as pointer:
                address = pointer.read().strip()
        args = b'\0'.join(os.fsencode(arg) for arg in argv)
        env = b'\0'.join(os.fsencode(key + '=' + os.environ[key]) for key in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'COLDMEMORY_NO_USAGE_LOG', 'XDG_STATE_HOME', 'TZ', 'COLDMEMORY_CLEAN_SLATE') if key in os.environ)
        client = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        try:
            client.settimeout(.2)
            client.connect(address)
            client.settimeout(min(.5, float(argv[argv.index('--deadline') + 1])) if '--deadline' in argv else .5)
            client.sendall(f'CMHOOK2 {len(args)} {len(raw)} {len(env)}\n'.encode() + args + raw + env)
            response = b''
            while len(response) <= 1048576:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response += chunk
                header, separator, output = response.partition(b'\n')
                if separator:
                    code, size = header.split()
                    size = int(size)
                    if code != b'0' or not 0 <= size <= 1048576:
                        break
                    if len(output) == size:
                        client.sendall(b'\x06')
                        sys.stdout.buffer.write(output)
                        return 0
        finally:
            client.close()
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return run_in_process(argv, raw)


def run_in_process(argv, raw):
    """No watcher answered: run the full hook in this interpreter instead of paying for a second one."""
    import importlib
    import io
    import site
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    site.main()
    sys.path.insert(0, root)
    os.environ['PYTHONPATH'] = root
    sys.stdin = io.StringIO(raw.decode(sys.stdin.encoding or 'utf-8', sys.stdin.errors or 'strict'))
    hook_cmd = importlib.import_module('coldmemory.hook_cmd')
    hook_cmd.watch_socket_tried = True
    try:
        return hook_cmd.main(argv) or 0
    finally:
        hook_cmd.watch_socket_tried = False


if __name__ == '__main__':
    sys.exit(main())
