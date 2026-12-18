import hashlib
import os
from types import SimpleNamespace

import pytest

from coldmemory import cartridge_spec as spec
from coldmemory import ingest, sync_cmd

NOTES = 8


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("COLDMEMORY_NOTE_CACHE", raising=False)
    monkeypatch.delenv("COLDMEMORY_INDEX_CACHE", raising=False)
    monkeypatch.delenv("COLDMEMORY_WALK_SECONDS", raising=False)
    vaults = {}
    for name in ("one", "two"):
        vault = tmp_path / name
        vault.mkdir(mode=0o700)
        for i in range(NOTES):
            path = vault / f"{i}.md"
            path.write_text(f"# Subject {name} {i}\nPolicy {i} applies.\n")
            path.chmod(0o600)
        spec.compile_bundle(tmp_path / "store", name, [ingest.Source("obsidian", name, str(vault))])
        vaults[name] = vault
    monkeypatch.setattr(ingest, "PARALLEL_READS", 4)
    batches = []

    def counted(todo):
        batches.append(len(todo))
        return [ingest._read_or_refusal(item) for item in todo]

    monkeypatch.setattr(ingest.Corpus, "_read_all", staticmethod(counted))
    warmed = SimpleNamespace(path=tmp_path / "store", home=tmp_path, vaults=vaults, batches=batches)
    assert _sync(warmed) == {"one": "unchanged", "two": "unchanged"}
    assert any((tmp_path / "store" / ".coldmemory-index").glob("*.sqlite"))
    return warmed


def _sync(store):
    store.batches.clear()
    result, code = sync_cmd.sync_store(SimpleNamespace(store=store.path), home=store.home, env={})
    assert code == 0
    return {b["id"]: b["status"] for b in result["bundles"]}


def _pools(store):
    return sum(1 for n in store.batches if n >= ingest.PARALLEL_READS)


def test_metadata_only_change_rereads_only_touched_files_without_a_pool(store):
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}
    assert sum(store.batches) == 0 and _pools(store) == 0
    touched = sorted(store.vaults["one"].glob("*.md"))[:2]
    for path in touched:
        os.chmod(path, 0o600)
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}
    assert sum(store.batches) == len(touched) and _pools(store) == 0


def test_same_size_edit_with_restored_mtime_is_compiled(store):
    path = store.vaults["one"] / "3.md"
    info = path.stat()
    path.write_text(path.read_text().replace("Policy 3", "Policy 9"))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_size == info.st_size and path.stat().st_mtime_ns == info.st_mtime_ns
    assert _sync(store) == {"one": "updated", "two": "unchanged"}
    assert spec.load(store.path, "one").graph["one/3.md"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_deleted_added_and_symlinked_notes_are_compiled(store):
    vault = store.vaults["one"]
    (vault / "1.md").unlink()
    assert _sync(store)["one"] == "updated"
    assert "one/1.md" not in spec.load(store.path, "one").graph
    (vault / "new.md").write_text("# New\nFresh policy.\n")
    (vault / "new.md").chmod(0o600)
    assert _sync(store)["one"] == "updated"
    assert "one/new.md" in spec.load(store.path, "one").graph
    target = store.home / "outside.md"
    target.write_text("# Outside\nNot a note.\n")
    (vault / "2.md").unlink()
    (vault / "2.md").symlink_to(target)
    assert _sync(store)["one"] == "updated"
    assert "one/2.md" not in spec.load(store.path, "one").graph


def test_missing_index_falls_back_to_a_full_read(store):
    for path in (store.path / ".coldmemory-index").iterdir():
        path.unlink()
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}
    assert store.batches == [NOTES] * 4 and _pools(store) == 4
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}
    assert sum(store.batches) == 0


def test_trained_bundle_is_still_skipped(store, monkeypatch):
    monkeypatch.setattr(spec.Bundle, "trained", property(lambda self: self.id == "two"))
    assert _sync(store) == {"one": "unchanged", "two": "skipped_trained"}


