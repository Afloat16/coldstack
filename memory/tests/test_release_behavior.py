import errno
from argparse import Namespace

import pytest

from coldmemory import hub_cmd, ingest, limits, raw_log_fallback
from coldmemory.benchmarks import gauntlet
from coldmemory.hub_client import HubClient


def test_unsupported_special_file_is_a_refusal(tmp_path, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "operation not supported")

    with monkeypatch.context() as patch:
        patch.setattr(ingest.os, "open", unsupported)
        with pytest.raises(ingest.Refused, match="not a regular file"):
            ingest.read_bytes(tmp_path, "socket.md")


def test_exam_commits_do_not_launch_background_maintenance(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(gauntlet, "_checked", lambda argv, **kwargs: commands.append(argv))
    gauntlet._commit(tmp_path, "guide.md", "text", "add guide")
    assert len(commands) == 3
    assert all(argv[3:5] == ["-c", "maintenance.auto=false"] for argv in commands)


def test_unfinished_log_search_warns_once(tmp_path, capsys):
    (tmp_path / raw_log_fallback.FOLDER).mkdir(parents=True)
    assert raw_log_fallback.search(tmp_path, "walrus gateway", budget_ms=-1) == []
    assert capsys.readouterr().err.strip() == limits.NOTICE


@pytest.mark.parametrize("error, message", [(TimeoutError, "safety time limit"), (ConnectionError, "no hub answered")])
def test_hub_status_distinguishes_timeout_from_offline(monkeypatch, capsys, error, message):
    def fail(self):
        raise error()

    monkeypatch.setattr(HubClient, "health", fail)
    monkeypatch.setenv("HUB_TEST_TOKEN", "a" * 40)
    assert hub_cmd.status(Namespace(url="http://localhost", token_env="HUB_TEST_TOKEN")) == 1
    assert message in capsys.readouterr().err
