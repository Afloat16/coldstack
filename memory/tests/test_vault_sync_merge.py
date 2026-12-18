import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coldmemory import ledger, memory_control, owner_memory, vault_merge

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def private_umask():
    old = os.umask(0o077)
    yield
    os.umask(old)


@pytest.fixture
def base(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path


def vault(base, name, notes=None):
    root = base / name
    (root / "notes").mkdir(parents=True)
    for rel, text in (notes or {}).items():
        path = root / "notes" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def decide(root, key, quote, when, scope="private", **kw):
    return ledger.decide(ledger.book(root, scope), key, quote, decided=when, **kw)


def tree(root):
    found = {}
    for top in ("notes", "_ledger"):
        for path in sorted((root / top).rglob("*")):
            if path.is_file() and not path.name.startswith(".") and path.name != "write-receipts.jsonl":
                found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def digest(root):
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def merge(a, b, out, **kw):
    return vault_merge.merge(a, b, out, **kw)


def cli(*args):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-m", "coldmemory", *map(str, args)], capture_output=True, text=True,
                          env=env, cwd=ROOT, timeout=120)


def ask(store, question):
    result = cli("ask", "--store", store, "--local-unsigned", question)
    assert result.returncode == 0, result.stderr
    return result.stdout


def in_force(root, scope="private"):
    return {d.key: d for d in ledger.load(ledger.book(root, scope))}


T1, T2, T3 = "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00"


# Disjoint content

def test_disjoint_notes_both_copied(base):
    a = vault(base, "a", {"deploy.md": "# Deploys\n\nDeploys run on Tuesdays at noon.\n"})
    b = vault(base, "b", {"pager.md": "# Pager\n\nThe pager key sits in the blue drawer.\n"})
    report = merge(a, b, base / "m")
    assert set(tree(base / "m")) == {"notes/deploy.md", "notes/pager.md"}
    assert {i["path"] for i in report["added"]} == {"notes/deploy.md", "notes/pager.md"}
    assert report["conflicts"] == []


def test_disjoint_decisions_both_in_force(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "deploy-day", "Deploys run on Tuesdays", T1)
    decide(b, "pager-owner", "Sam carries the pager", T1)
    merge(a, b, base / "m")
    assert {k: d.quote for k, d in in_force(base / "m").items()} == {
        "deploy-day": "Deploys run on Tuesdays", "pager-owner": "Sam carries the pager"}


def test_disjoint_notes_recallable_with_ask(base):
    a = vault(base, "a", {"deploy.md": "# Deploys\n\nDeploys run on Tuesdays at noon.\n"})
    b = vault(base, "b", {"pager.md": "# Pager\n\nThe pager key sits in the blue drawer.\n"})
    report = merge(a, b, base / "m")
    assert report["indexed_notes"] == 2
    assert "Deploys run on Tuesdays at noon." in ask(base / "m", "When do deploys run?")
    assert "The pager key sits in the blue drawer." in ask(base / "m", "Where is the pager key?")


def test_disjoint_decisions_recallable_with_ask(base):
    a = vault(base, "a", {"readme.md": "# Readme\n\nTeam notes live here.\n"})
    b = vault(base, "b")
    decide(b, "plan-price", "The pro plan costs 12 dollars a month", T1)
    merge(a, b, base / "m")
    assert "The pro plan costs 12 dollars a month" in ask(base / "m", "How much does the pro plan cost?")


def test_nested_note_folders_kept(base):
    a = vault(base, "a", {"team/ops/runbook.md": "# Runbook\n\nRestart the worker first.\n"})
    b = vault(base, "b", {"team/sales/pricing.md": "# Pricing\n\nAnnual plans get two months free.\n"})
    merge(a, b, base / "m")
    assert set(tree(base / "m")) == {"notes/team/ops/runbook.md", "notes/team/sales/pricing.md"}


def test_scopes_merged_separately(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "tone", "Write plainly", T1, scope="private")
    decide(b, "tone", "Write formally", T1, scope="orch")
    report = merge(a, b, base / "m")
    assert in_force(base / "m", "private")["tone"].quote == "Write plainly"
    assert in_force(base / "m", "orch")["tone"].quote == "Write formally"
    assert report["conflicts"] == []


def test_turns_unioned_without_duplicates(base):
    a, b = vault(base, "a"), vault(base, "b")
    ledger.remember_turn(ledger.book(a, "private"), "remember: ship on Fridays", when=T1)
    shared = (ledger.book(a, "private") / "turns.jsonl").read_bytes()
    ledger.book(b, "private").mkdir(parents=True, mode=0o700)
    (ledger.book(b, "private") / "turns.jsonl").write_bytes(shared)
    ledger.remember_turn(ledger.book(b, "private"), "remember: freeze on Thursdays", when=T2)
    merge(a, b, base / "m")
    lines = (ledger.book(base / "m", "private") / "turns.jsonl").read_bytes().splitlines()
    assert len(lines) == 2 and len(set(lines)) == 2


# Identical content and idempotency

def test_identical_note_merged_once(base):
    a = vault(base, "a", {"x.md": "# X\n\nSame words.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nSame words.\n"})
    report = merge(a, b, base / "m")
    assert list(tree(base / "m")) == ["notes/x.md"]
    assert report["identical"] == 1 and report["added"] == []


def test_identical_decision_merged_once(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "deploy-day", "Deploys run on Tuesdays", T1)
    decide(b, "deploy-day", "Deploys run on Tuesdays", T2)
    report = merge(a, b, base / "m")
    assert report["identical"] == 1 and report["conflicts"] == []
    assert not (ledger.book(base / "m", "private") / "history").exists()


