"""An index updated with only the changed notes must equal a full build of the same vault."""

import json
import multiprocessing
import os
import random
import signal
import sqlite3
import time
from argparse import Namespace

import pytest

from coldmemory import cartridge_spec as spec
from coldmemory import disk_index, sync_cmd, verifier
from coldmemory.ingest import Corpus, parse_source
from coldmemory.multihop_retriever import DiskEngine
from coldmemory.verifier import NOTE_BLEND, _parse_iso_date, terms

WORDS = ("amber basil cedar delta ember fjord grape hazel ivory jade karma lemon mango nylon olive pearl quartz raven "
         "sable topaz umber velvet walnut xenon yarrow zephyr banana bananas harbor harbors budget release").split()
QUERIES = ("amber basil", "Which cedar budget is current?", "fjord grape release", "most recent olive pearl",
           "quartz", "harbour walnut", "velvet xenon yarrow zephyr", "what links to banana", "release in March 2026")


@pytest.fixture(autouse=True)
def own_index_folder(monkeypatch):
    for name in ("COLDMEMORY_INDEX_CACHE", "COLDMEMORY_NOTE_CACHE", "COLDMEMORY_WALK_SECONDS"):
        monkeypatch.delenv(name, raising=False)


class Vault:
    """Random notes with links, aliases, shared titles, supersessions, dates and a vocabulary that comes and goes."""

    def __init__(self, tmp_path, notes, seed=1):
        self.root, self.store, self.rng = tmp_path / "vault", tmp_path / "store", random.Random(seed)
        self.home, self.made = tmp_path, 0
        self.root.mkdir()
        for _ in range(notes):
            self.create()
        self.source = parse_source(f"obsidian:{self.root}")
        spec.warm_index(spec.compile_bundle(self.store, "notes", [self.source]))

    def paths(self):
        return sorted(self.root.rglob("*.md"))

    def write(self, path):
        rng, others = self.rng, self.paths()
        pick = lambda: rng.choice(others).stem if others else "nothing"  # noqa: E731
        head = [f"title: {rng.choice(WORDS)} {rng.randrange(12)}", f"tags: [{rng.choice(WORDS)}, {rng.choice(WORDS)}]"]
        head += [f"aliases: [{rng.choice(WORDS)} alias]"] * (rng.random() < 0.3)
        head += [f"date: 2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"] * (rng.random() < 0.6)
        head += [f"entities: [{rng.choice(WORDS)} corp]"] * (rng.random() < 0.3)
        head += [f"supersedes: '[[{pick()}]]'"] * (rng.random() < 0.1)
        body = []
        for number in range(rng.randint(0, 4)):
            body += [f"## {rng.choice(WORDS)} {number}", " ".join(rng.choices(WORDS, k=rng.randint(3, 40))) + ".",
                     f"Only here: unique{rng.randrange(10**6)}x and {''.join(rng.choices('abcdefgh', k=7))}."]
        body += [f"See [[{pick()}]] and [more]({pick()}.md)."] * (rng.random() < 0.7)
        path.parent.mkdir(exist_ok=True)
        path.write_text("\n".join(["---", *head, "---", *body]) + "\n", encoding="utf-8")

    def create(self):
        self.made += 1
        self.write(self.root / self.rng.choice(("", "a", "b", "Zed")) / f"note-{self.rng.randrange(1000):03d}-{self.made}.md")

    def change(self):
        kind = self.rng.choice(("create", "edit", "edit", "rename", "delete", "touch"))
        path = self.rng.choice(self.paths())
        if kind == "create":
            self.create()
        elif kind == "edit":
            self.write(path)
        elif kind == "rename":
            self.made += 1
            path.rename(path.with_name(f"moved-{self.made}.md"))
        elif kind == "delete":
            path.unlink()
        else:
            os.utime(path)
        return kind

    def sync(self):
        payload, _ = sync_cmd.sync_store(Namespace(store=str(self.store), id="notes"), home=self.home, env={})
        return payload["bundles"][0]["status"]

    def live(self):
        return spec.load(self.store, "notes")


