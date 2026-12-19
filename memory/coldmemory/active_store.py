"""The one resolver for which store a command uses when --store is omitted.

Order: an explicit --store (handled by each command), COLDMEMORY_STORE, the pointer file that init, connect and
watch save (`${XDG_CONFIG_HOME:-~/.config}/coldmemory/active-store.json`), then `$XDG_DATA_HOME/coldmemory` or
`~/.local/share/coldmemory`. The hook fast path imports this module, so it loads only os and sys up front.
"""

import os
import sys


def _base(variable, fallback, home, env):
    configured = env.get(variable, "")
    if configured and os.path.isabs(configured):
        return configured
    return os.path.join(os.path.expanduser("~") if home is None else str(home), *fallback)


def pointer_path(home=None, env=None):
    env = os.environ if env is None else env
    return os.path.join(_base("XDG_CONFIG_HOME", (".config",), home, env), "coldmemory", "active-store.json")


def fallback_store(home=None, env=None):
    """The built-in location, ignoring COLDMEMORY_STORE and the saved pointer."""
    env = os.environ if env is None else env
    return os.path.abspath(os.path.join(_base("XDG_DATA_HOME", (".local", "share"), home, env), "coldmemory"))


def saved_store(home=None, env=None):
    """The store saved in the pointer file, or None. A damaged pointer is reported on stderr and ignored."""
    path = pointer_path(home, env)
    try:
        with open(path, encoding="utf-8") as source:
            import json
            store = json.load(source)["store"]
        if not os.path.isabs(store):
            raise ValueError("store is not an absolute path")
        return store
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.stderr.write(f"coldmemory: ignoring {path} ({type(error).__name__}: {error}); "
                         "run 'coldmemory init' or 'coldmemory connect --apply' with --store to save it again\n")
        return None


def configured_store(home=None, env=None):
    """The store selected by the environment or a saved pointer, without guessing a fallback."""
    env = os.environ if env is None else env
    configured = env.get("COLDMEMORY_STORE", "").strip()
    if configured:
        if home is not None and (configured == "~" or configured.startswith("~/")):
            configured = str(home) + configured[1:]
        return os.path.abspath(os.path.expanduser(configured))
    return saved_store(home, env)


def resolve(home=None, env=None):
    """The active store as an absolute path string, for a command run without --store."""
    return configured_store(home, env) or fallback_store(home, env)


def default_store(home=None, env=None):
    from pathlib import Path

    return Path(resolve(home, env))


def save(store, home=None, env=None):
    """Save store as the active one. A read-only config folder is reported, not fatal."""
    import json
    from pathlib import Path
    from .live_cards import _atomic

    path = Path(pointer_path(home, env))
    content = json.dumps({"store": os.path.abspath(store)}) + "\n"
    try:
        if path.is_file() and path.read_bytes() == content.encode():
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _atomic(path, content)
    except OSError as error:
        sys.stderr.write(f"coldmemory: could not save the active store in {path}: {error}\n")
