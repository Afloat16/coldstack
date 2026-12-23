import io
import json
import time
import urllib.error
import urllib.request

import pytest

from coldmemory import write_receipts
from coldmemory.__main__ import main
from coldmemory.context_dev.oauth import AuthMode, ContextAuthManager


FILE_KEY = "fixture key whose full value must stay private"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    monkeypatch.delenv("COLDMEMORY_NO_USAGE_LOG", raising=False)
    folder = tmp_path / "config/coldstack"
    folder.mkdir(parents=True)
    return folder


def write_private(path, text, mode=0o600):
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def test_status_authenticates_from_xdg_file_without_printing_key(config, capsys):
    write_private(config / "context-dev.key", FILE_KEY + "\n")
    main(["context", "status", "--json"])
    output = capsys.readouterr()
    assert json.loads(output.out) == {"mode": "api_key", "authenticated": True, "source": "api_key"}
    assert FILE_KEY not in output.out + output.err


def test_fallback_uses_explicit_home_and_env(tmp_path, config):
    folder = tmp_path / "other-home/.config/coldstack"
    folder.mkdir(parents=True)
    write_private(folder / "context-dev.key", FILE_KEY)
    auth = ContextAuthManager(home=tmp_path / "other-home", env={})
    assert auth.get_bearer_token() == (AuthMode.API_KEY, FILE_KEY)


@pytest.mark.parametrize("kind", ["loose", "symlink", "dangling", "multiline"])
def test_status_refuses_unsafe_key_files(config, capsys, kind):
    key_path = config / "context-dev.key"
    if kind == "loose":
        write_private(key_path, FILE_KEY, 0o644)
    elif kind in {"symlink", "dangling"}:
        target = config / "target"
        if kind == "symlink":
            write_private(target, FILE_KEY)
        key_path.symlink_to(target)
    else:
        write_private(key_path, FILE_KEY + "\nextra")

    with pytest.raises(SystemExit) as error:
        main(["context", "status", "--json"])
    message = str(error.value)
    assert {"loose": "0600", "symlink": "symlink", "dangling": "symlink", "multiline": "API key file"}[kind] in message
    output = capsys.readouterr()
    assert not output.out
    assert FILE_KEY not in message + output.err


def test_explicit_key_env_and_oauth_keep_precedence(config, monkeypatch):
    write_private(config / "context-dev.key", FILE_KEY, 0o644)
    write_private(config / "context-oauth.json", json.dumps({
        "client_id": "fixture-client", "access_token": "oauth-fixture",
        "expires_at": time.time() + 3600, "scope": "data:execute",
    }))
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "env-fixture")
    explicit = config / "explicit"
    write_private(explicit, "explicit-fixture")
    assert ContextAuthManager(key_file=explicit).get_bearer_token() == (AuthMode.API_KEY, "explicit-fixture")
    assert ContextAuthManager().get_bearer_token() == (AuthMode.API_KEY, "env-fixture")
    monkeypatch.delenv("CONTEXT_DEV_API_KEY")
    assert ContextAuthManager().get_bearer_token() == (AuthMode.OAUTH, "oauth-fixture")


@pytest.fixture
def scrape_requests(monkeypatch):
    calls = []

    def open_request(_, request, **kwargs):
        url = json.loads(request.data)["url"]
        calls.append((url, request.get_header("Authorization")))
        if url.endswith("/rejected"):
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", None,
                io.BytesIO(json.dumps({"message": "Rejected " + FILE_KEY}).encode()),
            )
        return io.BytesIO(json.dumps({"markdown": "# Saved\n\nFetched page."}).encode())

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_request)
    return calls


def sync_args(store):
    return ["sync-links", "--store", str(store), "--api-base", "http://127.0.0.1:8765", "--no-reindex", "--json"]


def test_sync_links_limits_fetches_and_uses_file_key(config, tmp_path, capsys, scrape_requests):
    write_private(config / "context-dev.key", FILE_KEY)
    args = sync_args(tmp_path / "store")
    first, second = "https://example.com/first", "https://example.com/second"
    args += ["--limit", "1", "--url", first, "--url", second]

    main(args)
    result = capsys.readouterr()
    assert len(json.loads(result.out)["written"]) == 1
    assert scrape_requests == [(first, "Bearer " + FILE_KEY)]
    assert FILE_KEY not in result.out + result.err

    main(args)
    assert json.loads(capsys.readouterr().out)["skipped"] == [first]
    assert scrape_requests == [(first, "Bearer " + FILE_KEY), (second, "Bearer " + FILE_KEY)]


@pytest.mark.parametrize("limit", ["0", "-1", "1.5"])
def test_sync_links_rejects_non_positive_integer_limit(tmp_path, capsys, limit):
    with pytest.raises(SystemExit) as error:
        main(sync_args(tmp_path / "store") + ["--limit", limit])
    assert error.value.code == 2
    assert "--limit" in capsys.readouterr().err
    assert not (tmp_path / "store").exists()


def test_sync_links_skips_malformed_saved_urls(config, tmp_path, capsys, scrape_requests):
    write_private(config / "context-dev.key", FILE_KEY)
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    view = store / "_ledger/private/views/streams.json"
    view.parent.mkdir(parents=True)
    view.write_text(json.dumps({"links:owner": {"links": [{"url": url} for url in [
        "https://example.com/page)", "https://example.com/page](text", "https://example.com/bad]tail",
        "https://example.com]/malformed-host", "https://example.com/Function_(math))",
    ]]}}), encoding="utf-8")

    main(sync_args(store))
    assert len(json.loads(capsys.readouterr().out)["written"]) == 2
    assert [url for url, _ in scrape_requests] == [
        "https://example.com/page", "https://example.com/Function_(math)",
    ]


def test_sync_links_redacts_file_key_in_failures_and_receipts(config, tmp_path, capsys, scrape_requests):
    write_private(config / "context-dev.key", FILE_KEY)
    store = tmp_path / "store"
    url = "https://example.com/rejected"
    with pytest.raises(SystemExit) as error:
        main(sync_args(store) + ["--url", url])
    assert error.value.code == 1
    assert scrape_requests == [(url, "Bearer " + FILE_KEY)]
    output = capsys.readouterr()
    assert "Rejected" in json.loads(output.out)["failed"][0]["reason"]
    assert FILE_KEY not in output.out + output.err
    receipt, = write_receipts.read(store)
    assert receipt["status"] == "failed" and "Rejected" in receipt["reason"]
    assert FILE_KEY not in json.dumps(receipt)