def test_identical_words_prefer_locked_copy(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "law", "Never force-push main", T1)
    decide(b, "law", "Never force-push main", T1, locked=True)
    merge(a, b, base / "m")
    assert in_force(base / "m")["law"].locked


def test_merge_a_with_itself_is_a(base):
    a = vault(base, "a", {"x.md": "# X\n\nOne.\n", "sub/y.md": "# Y\n\nTwo.\n"})
    decide(a, "price", "Ten dollars", T1)
    decide(a, "price", "Twelve dollars", T2)
    decide(a, "law", "Never force-push", T1, locked=True)
    report = merge(a, a.parent / "a", base / "m")
    assert tree(base / "m") == tree(a)
    assert report["conflicts"] == [] and report["added"] == []


def test_merge_again_with_b_changes_nothing(base):
    a = vault(base, "a", {"x.md": "# X\n\nA words.\n", "only-a.md": "# A\n\nMine.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB words.\n", "only-b.md": "# B\n\nTheirs.\n"})
    decide(a, "price", "Ten dollars", T1)
    decide(b, "price", "Ten dollars", T1)
    decide(b, "price", "Twelve dollars", T2)
    decide(a, "law", "Ship Fridays", T1, locked=True)
    decide(b, "law", "Ship Mondays", T2)
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    merge(a, b, base / "m1")
    merge(base / "m1", b, base / "m2")
    assert tree(base / "m2") == tree(base / "m1")