def test_approved_queue_entries_follow_their_sources(store):
    graph = spec.load(store.path, "one").graph
    entry = spec.record_note(store.path, "one", "Policy zero", "Keep policy zero.",
                             [{"key": "one/0.md", "sha256": graph["one/0.md"]["sha256"]}])
    spec.approve(store.path, "one", entry)
    _sync(store)
    assert spec.load(store.path, "one").manifest["counts"]["approved_notes"] == 1
    os.chmod(store.vaults["one"] / "0.md", 0o600)
    assert _sync(store)["one"] == "unchanged"
    (store.vaults["one"] / "0.md").write_text("# Subject one 0\nPolicy 0 changed.\n")
    assert _sync(store)["one"] == "updated"
    counts = spec.load(store.path, "one").manifest["counts"]
    assert counts["approved_notes"] == 0 and counts["outdated_approved_notes"] == 1


def test_index_rebuilt_after_an_edit_does_not_hide_it(store):
    (store.vaults["two"] / "4.md").write_text("# Subject two 4\nPolicy 4 was replaced.\n")
    spec.warm_index(spec.load(store.path, "two"))
    assert _sync(store) == {"one": "unchanged", "two": "updated"}
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}


def test_approval_of_an_older_version_stays_outdated_without_recompiling(store):
    entry = spec.record_note(store.path, "two", "Old policy", "Keep the old policy.",
                             [{"key": "two/1.md", "sha256": "0" * 64}])
    spec.approve(store.path, "two", entry)
    _sync(store)
    assert spec.load(store.path, "two").manifest["counts"]["outdated_approved_notes"] == 1
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}


def _expected_graph(vault):
    return {f"{vault.name}/{p.name}": hashlib.sha256(p.read_bytes()).hexdigest()
            for p in vault.glob("*.md") if not p.is_symlink()}


@pytest.mark.parametrize("action", ["chmod", "edit", "add", "delete", "symlink"])
def test_walk_throttle_does_not_hide_changes_from_sync(store, monkeypatch, action):
    monkeypatch.setenv("COLDMEMORY_WALK_SECONDS", "3600")
    vault = store.vaults["one"]
    path = vault / "3.md"
    if action == "chmod":
        os.chmod(path, 0o600)
    if action == "edit":
        info = path.stat()
        path.write_text(path.read_text().replace("Policy 3", "Policy 9"))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    if action == "add":
        (vault / "added.md").write_text("# Added\nNew policy.\n")
        (vault / "added.md").chmod(0o600)
    if action in ("delete", "symlink"):
        path.unlink()
    if action == "symlink":
        target = store.home / "outside.md"
        target.write_text("# Outside\nNot a note.\n")
        path.symlink_to(target)
    expected = "unchanged" if action == "chmod" else "updated"
    assert _sync(store) == {"one": expected, "two": "unchanged"}
    if action == "chmod":
        assert sum(store.batches) == 1 and _pools(store) == 0
    graph = spec.load(store.path, "one").graph
    assert {key: entry["sha256"] for key, entry in graph.items()} == _expected_graph(vault)
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}


def test_source_root_replaced_by_symlink_drops_its_notes(tmp_path, monkeypatch):
    monkeypatch.delenv("COLDMEMORY_NOTE_CACHE", raising=False)
    monkeypatch.delenv("COLDMEMORY_INDEX_CACHE", raising=False)
    monkeypatch.delenv("COLDMEMORY_WALK_SECONDS", raising=False)
    first, second = tmp_path / "first", tmp_path / "second"
    for vault in (first, second):
        vault.mkdir(mode=0o700)
        (vault / "n.md").write_text(f"# Sample\n{vault.name}\n")
        (vault / "n.md").chmod(0o600)
    sources = [ingest.Source("obsidian", v.name, str(v)) for v in (first, second)]
    spec.compile_bundle(tmp_path / "store", "notes", sources)
    synced = SimpleNamespace(path=tmp_path / "store", home=tmp_path, batches=[])
    assert _sync(synced) == {"notes": "unchanged"}
    first.rename(tmp_path / "moved")
    first.symlink_to(tmp_path / "moved", target_is_directory=True)
    assert _sync(synced) == {"notes": "updated"}
    assert sorted(spec.load(synced.path, "notes").graph) == ["second/n.md"]


def test_index_that_cannot_open_falls_back_to_a_full_read(store, monkeypatch):
    monkeypatch.setenv("COLDMEMORY_INDEX_CACHE", "~coldmemory-no-such-user/index")
    assert _sync(store) == {"one": "unchanged", "two": "unchanged"}
    assert sum(store.batches) == 2 * NOTES
    (store.vaults["one"] / "0.md").unlink()
    assert _sync(store)["one"] == "updated"
    assert "one/0.md" not in spec.load(store.path, "one").graph
