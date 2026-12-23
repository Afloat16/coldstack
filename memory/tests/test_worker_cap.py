import os
from unittest.mock import patch

import pytest

from coldmemory import disk_index, ingest, workers


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "_CGROUP", tmp_path)
    monkeypatch.setattr(workers, "_MEMBERSHIP", tmp_path / "membership")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 64)
    return tmp_path


@pytest.mark.parametrize("limit, expected", [
    ("100000 100000", 1), ("200000 100000", 2), ("max 100000", 8),
    ("50000 100000", 1), ("150000 100000", 1), ("900000 100000", 8),
    ("bad", 8), ("100000 0", 8),
])
def test_service_quota(cgroup, limit, expected):
    workers._MEMBERSHIP.write_text("0::/user.slice/watch.service\n", encoding="utf-8")
    service = cgroup / "user.slice/watch.service"
    service.mkdir(parents=True)
    (service / "cpu.max").write_text(limit, encoding="utf-8")
    assert workers.effective_cpu_count() == expected


def test_parent_quota(cgroup):
    workers._MEMBERSHIP.write_text("0::/service\n", encoding="utf-8")
    (cgroup / "service").mkdir()
    (cgroup / "service/cpu.max").write_text("max 100000", encoding="utf-8")
    (cgroup / "cpu.max").write_text("200000 100000", encoding="utf-8")
    assert workers.effective_cpu_count() == 2


@pytest.mark.parametrize("quota, expected", [("300000", 3), ("-1", 8)])
def test_v1(cgroup, quota, expected):
    workers._MEMBERSHIP.write_text("5:cpu,cpuacct:/watch\n", encoding="utf-8")
    folder = cgroup / "cpu,cpuacct/watch"
    folder.mkdir(parents=True)
    (folder / "cpu.cfs_quota_us").write_text(quota, encoding="utf-8")
    (folder / "cpu.cfs_period_us").write_text("100000", encoding="utf-8")
    assert workers.effective_cpu_count() == expected


def test_fallback(cgroup, monkeypatch):
    monkeypatch.delattr(os, "sched_getaffinity")
    assert workers.effective_cpu_count() == 64
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert workers.effective_cpu_count() == 1


@pytest.mark.parametrize("override, expected", [(None, 1), (4, 4)])
def test_pool_sizes(cgroup, override, expected):
    (cgroup / "cpu.max").write_text("100000 100000", encoding="utf-8")
    source = ingest.Source("vault", "notes", str(cgroup))
    corpus = ingest.Corpus([source], load_cache=False, workers=override)
    with patch("concurrent.futures.ProcessPoolExecutor", side_effect=RuntimeError("pool")) as pool:
        with pytest.raises(RuntimeError, match="pool"):
            corpus._read_all([None] * ingest.PARALLEL_READS)
        assert pool.call_args.args[0] == expected
        args = (cgroup / "index.sqlite", cgroup / "index.bin", "id", "rev", 1,
                [], None, None, False, 100, [], override)
        with pytest.raises(RuntimeError, match="pool"):
            disk_index._streaming_build_worker(args)
        assert pool.call_count == 2
        assert pool.call_args.args[0] == expected