def contents(index):
    """Everything that decides an answer, with posting offsets replaced by the lists they point at. File times are left
    out: a file that was only touched keeps its place in the index."""
    con = index._con
    found = {table: con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
             for table in ("lg_names", "lg_members", "lg_labels", "bundle_graph")}
    found["notes"] = [row[:5] + row[7:] for row in con.execute("SELECT * FROM notes ORDER BY 1")]
    found["trigrams"] = con.execute("SELECT * FROM trigrams ORDER BY 1, 2, 3").fetchall()
    found["terms"] = [(term, *(list(part) for part in (*index._uint32_pair(sec, df), *index._uint32_pair(note, note_df))))
                      for term, df, sec, note_df, note
                      in con.execute("SELECT term, df, sec_off, note_df, note_off FROM terms ORDER BY term")]
    for name in ("norm", "note_norm", "_spans", "date_ords", "_doc_meta"):
        found[name] = list(getattr(index, name))
    found["headings"] = bytes(index._headings)
    found["meta"] = {k: v for k, v in index.meta.items()
                     if k not in ("pair_id", "bin_crc32", "walked_at", "ceil_average", "ceil_avg_note")}
    return found


def assert_same_index(updated, full, bundle):
    mine, theirs = contents(updated), contents(full)
    for part in theirs:
        assert mine[part] == theirs[part], part
    engine = verifier.Engine(bundle)
    engine.close()
    engine._disk_index = updated
    for term in full.iter_terms():
        numbers, shares, _ = updated.ceiling_blocks(term)
        exact = dict(zip(*full.ceiling_blocks(term)[:2]))
        order = list(zip([-share for share in shares], numbers))
        assert order == sorted(order) and len(numbers) == len(exact), term
        scale, extra = engine._ceiling_slack(term)
        assert all(share * scale + extra >= exact[n] * (1 - 1e-12) for n, share in zip(numbers, shares)), term
    engine._disk_index = None


def full_build(bundle, folder, streaming=False):
    folder.mkdir(mode=0o700)
    paths = folder / "full.sqlite", folder / "full.bin"
    if streaming:
        disk_index.build_disk_index_streaming(*paths, bundle)
    else:
        corpus = Corpus(bundle.sources)
        corpus.refresh()
        disk_index.build_disk_index_in_memory(*paths, bundle, corpus, terms, _parse_iso_date, NOTE_BLEND)
    return disk_index.DiskIndex.open(*paths, bundle)


def answers(bundle):
    engine = DiskEngine(bundle)
    try:
        engine.refresh()
        ranked = [[(h.key, h.section, h.score, h.coverage) for h in engine.search(q, 20)[0]] for q in QUERIES]
        return ranked, [engine.ask(q) for q in QUERIES]
    finally:
        engine.close()


def no_full_build(monkeypatch):
    """Fail the test if anything but an update builds an index, however far the averages drift."""
    monkeypatch.setattr(disk_index, "MAX_DRIFT", 100)
    for name in ("build_disk_index_in_memory", "build_disk_index_streaming"):
        monkeypatch.setattr(verifier, name, lambda *a, **k: pytest.fail("full build"))


def assert_equals_full_build(vault, folder, streaming=False):
    bundle = vault.live()
    updated, full = disk_index.open_index(bundle), full_build(bundle, folder, streaming)
    try:
        assert_same_index(updated, full, bundle)
    finally:
        updated.close()
        full.close()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_fifty_synced_changes_equal_a_full_build(tmp_path, monkeypatch, seed):
    vault = Vault(tmp_path, 60, seed)
    seen = set()
    with monkeypatch.context() as patched:
        no_full_build(patched)
        for number in range(50):
            seen.add(vault.change())
            vault.sync()
            if number % 10 == 9:
                assert_equals_full_build(vault, tmp_path / f"full-{number}", streaming=number == 49)
    assert seen == {"create", "edit", "rename", "delete", "touch"}
    bundle = vault.live()
    updated = answers(bundle)
    monkeypatch.setenv("COLDMEMORY_INDEX_CACHE", str(tmp_path / "fresh"))
    monkeypatch.setattr(verifier, "open_sibling_index", lambda bundle: None)
    assert updated == answers(bundle)
    assert any(updated[0])


def test_changes_between_questions_equal_a_full_build(tmp_path, monkeypatch):
    """The open engine's own path: no sync, the next question indexes the changed notes."""
    vault = Vault(tmp_path, 40, 7)
    bundle = vault.live()
    engine = DiskEngine(bundle)
    try:
        engine.ask(QUERIES[0])
        with monkeypatch.context() as patched:
            no_full_build(patched)
            for _ in range(50):
                vault.change()
                engine.ask(vault.rng.choice(QUERIES))
            vault.create()
            engine.refresh()
        full = full_build(bundle, tmp_path / "full")
        try:
            assert_same_index(engine._disk_index, full, bundle)
        finally:
            full.close()
    finally:
        engine.close()