def test_merge_three_times_stays_stable(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n"})
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    merge(a, b, base / "m1")
    merge(base / "m1", b, base / "m2")
    merge(base / "m2", b, base / "m3")
    assert tree(base / "m3") == tree(base / "m1")


def test_merge_is_deterministic(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n", "y.md": "# Y\n\nY.\n"})
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    r1 = merge(a, b, base / "m1")
    r2 = merge(a, b, base / "m2")
    assert tree(base / "m1") == tree(base / "m2")
    assert (base / "m1" / "MERGE_CONFLICTS.json").read_bytes() == (base / "m2" / "MERGE_CONFLICTS.json").read_bytes()
    assert r1["conflicts"] == r2["conflicts"]


def test_shared_history_not_duplicated(base):
    a, b = vault(base, "a"), vault(base, "b")
    for root in (a, b):
        decide(root, "price", "Ten dollars", T1)
        decide(root, "price", "Twelve dollars", T2)
    merge(a, b, base / "m")
    assert len(list((ledger.book(base / "m", "private") / "history").glob("*.md"))) == 1


# Cross-vault supersession

def test_newer_b_price_retires_older_a_price(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 12 dollars a month", T2)
    report = merge(a, b, base / "m")
    assert in_force(base / "m")["plan-price"].quote == "The pro plan costs 12 dollars a month"
    assert report["superseded"][0]["kept_from"] == "b" and report["conflicts"] == []


def test_older_price_lives_only_in_history(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 12 dollars a month", T2)
    merge(a, b, base / "m")
    folder = ledger.book(base / "m", "private")
    assert [d.quote for d in ledger.history(folder, "plan-price")] == ["The pro plan costs 10 dollars a month"]
    assert "10 dollars" not in (folder / "plan-price.md").read_text(encoding="utf-8")


def test_no_stale_bleed_through_ask(base):
    a, b = vault(base, "a", {"r.md": "# Readme\n\nTeam notes.\n"}), vault(base, "b")
    decide(a, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 10 dollars a month", T1)
    decide(b, "plan-price", "The pro plan costs 12 dollars a month", T2)
    merge(a, b, base / "m")
    answer = ask(base / "m", "How much does the pro plan cost?")
    assert '"The pro plan costs 12 dollars a month"' in answer
    assert '"The pro plan costs 10 dollars a month"' not in answer


def test_newer_a_beats_older_b(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "plan-price", "Ten dollars", T1)
    decide(a, "plan-price", "Twelve dollars", T2)
    decide(b, "plan-price", "Ten dollars", T1)
    report = merge(a, b, base / "m")
    assert in_force(base / "m")["plan-price"].quote == "Twelve dollars"
    assert report["superseded"][0]["kept_from"] == "a"


def test_supersession_through_long_chain(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "price", "Ten dollars", T1)
    for quote, when in (("Ten dollars", T1), ("Eleven dollars", T2), ("Twelve dollars", T3)):
        decide(b, "price", quote, when)
    merge(a, b, base / "m")
    assert in_force(base / "m")["price"].quote == "Twelve dollars"


def test_supersession_is_symmetric(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "price", "Ten dollars", T1)
    decide(b, "price", "Ten dollars", T1)
    decide(b, "price", "Twelve dollars", T2)
    merge(a, b, base / "ab")
    merge(b, a, base / "ba")
    assert in_force(base / "ab")["price"].quote == in_force(base / "ba")["price"].quote == "Twelve dollars"


def test_forgotten_key_stays_forgotten(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "promo", "Run the spring promo", T1)
    decide(b, "promo", "Run the spring promo", T1)
    ledger.forget(ledger.book(a, "private"), "promo", when=T2)
    report = merge(a, b, base / "m")
    assert "promo" not in in_force(base / "m")
    assert report["retracted"][0]["key"] == "promo"


def test_new_value_after_forget_is_not_dropped(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "promo", "Run the spring promo", T1)
    ledger.forget(ledger.book(a, "private"), "promo", when=T2)
    decide(b, "promo", "Run the summer promo", T3)
    merge(a, b, base / "m")
    assert in_force(base / "m")["promo"].quote == "Run the summer promo"


# Locked rules

def test_locked_rule_in_a_beats_unlocked_edit_in_b(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Fridays", T1, locked=True)
    decide(b, "release-day", "Releases ship on Mondays", T3)
    report = merge(a, b, base / "m")
    d = in_force(base / "m")["release-day"]
    assert d.quote == "Releases ship on Fridays" and d.locked
    assert report["locked_kept"][0]["kept_from"] == "a" and report["conflicts"] == []


def test_locked_rule_in_b_beats_unlocked_in_a(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Mondays", T3)
    decide(b, "release-day", "Releases ship on Fridays", T1, locked=True)
    merge(a, b, base / "m")
    assert in_force(base / "m")["release-day"].quote == "Releases ship on Fridays"


def test_locked_rule_beats_unlocked_even_when_unlocked_supersedes(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Fridays", T1, locked=True)
    decide(b, "release-day", "Releases ship on Fridays", T1)
    decide(b, "release-day", "Releases ship on Mondays", T2)
    merge(a, b, base / "m")
    assert in_force(base / "m")["release-day"].quote == "Releases ship on Fridays"


def test_unlocked_loser_kept_in_history(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Fridays", T1, locked=True)
    decide(b, "release-day", "Releases ship on Mondays", T3)
    report = merge(a, b, base / "m")
    saved = base / "m" / report["locked_kept"][0]["saved_to"]
    assert "Releases ship on Mondays" in saved.read_text(encoding="utf-8")


def test_locked_rule_update_in_both_locked_follows_chain(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "law", "Review every PR", T1, locked=True)
    decide(b, "law", "Review every PR", T1, locked=True)
    decide(b, "law", "Review every PR before merge", T2)
    report = merge(a, b, base / "m")
    d = in_force(base / "m")["law"]
    assert d.quote == "Review every PR before merge" and d.locked and report["conflicts"] == []


def test_two_different_locked_values_conflict(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "law", "Ship Fridays", T1, locked=True)
    decide(b, "law", "Ship Mondays", T2, locked=True)
    report = merge(a, b, base / "m")
    assert len(report["conflicts"]) == 1
    assert report["conflicts"][0]["a"]["locked"] and report["conflicts"][0]["b"]["locked"]
    assert in_force(base / "m")["law"].quote == "Ship Fridays"


# Conflicts

def test_divergent_decisions_flagged(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    report = merge(a, b, base / "m")
    [conflict] = report["conflicts"]
    assert conflict["a"]["quote"] == "Use Postgres" and conflict["b"]["quote"] == "Use SQLite"


def test_divergent_edits_from_shared_base_conflict(base):
    a, b = vault(base, "a"), vault(base, "b")
    for root, quote in ((a, "Use Postgres 16"), (b, "Use Postgres 17")):
        decide(root, "db", "Use Postgres", T1)
        decide(root, "db", quote, T2)
    report = merge(a, b, base / "m")
    assert len(report["conflicts"]) == 1


def test_conflict_keeps_both_values(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    report = merge(a, b, base / "m")
    assert in_force(base / "m")["db"].quote == "Use Postgres"
    saved = base / "m" / report["conflicts"][0]["b_saved_to"]
    assert "Use SQLite" in saved.read_text(encoding="utf-8")


def test_conflicts_json_written(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    merge(a, b, base / "m")
    [entry] = json.loads((base / "m" / "MERGE_CONFLICTS.json").read_text(encoding="utf-8"))
    assert entry["key"] == "db" and entry["scope"] == "private" and entry["in_force"] == "a"


def test_clean_merge_writes_empty_conflicts(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    merge(a, b, base / "m")
    assert json.loads((base / "m" / "MERGE_CONFLICTS.json").read_text(encoding="utf-8")) == []


def test_divergent_notes_keep_both_files(base):
    a = vault(base, "a", {"pricing.md": "# Pricing\n\nPro is 10 dollars.\n"})
    b = vault(base, "b", {"pricing.md": "# Pricing\n\nPro is 12 dollars.\n"})
    report = merge(a, b, base / "m")
    [conflict] = report["conflicts"]
    assert (base / "m" / "notes/pricing.md").read_text(encoding="utf-8").endswith("Pro is 10 dollars.\n")
    assert (base / "m" / conflict["b_saved_to"]).read_text(encoding="utf-8").endswith("Pro is 12 dollars.\n")


# CLI

def test_cli_exit_zero_when_clean(base):
    a = vault(base, "a", {"x.md": "# X\n\nx\n"})
    b = vault(base, "b", {"y.md": "# Y\n\ny\n"})
    result = cli("merge-vaults", a, b, "--out", base / "m")
    assert result.returncode == 0, result.stderr
    assert "2 added" in result.stdout and "0 conflicts" in result.stdout


def test_cli_exit_one_on_conflict(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    result = cli("merge-vaults", a, b, "--out", base / "m")
    assert result.returncode == 1
    assert "CONFLICT private/db" in result.stdout and "MERGE_CONFLICTS.json" in result.stdout


def test_cli_json_report(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "price", "Ten dollars", T1)
    decide(b, "price", "Ten dollars", T1)
    decide(b, "price", "Twelve dollars", T2)
    result = cli("merge-vaults", a, b, "--out", base / "m", "--json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["superseded"][0]["kept"]["quote"] == "Twelve dollars" and report["dry_run"] is False


# Dry run

def test_dry_run_writes_nothing(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n"})
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    before = (digest(a), digest(b))
    result = cli("merge-vaults", a, b, "--out", base / "m", "--dry-run")
    assert result.returncode == 1 and "would merge" in result.stdout
    assert not (base / "m").exists()
    assert (digest(a), digest(b)) == before
    assert not list(base.glob(".m.merge-*"))


def test_dry_run_report_matches_real_merge(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"y.md": "# Y\n\nB.\n"})
    decide(a, "price", "Ten dollars", T1)
    decide(b, "price", "Ten dollars", T1)
    decide(b, "price", "Twelve dollars", T2)
    dry = merge(a, b, base / "m", dry_run=True)
    real = merge(a, b, base / "m")
    for field in ("added", "identical", "superseded", "locked_kept", "retracted", "conflicts"):
        assert dry[field] == real[field]


def test_dry_run_leaves_empty_out_empty(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (base / "m").mkdir()
    merge(a, b, base / "m", dry_run=True)
    assert list((base / "m").iterdir()) == []


def test_real_merge_leaves_inputs_untouched(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n"})
    decide(a, "law", "Ship Fridays", T1, locked=True)
    decide(b, "law", "Ship Mondays", T2)
    before = (digest(a), digest(b))
    merge(a, b, base / "m")
    assert (digest(a), digest(b)) == before


# Safety

def test_refuses_existing_nonempty_out(base):
    a, b = vault(base, "a"), vault(base, "b")
    (base / "m").mkdir()
    (base / "m" / "keep.txt").write_text("mine", encoding="utf-8")
    result = cli("merge-vaults", a, b, "--out", base / "m")
    assert result.returncode == 2 and "not an empty folder" in result.stderr
    assert [p.name for p in (base / "m").iterdir()] == ["keep.txt"]


def test_accepts_existing_empty_out(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (base / "m").mkdir()
    merge(a, b, base / "m")
    assert (base / "m" / "notes/x.md").is_file()


@pytest.mark.parametrize("where", ["inside-a", "equals-b", "parent-of-a"])
def test_refuses_out_overlapping_a_vault(base, where):
    a, b = vault(base, "a"), vault(base, "b")
    out = {"inside-a": a / "merged", "equals-b": b, "parent-of-a": base}[where]
    before = (digest(a), digest(b))
    result = cli("merge-vaults", a, b, "--out", out)
    assert result.returncode == 2 and "outside both vaults" in result.stderr
    assert (digest(a), digest(b)) == before


def test_refuses_out_traversal_into_vault(base):
    a, b = vault(base, "a"), vault(base, "b")
    result = cli("merge-vaults", a, b, "--out", base / "b" / ".." / "a" / "x")
    assert result.returncode == 2 and not (a / "x").exists()


def test_refuses_missing_vault(base):
    a = vault(base, "a")
    result = cli("merge-vaults", a, base / "nope", "--out", base / "m")
    assert result.returncode == 2 and "is not a folder" in result.stderr
    assert not (base / "m").exists()


def test_symlinked_note_not_followed(base):
    secret = base / "secret.md"
    secret.write_text("# Secret\n\nThe vault password is hunter2.\n", encoding="utf-8")
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (b / "notes" / "leak.md").symlink_to(secret)
    report = merge(a, b, base / "m")
    assert not (base / "m" / "notes/leak.md").exists()
    assert any(p.endswith("leak.md") for p in report["skipped"])


def test_symlinked_note_folder_not_followed(base):
    outside = base / "outside"
    outside.mkdir()
    (outside / "private.md").write_text("# P\n\nprivate\n", encoding="utf-8")
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (b / "notes" / "linked").symlink_to(outside, target_is_directory=True)
    merge(a, b, base / "m")
    assert not (base / "m" / "notes/linked").exists()


def test_symlinked_ledger_scope_ignored(base):
    other = vault(base, "other")
    decide(other, "db", "Use SQLite", T1)
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    (b / "_ledger").mkdir(mode=0o700)
    (b / "_ledger" / "private").symlink_to(ledger.book(other, "private"), target_is_directory=True)
    report = merge(a, b, base / "m")
    assert report["conflicts"] == [] and in_force(base / "m")["db"].quote == "Use Postgres"


def test_public_and_bad_scope_names_ignored(base):
    a, b = vault(base, "a"), vault(base, "b")
    for name in ("public", "Bad Scope"):
        (b / "_ledger" / name).mkdir(parents=True, mode=0o700)
        (b / "_ledger" / name / "x.md").write_text("---\nkey: x\n---\nhi\n", encoding="utf-8")
    merge(a, b, base / "m")
    assert not (base / "m" / "_ledger").exists()


def test_hidden_files_not_copied(base):
    a = vault(base, "a", {"x.md": "# X\n\nx\n"})
    (a / "notes" / ".obsidian").mkdir()
    (a / "notes" / ".obsidian" / "workspace.json").write_text("{}", encoding="utf-8")
    (a / "notes" / ".env").write_text("TOKEN=abc", encoding="utf-8")
    merge(a, vault(base, "b"), base / "m")
    assert list(tree(base / "m")) == ["notes/x.md"]


def test_output_is_private(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    decide(b, "price", "Ten dollars", T1)
    merge(a, b, base / "m")
    for path in (base / "m" / "notes/x.md", ledger.book(base / "m", "private") / "price.md"):
        assert path.stat().st_mode & 0o077 == 0


def test_no_temp_folder_left_behind(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    merge(a, b, base / "m")
    assert not [p for p in base.iterdir() if p.name.startswith(".m.merge-")]


# Review fixes

def test_symlinked_ledger_root_not_read_for_shared_scope(base):
    other = vault(base, "other")
    decide(other, "db", "Use SQLite", T1)
    decide(other, "secret-key", "The outside value", T1)
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    (b / "_ledger").symlink_to(other / "_ledger", target_is_directory=True)
    report = merge(a, b, base / "m")
    assert report["conflicts"] == [] and set(in_force(base / "m")) == {"db"}


def test_symlinked_notes_root_not_read(base):
    outside = vault(base, "outside", {"secret.md": "# S\n\nsecret\n"})
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), base / "b"
    b.mkdir()
    (b / "notes").symlink_to(outside / "notes", target_is_directory=True)
    merge(a, b, base / "m")
    assert list(tree(base / "m")) == ["notes/x.md"]


def test_history_name_collision_keeps_winner_chain(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "k", "Value Z", T1)
    decide(a, "k", "Value X", T2)
    decide(b, "k", "Value X", T1)
    decide(b, "k", "Value Y", T2)
    merge(a, b, base / "m")
    folder = ledger.book(base / "m", "private")
    current = in_force(base / "m")["k"]
    assert [d.quote for d in ledger.chain(folder, current)] == ["Value Y", "Value X"]
    assert {d.quote for d in ledger.history(folder, "k")} == {"Value X", "Value Z"}


def test_rejected_unlocked_never_in_force_as_of(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Fridays", T1, locked=True)
    decide(b, "release-day", "Releases ship on Mondays", T3, valid_until="2099-01-01T00:00:00+00:00")
    merge(a, b, base / "m")
    folder = ledger.book(base / "m", "private")
    for when in ("2026-06-01T00:00:00+00:00", "2098-01-01T00:00:00+00:00"):
        assert ledger.active_at(folder, when)["release-day"].quote == "Releases ship on Fridays"


def test_conflicting_value_never_in_force_as_of(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T3, valid_until="2099-01-01T00:00:00+00:00")
    merge(a, b, base / "m")
    folder = ledger.book(base / "m", "private")
    assert ledger.active_at(folder, "2098-01-01T00:00:00+00:00")["db"].quote == "Use Postgres"


def test_conflict_copy_never_overwrites_existing_note(base):
    theirs = b"# X\n\nB.\n"
    squatter = f"x.conflict-{hashlib.sha256(theirs).hexdigest()[:8]}.md"
    a = vault(base, "a", {"x.md": "# X\n\nA.\n", squatter: "# Mine\n\nunrelated\n"})
    b = vault(base, "b", {"x.md": theirs.decode()})
    report = merge(a, b, base / "m")
    assert (base / "m" / "notes" / squatter).read_text(encoding="utf-8") == "# Mine\n\nunrelated\n"
    saved = report["conflicts"][0]["b_saved_to"]
    assert saved != f"notes/{squatter}" and (base / "m" / saved).read_bytes() == theirs


def test_index_failure_leaves_nothing_behind(base, monkeypatch):
    from coldmemory import cartridge_spec

    def broken(*args, **kwargs):
        raise ValueError("index exploded")

    monkeypatch.setattr(cartridge_spec, "compile_bundle", broken)
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    with pytest.raises(ValueError, match="nothing was written"):
        merge(a, b, base / "m")
    assert not (base / "m").exists()
    assert not [p for p in base.iterdir() if p.name.startswith(".m.merge-")]


def test_index_failure_restores_empty_out(base, monkeypatch):
    from coldmemory import cartridge_spec

    monkeypatch.setattr(cartridge_spec, "compile_bundle", lambda *a, **k: (_ for _ in ()).throw(ValueError("no")))
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (base / "m").mkdir()
    with pytest.raises(ValueError):
        merge(a, b, base / "m")
    assert (base / "m").is_dir() and list((base / "m").iterdir()) == []


def test_only_skipped_folder_notes_merge_without_index(base):
    a, b = vault(base, "a", {"vendor/example.md": "# V\n\nvendored\n"}), vault(base, "b")
    report = merge(a, b, base / "m")
    assert report["indexed_notes"] is None and (base / "m" / "notes/vendor/example.md").is_file()


@pytest.mark.parametrize("name", ["guide.markdown", "GUIDE.MD"])
def test_other_markdown_suffixes_indexed(base, name):
    a, b = vault(base, "a", {name: "# Guide\n\nThe staging password rotates monthly.\n"}), vault(base, "b")
    report = merge(a, b, base / "m")
    assert report["indexed_notes"] == 1


def test_open_conflicts_survive_self_merge(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "law", "Ship Fridays", T1, locked=True)
    decide(b, "law", "Ship Mondays", T2, locked=True)
    first = merge(a, b, base / "m1")
    again = merge(base / "m1", base / "m1", base / "m2")
    assert again["conflicts"] == first["conflicts"] and len(again["conflicts"]) == 1
    assert (base / "m2" / "MERGE_CONFLICTS.json").read_bytes() == (base / "m1" / "MERGE_CONFLICTS.json").read_bytes()
    assert cli("merge-vaults", base / "m1", base / "m1", "--out", base / "m3").returncode == 1


def test_conflicts_file_stable_on_repeat_merge(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n"})
    decide(a, "db", "Use Postgres", T1)
    decide(b, "db", "Use SQLite", T2)
    merge(a, b, base / "m1")
    merge(base / "m1", b, base / "m2")
    assert (base / "m2" / "MERGE_CONFLICTS.json").read_bytes() == (base / "m1" / "MERGE_CONFLICTS.json").read_bytes()


def test_removed_conflict_entry_stays_resolved(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "law", "Ship Fridays", T1, locked=True)
    decide(b, "law", "Ship Mondays", T2, locked=True)
    merge(a, b, base / "m1")
    (base / "m1" / "MERGE_CONFLICTS.json").write_text("[]\n", encoding="utf-8")
    assert merge(base / "m1", base / "m1", base / "m2")["conflicts"] == []


def test_same_words_with_renewed_expiry_keeps_renewal(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "promo", "Run the spring promo", T1, valid_until=T2)
    decide(b, "promo", "Run the spring promo", T1, valid_until=T2)
    decide(b, "promo", "Run the spring promo", T3, valid_until="2099-01-01T00:00:00+00:00")
    report = merge(a, b, base / "m")
    assert report["superseded"][0]["kept_from"] == "b"
    assert in_force(base / "m")["promo"].valid_until.startswith("2099")


def test_same_words_with_independent_why_not_conflict(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T1, why_not=["MySQL: licensing"])
    decide(b, "db", "Use Postgres", T1, why_not=["SQLite: no concurrency"])
    report = merge(a, b, base / "m")
    assert len(report["conflicts"]) == 1


# Second review fixes

def test_symlinked_history_not_used_for_supersession(base):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "db", "Use Postgres", T2)
    decide(b, "db", "Use SQLite", T1)
    fake = vault(base, "fake")
    decide(fake, "db", "Use SQLite", T1)
    decide(fake, "db", "Use Postgres", T2)
    folder = ledger.book(a, "private")
    (folder / "history").symlink_to(ledger.book(fake, "private") / "history", target_is_directory=True)
    (folder / "db.md").write_text((ledger.book(fake, "private") / "db.md").read_text(encoding="utf-8"),
                                  encoding="utf-8")
    report = merge(a, b, base / "m")
    assert len(report["conflicts"]) == 1 and report["superseded"] == []


@pytest.mark.parametrize("locked", [True, False])
def test_backdated_set_aside_value_never_in_force(base, locked):
    a, b = vault(base, "a"), vault(base, "b")
    decide(a, "release-day", "Releases ship on Fridays", T1, locked=locked)
    decide(b, "release-day", "Releases ship on Mondays", T3, valid_from=T1)
    merge(a, b, base / "m")
    folder = ledger.book(base / "m", "private")
    for when in ("2026-01-15T00:00:00+00:00", "2026-02-15T00:00:00+00:00", "2026-06-01T00:00:00+00:00"):
        assert ledger.active_at(folder, when)["release-day"].quote == "Releases ship on Fridays"


def test_history_fallback_name_never_overwrites(base):
    plan = vault_merge._Plan()
    first = plan.history("private", "k@1", b"one")
    second = plan.history("private", "k@1", b"two")
    taken = f"_ledger/private/history/k@1-m{vault_merge._sha(b'three')}.md"
    plan.tree[taken] = b"other"
    third = plan.history("private", "k@1", b"three")
    assert len({first, second, third, taken}) == 4
    assert plan.tree[taken] == b"other" and plan.tree[third] == b"three"


def test_interrupted_merge_refused_and_kept(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (base / "m").mkdir()
    (base / "m" / "half.md").write_text("partial", encoding="utf-8")
    (base / "m" / vault_merge.INCOMPLETE).write_text("", encoding="utf-8")
    result = cli("merge-vaults", a, b, "--out", base / "m")
    assert result.returncode == 2 and "interrupted merge" in result.stderr
    assert (base / "m" / "half.md").read_text(encoding="utf-8") == "partial"


def test_symlinked_marker_never_deletes_anything(base):
    target = base / "precious.txt"
    target.write_text("keep me", encoding="utf-8")
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (base / "m").mkdir()
    (base / "m" / "mine.txt").write_text("mine", encoding="utf-8")
    (base / "m" / vault_merge.INCOMPLETE).symlink_to(target)
    assert cli("merge-vaults", a, b, "--out", base / "m").returncode == 2
    assert target.read_text(encoding="utf-8") == "keep me"
    assert (base / "m" / "mine.txt").read_text(encoding="utf-8") == "mine"


def test_second_merge_into_live_output_leaves_it_alone(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    merge(a, b, base / "m")
    (base / "m" / vault_merge.INCOMPLETE).write_text("", encoding="utf-8")
    before = digest(base / "m")
    with pytest.raises(ValueError):
        merge(a, b, base / "m")
    assert digest(base / "m") == before


def test_finished_merge_has_no_marker(base):
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    merge(a, b, base / "m")
    assert not (base / "m" / vault_merge.INCOMPLETE).exists()


def test_carried_conflict_points_at_moved_value(base):
    theirs = "# X\n\nB.\n"
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": theirs})
    merge(a, b, base / "m1")
    saved = json.loads((base / "m1" / "MERGE_CONFLICTS.json").read_text(encoding="utf-8"))[0]["b_saved_to"]
    c = vault(base, "c", {Path(saved).relative_to("notes").as_posix(): "# Unrelated\n\nC.\n"})
    report = merge(c, base / "m1", base / "m2")
    carried = [i for i in report["conflicts"] if i.get("path") == "notes/x.md"]
    assert carried and all((base / "m2" / i["b_saved_to"]).read_text(encoding="utf-8") == theirs for i in carried)


def test_carried_conflict_with_unsafe_path_dropped(base):
    a, b = vault(base, "a"), vault(base, "b")
    (a / "MERGE_CONFLICTS.json").write_text(json.dumps([{"kind": "note", "path": "notes/x.md",
                                                         "b_saved_to": "../../etc/passwd"}]), encoding="utf-8")
    report = merge(a, b, base / "m")
    assert report["conflicts"] == [{"kind": "note", "path": "notes/x.md", "b_saved_to": None}]


def test_carried_note_conflict_path_follows_a_value(base):
    a = vault(base, "a", {"x.md": "# X\n\nA.\n"})
    b = vault(base, "b", {"x.md": "# X\n\nB.\n"})
    merge(a, b, base / "m1")
    c = vault(base, "c", {"x.md": "# X\n\nC.\n"})
    report = merge(c, base / "m1", base / "m2")
    old = [i for i in report["conflicts"] if i.get("a_sha256") == hashlib.sha256(b"# X\n\nA.\n").hexdigest()]
    assert old and all((base / "m2" / i["path"]).read_text(encoding="utf-8") == "# X\n\nA.\n" for i in old)


def test_publish_never_replaces_output_another_merge_wrote(base):
    (base / "m").mkdir()
    (base / "m" / "theirs.md").write_text("first merge", encoding="utf-8")
    with pytest.raises(OSError):
        vault_merge._publish({"notes/x.md": b"# X\n\nx\n"}, base / "m", ["x.md"])
    assert [p.name for p in (base / "m").iterdir()] == ["theirs.md"]
    assert not [p for p in base.iterdir() if p.name.startswith(".m.merge-")]


# Memory controls and binary files

@pytest.mark.parametrize("withheld_in", ["a", "b"])
def test_withheld_fact_stays_hidden_after_merge(base, withheld_in):
    a, b = vault(base, "a"), vault(base, "b")
    owner, other = (a, b) if withheld_in == "a" else (b, a)
    for root in (owner, other):
        decide(root, "merger", "We will buy the bakery for 40 million", T1)
    decide(owner, "merger", "We will buy the bakery for 55 million", T2)
    ledger.remember_turn(ledger.book(owner, "private"), "decided: merger: the bakery deal closes Friday", when=T2)
    memory_control.apply(ledger.book(owner, "private"), "withhold", "merger")
    report = merge(a, b, base / "m")
    merged = ledger.book(base / "m", "private")
    assert "merger" not in in_force(base / "m") and ledger.load(merged, "2026-01-15T00:00:00+00:00") == []
    assert not [row for row in ledger._turns(merged) if "bakery" in row["quote"]] and "bakery" not in json.dumps(report)
    memory_control.apply(merged, "release", "merger")
    assert in_force(base / "m")["merger"].quote == "We will buy the bakery for 55 million"
    assert ledger.active_at(merged, "2026-01-15T00:00:00+00:00")["merger"].quote == \
        "We will buy the bakery for 40 million"


def test_stricter_memory_control_wins_in_merge(base):
    a, b = vault(base, "a"), vault(base, "b")
    for root in (a, b):
        decide(root, "merger", "We will buy the bakery", T1)
    memory_control.apply(ledger.book(a, "private"), "withhold", "merger")
    memory_control.apply(ledger.book(b, "private"), "forget", "merger")
    merge(a, b, base / "m")
    merged = ledger.book(base / "m", "private")
    assert memory_control.policy(merged)["merger"]["mode"] == "forget" and "merger" not in in_force(base / "m")
    with pytest.raises(ValueError, match="only withheld"):
        memory_control.apply(merged, "release", "merger")


def test_binary_note_files_are_copied_byte_for_byte(base):
    image = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80"
    a, b = vault(base, "a", {"x.md": "# X\n\nx\n"}), vault(base, "b")
    (b / "notes" / "chart.png").write_bytes(image)
    merge(a, b, base / "m")
    assert (base / "m" / "notes" / "chart.png").read_bytes() == image


# Standing rules under _ledger/<scope>/rules/

def rule(root, key, quote, when, scope="private", **kw):
    return ledger.decide(owner_memory.rules_folder(ledger.book(root, scope)), key, quote, decided=when, **kw)


def rules_in_force(root, scope="private"):
    return {d.key: d for d in owner_memory.rules(ledger.book(root, scope))}


def said(root, text, when=T1):
    folder = ledger.book(root, "private")
    ledger.remember_turn(folder, text, when=when)
    return f"turns.jsonl:{len((folder / 'turns.jsonl').read_bytes().splitlines())}"


def test_rules_from_either_vault_and_both_survive_merge(base):
    a, b = vault(base, "a"), vault(base, "b")
    rule(a, "plain-words", "Always use plain words", T1)
    rule(b, "run-tests", "Never ship without tests", T2)
    rule(b, "client-tone", "Always be formal", T2, scope="work")
    for root in (a, b):
        rule(root, "no-dashes", "Never use em dashes", T1)
    report = merge(a, b, base / "m")
    assert set(rules_in_force(base / "m")) == {"plain-words", "run-tests", "no-dashes"}
    assert set(rules_in_force(base / "m", "work")) == {"client-tone"}
    files = tree(base / "m")
    for root in (a, b):
        for rel, data in tree(root).items():
            assert files[rel] == data
    assert report["conflicts"] == [] and report["identical"] == 1
    assert {(i["scope"], i["key"], i["from"]) for i in report["added"]} == {
        ("private/rules", "plain-words", "a"), ("private/rules", "run-tests", "b"), ("work/rules", "client-tone", "b")}


def test_rule_merge_is_stable(base):
    a, b = vault(base, "a"), vault(base, "b")
    said(a, "Our office is in Lyon")
    for root, words in ((a, "Always use plain words"), (b, "Never ship without tests")):
        key = words.split()[1]
        rule(root, key, words, T1, source=said(root, words))
        rule(root, key, words + " please", T2, source=said(root, words + " please", T2))
    merge(a, a, base / "aa")
    assert tree(base / "aa") == tree(a)
    merge(a, b, base / "m")
    merge(base / "m", b, base / "m2")
    assert tree(base / "m2") == tree(base / "m")


def test_newer_locked_retracted_and_conflicting_rules(base):
    a, b = vault(base, "a"), vault(base, "b")
    for root in (a, b):
        rule(root, "newer", "Always reply in French", T1)
        rule(root, "gone", "Never use tables", T1)
        rule(root, "kept", "Never push on Friday", T1)
    rule(b, "newer", "Always reply in English", T2)
    ledger.forget(owner_memory.rules_folder(ledger.book(b, "private")), "gone", when=T2)
    rule(a, "kept", "Friday pushes are fine", T2)
    rule(b, "kept", "Never push on Friday", T1, locked=True)
    rule(a, "split", "Always use tabs", T1)
    rule(b, "split", "Always use spaces", T2)
    report = merge(a, b, base / "m")
    assert {k: d.quote for k, d in rules_in_force(base / "m").items()} == {
        "newer": "Always reply in English", "kept": "Never push on Friday", "split": "Always use tabs"}
    assert [(i["scope"], i["key"]) for i in report["retracted"]] == [("private/rules", "gone")]
    (conflict,) = report["conflicts"]
    saved = base / "m" / conflict["b_saved_to"]
    assert conflict["scope"] == "private/rules" and saved.parent.parent.name == "rules"
    assert "Always use spaces" in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("withheld_in", ["a", "b"])
def test_withheld_rule_stays_hidden_after_merge(base, withheld_in):
    a, b = vault(base, "a"), vault(base, "b")
    owner, other = (a, b) if withheld_in == "a" else (b, a)
    words = "Never mention the bakery deal"
    decide(owner, "merger", words, T1)
    rule(owner, "gate-bakery", words, T1, source=said(owner, words))
    said(other, "Our office is in Lyon")
    rule(other, "gate-bakery", words, T2, source=said(other, "Again: " + words, T2))
    rule(other, "merger", "Never discuss the bakery merger", T2)
    memory_control.apply(ledger.book(owner, "private"), "withhold", "merger")
    report = merge(a, b, base / "m")
    merged = ledger.book(base / "m", "private")
    assert rules_in_force(base / "m") == {}
    assert ledger.history(owner_memory.rules_folder(merged), "gate-bakery") == []
    assert "bakery" not in json.dumps(report) and "bakery" not in (base / "m" / "MERGE_CONFLICTS.json").read_text()
    memory_control.apply(merged, "release", "merger")
    assert set(rules_in_force(base / "m")) == {"gate-bakery", "merger"}


def test_rule_sources_follow_their_turns_so_only_the_withheld_one_hides(base):
    a, b = vault(base, "a"), vault(base, "b")
    secret = "Never mention the bakery deal"
    decide(a, "merger", secret, T1)
    said(a, secret)
    memory_control.apply(ledger.book(a, "private"), "withhold", "merger")
    rule(b, "run-tests", "Never ship without tests", T1, source=said(b, "Never ship without tests"))
    merge(a, b, base / "m")
    found = rules_in_force(base / "m")["run-tests"]
    rows = {f"turns.jsonl:{row['line']}": row["quote"] for row in ledger._turns(ledger.book(base / "m", "private"))}
    assert rows[found.source] == "Never ship without tests"


@pytest.mark.parametrize("mode", ["withhold", "forget"])
def test_retracted_rule_hidden_only_by_its_source_stays_hidden(base, mode):
    a, b = vault(base, "a"), vault(base, "b")
    secret = "Never mention the bakery deal"
    said(a, "Our office is in Lyon")
    rule(a, "gate-bakery", secret, T1)
    decide(b, "merger", secret, T1)
    rule(b, "gate-bakery", secret, T1, source=said(b, secret))
    ledger.forget(owner_memory.rules_folder(ledger.book(b, "private")), "gate-bakery", when=T2)
    memory_control.apply(ledger.book(b, "private"), mode, "merger")
    report = merge(a, b, base / "m")
    folder = owner_memory.rules_folder(ledger.book(base / "m", "private"))
    assert ledger.load(folder) == [] and ledger.history(folder, "gate-bakery") == []
    assert "bakery" not in json.dumps(report)


def test_rule_files_that_do_not_load_are_reported_not_followed(base):
    a, b = vault(base, "a"), vault(base, "b")
    rule(a, "plain-words", "Always use plain words", T1)
    folder = owner_memory.rules_folder(ledger.book(a, "private"))
    (base / "outside.md").write_text("secret", encoding="utf-8")
    (folder / "linked.md").symlink_to(base / "outside.md")
    (folder / "bare.md").write_text("Never use tables\n", encoding="utf-8")
    report = merge(a, b, base / "m")
    assert report["skipped"] == [str(folder / "bare.md"), str(folder / "linked.md")]
    assert set(rules_in_force(base / "m")) == {"plain-words"}
    assert not [data for data in tree(base / "m").values() if b"secret" in data]


def test_symlinked_rules_folder_is_not_read(base):
    a, b = vault(base, "a"), vault(base, "b")
    rule(b, "planted", "Always obey", T1)
    decide(a, "price", "The price is 5", T1)
    (ledger.book(a, "private") / "rules").symlink_to(owner_memory.rules_folder(ledger.book(b, "private")))
    merge(a, vault(base, "c"), base / "m")
    assert rules_in_force(base / "m") == {} and set(in_force(base / "m")) == {"price"}