def test_only_changed_notes_are_read_and_tokenized(tmp_path, monkeypatch):
    vault = Vault(tmp_path, 30)
    path = vault.paths()[5]
    path.write_text("# Solo\n\nThe solitary marmalade.\n")
    read, real = [], Corpus.read
    monkeypatch.setattr(Corpus, "read", staticmethod(lambda source, rel: read.append(rel) or real(source, rel)))
    monkeypatch.setattr(disk_index.NoteLinesCache, "get", lambda self, note: pytest.fail(f"read {note.key}"))
    assert vault.sync() == "updated"
    assert set(read) == {path.relative_to(vault.root).as_posix()}


def test_failed_update_keeps_the_last_index_and_falls_back(tmp_path, monkeypatch):
    vault = Vault(tmp_path, 20)
    old = vault.live()
    before = {p.name: p.read_bytes() for p in (vault.store / ".coldmemory-index").glob("idx-*")}
    vault.create()
    with monkeypatch.context() as patched:
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        patched.setattr(disk_index, "_change_phrases", broken)
        patched.setattr(verifier, "build_disk_index_in_memory", broken)
        assert vault.sync() == "updated"
    folder = vault.store / ".coldmemory-index"
    assert {p.name: p.read_bytes() for p in folder.glob("idx-*")} == before
    assert not list(folder.glob(".idx-*"))
    disk_index.open_index(old).close()
    DiskEngine(vault.live()).ask(QUERIES[0])
    assert_equals_full_build(vault, tmp_path / "full")


@pytest.mark.parametrize("damage", ["bin", "version", "missing"])
def test_unusable_last_index_means_one_full_build(tmp_path, monkeypatch, damage):
    vault = Vault(tmp_path, 20)
    [sql], [binary] = (list((vault.store / ".coldmemory-index").glob(f"idx-*.{kind}")) for kind in ("sqlite", "bin"))
    if damage == "bin":
        data = bytearray(binary.read_bytes())
        data[-4] ^= 1
        binary.write_bytes(data)
    elif damage == "version":
        with sqlite3.connect(sql) as con:
            con.execute("UPDATE meta SET v = '0' WHERE k = 'schema_version'")
        con.close()
    else:
        sql.unlink()
    full, real = [], verifier.build_disk_index_in_memory
    monkeypatch.setattr(verifier, "build_disk_index_in_memory", lambda *a, **k: full.append(1) or real(*a, **k))
    vault.create()
    vault.sync()
    assert len(full) == 1
    assert_equals_full_build(vault, tmp_path / "full")
    vault.write(vault.paths()[0])
    vault.sync()
    assert len(full) == 1


def test_large_drift_means_a_full_build(tmp_path, monkeypatch):
    vault = Vault(tmp_path, 20)
    full, real = [], verifier.build_disk_index_in_memory
    monkeypatch.setattr(verifier, "build_disk_index_in_memory", lambda *a, **k: full.append(1) or real(*a, **k))
    (vault.root / "long.md").write_text("# Long\n\n" + "amber basil cedar " * 2000)
    vault.sync()
    assert len(full) == 1
    assert_equals_full_build(vault, tmp_path / "full")


def _edit_forever(home, store):
    while True:
        sync_cmd.sync_store(Namespace(store=store, id="notes"), home=home, env={})


def test_killed_updates_never_leave_a_wrong_index(tmp_path):
    vault = Vault(tmp_path, 40, 9)
    context = multiprocessing.get_context("fork")
    for number in range(12):
        for _ in range(3):
            vault.change()
        writer = context.Process(target=_edit_forever, args=(tmp_path, str(vault.store)))
        writer.start()
        time.sleep(0.01 + number * 0.012)
        os.kill(writer.pid, signal.SIGKILL)
        writer.join()
        DiskEngine(vault.live()).ask(QUERIES[0])
    vault.create()
    vault.sync()
    assert_equals_full_build(vault, tmp_path / "full")
    assert json.loads((vault.store / "notes" / "current.json").read_bytes())["active"] == vault.live().revision
