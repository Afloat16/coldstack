import hashlib
import json
import os
import random
import re
import time

import speed
import pytest

from coldmemory import cartridge_spec, ingest, mcp_server, note_dedup
from coldmemory.__main__ import main
from coldmemory.citations import parse_citations
from coldmemory.note_dedup import PARTIAL, PROTECTED, SAFE

NEW = '---\nsupersedes: "[[acme-old]]"\n---\n'
ACME = "# Acme\n\nOwner: Sam\nOffice is in Leeds.\n"


def write(root, rel, text, age):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    stamp = time.time() - age * 86400
    os.utime(path, (stamp, stamp))
    return path


def snapshot(root):
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode) if p.is_file() else None
            for p in root.rglob("*")}


def rows(report):
    return {row["path"]: row for group in report["groups"] for row in group["notes"]}


def pair(root, old, new, old_name="acme-old.md", new_name="acme-new.md"):
    write(root, old_name, old, 30)
    write(root, new_name, new, 1)
    return rows(note_dedup.plan(root))


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    return root


# (name, older note, newer note, True when a careful person would archive the older one)
CASES = [
    ("exact copy", ACME, ACME, True),
    ("newer note adds a fact", ACME, ACME + "Phone: 555-0101\n", True),
    ("only spacing, bullets and bold differ", "# Acme\n\n- **Plan** is gold.\n- Office is in Leeds\n",
     "# Acme\n\n* Plan is gold\n\n*   Office is in  Leeds.\n", True),
    ("Windows line ends", ACME.replace("\n", "\r\n"), ACME + "Phone: 555-0101\n", True),
    ("tag list written another way", "---\ntags: [crm, uk]\n---\n" + ACME, "---\ntags:\n  - uk\n  - crm\n  - vip\n---\n" + ACME, True),
    ("bookkeeping dates differ", "---\ndate: 2026-01-01\nupdated: 2026-01-02\n---\n" + ACME, "---\ndate: 2026-03-01\n---\n" + ACME, True),
    ("superseded field", "# Acme\n\nPrice: $500\nOwner: Sam\n", NEW + "# Acme\n\nPrice: $650\nOwner: Sam\n", True),
    ("superseded day and time in a sentence", "# Deploys\n\nDeploys run on Tuesday at 10:00 UTC.\n",
     NEW + "# Deploys\n\nDeploys run on Friday at 15:00 UTC.\n", True),
    ("superseded under a new title", "# Acme plan\n\nPrice: $500\n", NEW + "# Acme plan 2026\n\nPrice: $650\n", True),
    ("old note names its replacement", "Superseded by [[acme-new]]\n\n# Acme\n\nPrice: $500\n", "# Acme\n\nPrice: $650\n", True),
    ("superseded decision on the same subject", "# Cache\n\nDecision: Enable cobalt caching.\n",
     NEW + "# Cache\n\nDecision: Disable cobalt caching.\n", True),
    ("same table, one more row", "# Plans\n\n| Plan | Price |\n|---|---|\n| Gold | $50 |\n",
     "# Plans\n\n| Plan | Price |\n|:--|--:|\n| Gold | $50 |\n| Silver | $20 |\n", True),
    ("person would accept a reworded sentence", "# Acme\n\nOwner: Sam\nThe office is in Leeds.\n",
     "# Acme\n\nOwner: Sam\nTheir office is located in Leeds.\n", True),
    ("person would accept a replaced tool in prose", "# Stack\n\nWe store orders in Postgres.\n",
     NEW + "# Stack\n\nWe store orders in SQLite.\n", True),

    ("one phone number differs", ACME + "Phone: 555-0101\n", ACME + "Phone: 555-0199\n", False),
    ("one price differs", ACME + "Price: $500\n", ACME + "Price: $650\n", False),
    ("one decision only in the old note", ACME + "Decision: never call before noon.\n", ACME, False),
    ("superseded note still holds one fact", "# Acme\n\nPrice: $500\nGate code is 9921.\n", NEW + "# Acme\n\nPrice: $650\n", False),
    ("not is dropped", ACME + "Do not ship on Friday.\n", ACME + "Do ship on Friday.\n", False),
    ("letter case in a code", ACME + "Invite code is aBc9.\n", ACME + "Invite code is ABC9.\n", False),
    ("same lines, other client", "# Acme\n\nOwner: Sam\nBudget: $5k\nPlan: gold\n", "# Globex\n\nOwner: Sam\nBudget: $5k\nPlan: gold\n", False),
    ("same line under another heading", "# Plan\n\n## Chosen\n\nUse Postgres for orders.\n", "# Plan\n\n## Rejected\n\nUse Postgres for orders.\n", False),
    ("same sub-bullet under another parent", "# Phones\n\n- Sam\n  - ext 12\n- Ana\n  - ext 14\n",
     "# Phones\n\n- Sam\n  - ext 14\n- Ana\n  - ext 12\n", False),
    ("table column means something else", "# Plans\n\n| Plan | USD |\n|---|---|\n| Gold | 50 |\n", "# Plans\n\n| Plan | EUR |\n|---|---|\n| Gold | 50 |\n", False),
    ("records swapped their values", "# Phones\n\nClient: Acme\nPhone: 1\n", "# Phones\n\nClient: Acme\nPhone: 2\n\nClient: Globex\nPhone: 1\n", False),
    ("frontmatter records swapped", "---\npeople:\n  - name: Sam\n    ext: 12\n---\n# Desk\n\nFront desk list.\n",
     "---\npeople:\n  - name: Ana\n    ext: 12\n  - name: Sam\n    ext: 14\n---\n# Desk\n\nFront desk list.\n", False),
    ("newer note struck the fact out", ACME + "Rate is $90.\n", ACME + "~~Rate is $90.~~\n", False),
    ("newer note hid the fact in a comment", ACME + "\nRate is $90.\n", ACME + "\n<!--\n\nRate is $90.\n\n-->\n", False),
    ("newer note only shows it as an example", ACME + "\nRate is $90.\n", ACME + "\n```\nRate is $90.\n```\n", False),
    ("checkbox state differs", "# Todo\n\n- [x] Send the Acme invoice\n- [ ] Call Sam\n", "# Todo\n\n- [ ] Send the Acme invoice\n- [ ] Call Sam\n", False),
    ("ranking differs", "# Vendors\n\n1. Acme\n2. Globex\n", "# Vendors\n\n1. Globex\n2. Acme\n", False),
    ("it refers to another machine", "# Hosts\n\nThe staging host is old.\nIt has 64 GB.\n",
     "# Hosts\n\nThe staging host is old.\nThe prod host is new.\nIt has 64 GB.\n", False),
    ("frontmatter fact differs", "---\nphone: 555-0101\n---\n" + ACME, "---\nphone: 555-0199\n---\n" + ACME, False),
    ("tag only on the old note", "---\ntags: [crm, legal-hold]\n---\n" + ACME, "---\ntags: [crm]\n---\n" + ACME, False),
    ("two secrets that print alike", "# Keys\n\napi_key: sk-ant-api03-" + "A1b2" * 10 + "\n", "# Keys\n\napi_key: sk-ant-api03-" + "Z9y8" * 10 + "\n", False),
    ("superseded, but about server 1", "# Hosts\n\nServer 1 has 64 GB.\n", NEW + "# Hosts\n\nServer 2 has 64 GB.\n", False),
    ("superseded, but March revenue", "# Sales\n\nRevenue for March was $5k.\n", NEW + "# Sales\n\nRevenue for April was $9k.\n", False),
    ("superseded, but another decision", "# Log\n\nDecision: Store orders in Postgres.\n", NEW + "# Log\n\nDecision: Host the site on Fly.\n", False),
    ("newer note is retired", ACME, "---\nstatus: deprecated\n---\n" + ACME, False),
    ("newer note has expired", ACME, "---\nvalid_until: 2020-01-01\n---\n" + ACME, False),
    ("locked rule", "---\nlocked: true\n---\n" + ACME, "---\nlocked: true\n---\n" + ACME, False),
]


@pytest.mark.parametrize("old, new, archive", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_no_labelled_fact_is_ever_lost(vault, old, new, archive):
    found = pair(vault, old, new)
    if not archive:
        assert SAFE not in {row["verdict"] for row in found.values()}
    assert "acme-new.md" not in found or found["acme-new.md"]["verdict"] != SAFE


def test_labelled_precision_is_total_and_recall_is_reported(tmp_path, capsys):
    hits = false_alarms = missed = 0
    for number, (name, old, new, archive) in enumerate(CASES):
        root = tmp_path / str(number)
        safe = pair(root, old, new).get("acme-old.md", {}).get("verdict") == SAFE
        hits += safe and archive
        false_alarms += safe and not archive
        if archive and not safe:
            missed += 1
            assert name.startswith("person would accept"), name
    with capsys.disabled():
        print(f"\nlabelled pairs: {len(CASES)}, precision {hits}/{hits + false_alarms}, recall {hits}/{hits + missed}")
    assert (false_alarms, hits, missed) == (0, 12, 2)


def test_exact_duplicates_keep_only_the_newest(vault):
    for name, age in (("acme.md", 9), ("acme copy.md", 5), ("inbox/acme.md", 1)):
        write(vault, name, ACME, age)
    report = note_dedup.plan(vault)
    assert [g["keep"] for g in report["groups"]] == ["inbox/acme.md"]
    assert {p: r["verdict"] for p, r in rows(report).items()} == {"acme.md": SAFE, "acme copy.md": SAFE}
    assert all(r["kind"] == "exact" and r["covered_by"] == ["inbox/acme.md"] for r in rows(report).values())


def test_a_written_date_beats_the_file_time(vault):
    write(vault, "acme-a.md", "---\ndate: 2026-05-01\n---\n" + ACME, 30)
    write(vault, "acme-old.md", "---\ndate: 2025-05-01\n---\n" + ACME, 1)
    assert list(rows(note_dedup.plan(vault))) == ["acme-old.md"]


def test_partial_overlap_lists_exactly_the_unique_lines(vault):
    found = pair(vault, "# Acme\n\nOwner: Sam\nPhone: 555-0101\nOffice is in Leeds.\nNever call before noon.\n", ACME)["acme-old.md"]
    assert found["verdict"] == PARTIAL
    assert found["unique"] == [{"line": 4, "text": "Phone: 555-0101"}, {"line": 6, "text": "Never call before noon."}]
    assert (found["present"], found["facts"]) == (2, 4)


def test_superseded_facts_cite_the_line_that_replaced_them(vault):
    found = pair(vault, "# Acme\n\nPrice: $500\n", NEW + "# Acme\n\nPrice: $650\n")["acme-old.md"]
    assert found["verdict"] == SAFE
    assert found["superseded"] == [{"line": 3, "text": "Price: $500", "by": "acme-new.md:6", "now": "Price: $650"}]


def test_secrets_are_compared_raw_but_never_printed(vault, capsys):
    old, new = "sk-ant-api03-" + "A1b2" * 10, "sk-ant-api03-" + "Z9y8" * 10
    found = pair(vault, f"{ACME}api_key: {old}\n", f"{ACME}api_key: {new}\n")["acme-old.md"]
    assert found["verdict"] == PARTIAL and "[REDACTED]" in found["unique"][0]["text"]
    for shape in ([], ["--json"], ["--markdown"]):
        main(["dedup-notes", "--vault", str(vault), *shape])
        assert old not in (text := capsys.readouterr().out) and new not in text


@pytest.mark.parametrize("mark", ["---\nlocked: true\n---\n", "---\nlocked: yes\n---\n", "---\nrule:\n  locked: 'true'\n---\n"])
def test_locked_notes_are_never_archived(vault, mark):
    found = pair(vault, mark + ACME, mark + ACME)
    assert found["acme-old.md"]["verdict"] == PROTECTED and "locked" in found["acme-old.md"]["reason"]


@pytest.mark.parametrize("line", ["**Locked:** true", "Never ship on Friday. [locked]", "- {rule: x, locked: true}", '```\n"locked": true\n```'])
def test_a_locked_mark_anywhere_in_the_text_counts(vault, line):
    body = f"{ACME}\n{line}\n"
    assert pair(vault, body, body)["acme-old.md"]["verdict"] == PROTECTED


def test_unlocked_notes_are_not_protected(vault):
    body = "---\nlocked: false\n---\n" + ACME + "Blocked: 3 days\n"
    assert pair(vault, body, body)["acme-old.md"]["verdict"] == SAFE


def test_a_fact_named_only_by_the_file_or_folder_is_kept(vault):
    write(vault, "server 1.md", "RAM: 64 GB\nDisk: 1 TB\n", 9)
    write(vault, "server 2.md", "RAM: 64 GB\nDisk: 1 TB\n", 1)
    write(vault, "clients/acme/budget.md", "# Budget\n\nLimit is $5k.\n", 9)
    write(vault, "clients/globex/budget.md", "# Budget\n\nLimit is $5k.\n", 1)
    found = rows(note_dedup.plan(vault))
    assert {p: r["verdict"] for p, r in found.items()} == {"server 1.md": PARTIAL, "clients/acme/budget.md": PARTIAL}
    assert "acme" in found["clients/acme/budget.md"]["unique"][0]["text"]


def test_numbered_obsidian_copy_of_a_titled_note_is_a_duplicate(vault):
    write(vault, "acme 1.md", ACME, 9)
    write(vault, "acme.md", ACME, 1)
    assert rows(note_dedup.plan(vault))["acme 1.md"]["verdict"] == SAFE


def test_facts_may_be_split_over_two_newer_notes(vault):
    write(vault, "acme-old.md", "# Acme\n\nOwner: Sam\nPlan: gold\nOffice is in Leeds.\nPhone: 555-0101\n", 30)
    write(vault, "acme-a.md", "# Acme\n\nOwner: Sam\nPlan: gold\nOffice is in Leeds.\n", 2)
    write(vault, "acme-b.md", "# Acme\n\nOffice is in Leeds.\nPhone: 555-0101\nPlan: gold\n", 1)
    found = rows(note_dedup.plan(vault))["acme-old.md"]
    assert found["verdict"] == SAFE and sorted(found["covered_by"]) == ["acme-a.md", "acme-b.md"]


def test_every_archived_fact_is_held_by_a_note_that_stays(vault):
    for number in range(6):
        write(vault, f"acme-old{'-copy' * number}.md", ACME, 30 - number)
    report = note_dedup.plan(vault)
    safe = {p for p, r in rows(report).items() if r["verdict"] == SAFE}
    assert len(safe) == 5
    assert not safe & {rel for r in rows(report).values() for rel in r["covered_by"]}


def test_a_chain_of_replacements_lands_on_the_newest(vault):
    write(vault, "plan-a.md", "# Plan\n\nPrice: $1\n", 9)
    write(vault, "plan-b.md", '---\nsupersedes: "[[plan-a]]"\n---\n# Plan\n\nPrice: $2\n', 5)
    write(vault, "plan-c.md", '---\nsupersedes: "[[plan-b]]"\n---\n# Plan\n\nPrice: $3\n', 1)
    found = rows(note_dedup.plan(vault))
    assert {p: (r["verdict"], r["covered_by"]) for p, r in found.items()} == {
        "plan-a.md": (SAFE, ["plan-c.md"]), "plan-b.md": (SAFE, ["plan-c.md"])}


def test_a_middle_note_stays_while_it_retires_a_kept_one(vault):
    write(vault, "plan-a.md", "# Plan\n\nPrice: $1\nGate code is 9921.\n", 9)
    write(vault, "plan-b.md", '---\nsupersedes: "[[plan-a]]"\n---\n# Plan\n\nPrice: $2\n', 5)
    write(vault, "plan-c.md", '---\nsupersedes: "[[plan-b]]"\n---\n# Plan\n\nPrice: $3\n', 1)
    found = rows(note_dedup.plan(vault))
    assert found["plan-a.md"]["verdict"] == PARTIAL
    assert found["plan-b.md"]["verdict"] == PROTECTED and "retires plan-a.md" in found["plan-b.md"]["reason"]


def test_archiving_never_re_aims_a_replacement_at_another_note(vault):
    write(vault, "a/price.md", "# Price list\n\nGold is $50.\n", 30)
    write(vault, "b/price.md", "# Price list\n\nCopper is $5 and must be prepaid in cash.\n", 20)
    write(vault, "a/new.md", '---\nsupersedes: "[[price]]"\n---\n# Price list\n\nGold is $50.\n', 1)
    found = rows(note_dedup.plan(vault))
    assert found["a/price.md"]["verdict"] == PROTECTED and "b/price.md" in found["a/price.md"]["reason"]


@pytest.mark.parametrize("link", ["See [[acme-old]].", "See [notes](acme-old.md).", "Source: acme-old.md:3"])
def test_a_note_other_notes_point_to_is_protected(vault, link):
    write(vault, "index.md", f"# Index\n\n{link}\n", 3)
    found = pair(vault, ACME, ACME)["acme-old.md"]
    assert found["verdict"] == PROTECTED and found["reason"] == "linked from index.md"


def test_parked_empty_binary_and_linked_files_are_left_alone(vault, tmp_path):
    outside = write(tmp_path, "outside.md", ACME, 1)
    write(vault, "acme.md", ACME, 30)
    write(vault, "_archive/acme.md", ACME, 1)
    write(vault, "latin.md", ACME.encode() + b"caf\xe9\n", 1)
    write(vault, "blank-a.md", "\n", 9)
    write(vault, "blank-b.md", "\n", 1)
    (vault / "link.md").symlink_to(outside)
    report = note_dedup.plan(vault)
    assert report["groups"] == []
    assert {"path": "latin.md", "reason": "not UTF-8 text"} in report["skipped"]


def test_default_run_changes_nothing(vault, capsys):
    pair(vault, ACME, ACME)
    before = snapshot(vault)
    for shape in ([], ["--json"], ["--markdown"]):
        main(["dedup-notes", "--vault", str(vault), *shape])
        assert SAFE in capsys.readouterr().out
        assert snapshot(vault) == before


def test_apply_then_undo_is_byte_exact(vault, capsys):
    write(vault, "projects/acme-old.md", ACME.replace("\n", "\r\n"), 30).chmod(0o640)
    write(vault, "acme-new.md", ACME, 1)
    write(vault, "other.md", "# Other\n\nUnrelated fact.\n", 1)
    before = snapshot(vault)
    main(["dedup-notes", "--vault", str(vault), "--apply-archive", "--json"])
    done = json.loads(capsys.readouterr().out)["archive"]
    manifest = json.loads((vault / "_archive" / f"{done['batch']}.json").read_text())
    assert manifest["notes"] == [{
        "path": "projects/acme-old.md", "archived_to": f"_archive/.{done['batch']}/projects/acme-old.md",
        "sha256": hashlib.sha256(before["projects/acme-old.md"][0]).hexdigest(), "facts_kept_in": ["acme-new.md"]}]
    after = snapshot(vault)
    assert "projects/acme-old.md" not in after and after[manifest["notes"][0]["archived_to"]] == before["projects/acme-old.md"]
    assert {k: after[k] for k in ("acme-new.md", "other.md")} == {k: before[k] for k in ("acme-new.md", "other.md")}
    assert note_dedup.plan(vault)["groups"] == []
    main(["dedup-notes", "--vault", str(vault), "--undo", done["batch"]])
    assert snapshot(vault) == before


def test_apply_moves_only_safe_notes(vault):
    pair(vault, ACME, ACME)
    write(vault, "globex-old.md", "# Globex\n\nOwner: Ana\nPlan: gold\nPhone: 555-0101\n", 30)
    write(vault, "globex-new.md", "# Globex\n\nOwner: Ana\nPlan: gold\nPhone: 555-0199\n", 1)
    done = note_dedup.apply_archive(note_dedup.plan(vault))
    assert [e["path"] for e in done["moved"]] == ["acme-old.md"]
    assert (vault / "globex-old.md").is_file()


@pytest.mark.parametrize("edited", ["acme-old.md", "acme-new.md"])
def test_an_edit_after_the_scan_stops_the_move(vault, edited):
    pair(vault, ACME, ACME)
    report = note_dedup.plan(vault)
    (vault / edited).write_text("# Acme\n\nOwner: Kim\n")
    before = {n: (vault / n).read_bytes() for n in ("acme-old.md", "acme-new.md")}
    done = note_dedup.apply_archive(report)
    assert done["moved"] == [] and "changed after the scan" in done["skipped"][0]["reason"]
    assert before == {n: (vault / n).read_bytes() for n in before}


def test_a_crash_between_moves_can_be_undone(vault, monkeypatch):
    for name, age in (("acme.md", 9), ("acme copy.md", 5), ("inbox/acme.md", 1)):
        write(vault, name, ACME, age)
    before, rename, calls = snapshot(vault), os.rename, []

    def crash(source, target):
        calls.append(source)
        if len(calls) == 2:
            raise KeyboardInterrupt
        rename(source, target)

    monkeypatch.setattr(note_dedup.os, "rename", crash)
    with pytest.raises(KeyboardInterrupt):
        note_dedup.apply_archive(note_dedup.plan(vault))
    monkeypatch.undo()
    batch = next((vault / "_archive").glob("*.json")).stem
    assert note_dedup.undo(vault, batch)["left"] == []
    assert snapshot(vault) == before


def test_undo_never_overwrites_and_can_be_finished_later(vault):
    pair(vault, ACME, ACME)
    batch = note_dedup.apply_archive(note_dedup.plan(vault))["batch"]
    (vault / "acme-old.md").write_text("a new note")
    assert note_dedup.undo(vault, batch)["left"] == [{"path": "acme-old.md", "reason": "another file is there now"}]
    assert (vault / "acme-old.md").read_text() == "a new note"
    (vault / "acme-old.md").unlink()
    assert note_dedup.undo(vault, batch)["restored"] == ["acme-old.md"]
    assert (vault / "acme-old.md").read_text() == ACME and not (vault / "_archive").exists()


def test_undo_refuses_a_manifest_that_points_elsewhere(vault, tmp_path):
    pair(vault, ACME, ACME)
    batch = note_dedup.apply_archive(note_dedup.plan(vault))["batch"]
    record = vault / "_archive" / f"{batch}.json"
    data = json.loads(record.read_text())
    data["notes"][0]["path"] = "../escaped.md"
    record.write_text(json.dumps(data))
    assert len(note_dedup.undo(vault, batch)["left"]) == 1 and not (tmp_path / "escaped.md").exists()
    with pytest.raises(ValueError, match="batch name"):
        note_dedup.undo(vault, "../../x")


def test_a_symlinked_archive_folder_is_refused(vault, tmp_path):
    pair(vault, ACME, ACME)
    (tmp_path / "elsewhere").mkdir()
    (vault / "_archive").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="symlink"):
        note_dedup.apply_archive(note_dedup.plan(vault))
    assert (vault / "acme-old.md").is_file() and not any((tmp_path / "elsewhere").iterdir())


def test_moving_needs_an_explicit_vault_but_reading_finds_the_indexed_one(vault, tmp_path, capsys):
    pair(vault, ACME, ACME)
    store = tmp_path / "store"
    cartridge_spec.compile_bundle(store, "notes", [ingest.Source("obsidian", "vault", str(vault))], "private")
    main(["dedup-notes", "--store", str(store), "--json"])
    assert json.loads(capsys.readouterr().out)["vault"] == str(vault)
    for argv in (["--apply-archive", "--store", str(store)], ["--store", str(tmp_path / "none")]):
        with pytest.raises(SystemExit, match="--vault"):
            main(["dedup-notes", *argv])


def answers(store, root, questions):
    """{question: (file, quote)} of the first current quote, which is the answer; weaker related quotes follow it."""
    server = mcp_server.Server(store, ["private"], local_unsigned=True)
    try:
        first = {q: next(c for c in parse_citations(server.memory_ask(q)) if c.is_current) for q in questions}
        return {q: (c.ref.split(f"{root.name}/")[-1], c.quote) for q, c in first.items()}
    finally:
        for engine in server.engines.values():
            engine.close()


@pytest.mark.parametrize("recompile", [False, True])
def test_ask_gives_the_same_answers_after_archiving(vault, tmp_path, recompile):
    store, questions = tmp_path / "store", {}
    for number, name in enumerate("falcon otter maple quartz ember willow comet harbor saffron tundra".split()):
        title = f"# {name.title()}\n\n"
        phone, old, new = f"555-01{number:02d}", f"on Tuesday at {number}:00", f"on Friday at {number}:30"
        write(vault, f"{name}.md", f'---\nsupersedes: "[[{name}-old]]"\n---\n{title}The {name} phone is {phone}.\nThe {name} sync runs {new}.\n', 1)
        write(vault, f"{name}-old.md", f"{title}The {name} phone is {phone}.\nThe {name} sync runs {old}.\n", 30)
        desk = f"# {name.title()} desk\n\nThe {name} desk code is {number}77.\n"
        write(vault, f"{name}-desk.md", desk, 30)
        write(vault, f"{name}-desk-copy.md", desk, 1)
        questions |= {f"What is the {name} phone?": phone, f"When does the {name} sync run?": new,
                      f"What is the {name} desk code?": f"{number}77"}
    sources = [ingest.Source("obsidian", "vault", str(vault))]
    cartridge_spec.compile_bundle(store, "notes", sources, "private")
    before = answers(store, vault, questions)
    assert all(fact in before[q][1] for q, fact in questions.items())
    done = note_dedup.apply_archive(note_dedup.plan(vault))
    assert len(done["moved"]) == 20 and done["skipped"] == []
    if recompile:
        cartridge_spec.compile_bundle(store, "notes", sources, "private")
    moved = {e["path"]: e["facts_kept_in"][0] for e in done["moved"]}
    after = answers(store, vault, questions)
    for question, (ref, quote) in before.items():
        path, _, line = ref.rpartition(":")
        assert after[question] == (f"{moved.get(path, path)}:{line}", quote)


def test_random_vaults_never_lose_a_line(tmp_path):
    """Checks the plan without its own parser: every line of an archived note is still in a kept note of that title."""
    archived = 0
    for seed in range(40):
        rng, root = random.Random(seed), tmp_path / str(seed)
        bank = [f"Fact {n} is {rng.randrange(9)}{n}." for n in range(12)]
        texts = {}
        for number in range(20):
            lines = rng.sample(bank, rng.randint(2, 6)) + ([f"Only {number}."] if rng.random() < 0.2 else [])
            texts[f"note-{'old-' * number}x.md"] = f"# T{rng.randrange(2)}\n\n" + "\n".join(lines) + "\n"
        for number, (name, text) in enumerate(texts.items()):
            write(root, name, text, 30 - number)
        done = note_dedup.apply_archive(note_dedup.plan(root))
        left = [p.read_text().splitlines() for p in root.glob("*.md")]
        for entry in done["moved"]:
            lines = texts[entry["path"]].splitlines()
            held = {line for other in left if other[0] == lines[0] for line in other}
            assert set(lines) <= held, (seed, entry)
        archived += len(done["moved"])
    assert archived > 40


def build_scale(root):
    """500 notes: 350 distinct, 50 exact copies, 50 superseded, 50 copies that each hold one extra fact."""
    rng = random.Random(7)
    words = "ledger harbor copper signal meadow vector lantern anchor cedar motor basil cobalt orbit pepper canyon velvet".split()

    def body(number):
        filler = "".join(f"- The {rng.choice(words)} {rng.choice(words)} for item {number} uses {rng.choice(words)} part {number}-{n}.\n" for n in range(12))
        return f"# Project {number}\n\nOwner: Person {number}\nPrice: ${number}00\n\n## Details\n\n{filler}"

    expected = {}
    for number in range(350):
        text, name = body(number), f"area{number % 7}/project-{number}.md"
        head = ""
        if 50 <= number < 100:
            head = f'---\nsupersedes: "[[project-{number}-old]]"\n---\n'
        write(root, name, head + text, 1)
        old = f"area{number % 7}/project-{number}-old.md"
        if number < 50:
            write(root, old, text, 30)
        elif number < 100:
            write(root, old, text.replace(f"${number}00", f"${number}50"), 30)
        elif number < 150:
            write(root, old, text + f"- Gate code {number} opens the side door.\n", 30)
        if number < 150:
            expected[old] = SAFE if number < 100 else PARTIAL
    return expected


def test_500_notes_are_planned_correctly_in_under_one_and_a_half_seconds(vault, capsys):
    expected = build_scale(vault)
    times = []
    for _ in range(3):
        started = time.perf_counter()
        report = note_dedup.plan(vault)
        times.append(time.perf_counter() - started)
    assert report["scanned"] == 500
    assert {p: r["verdict"] for p, r in rows(report).items()} == expected
    assert all(len(r["unique"]) == 1 and re.search(r"Gate code \d+", r["unique"][0]["text"])
               for r in rows(report).values() if r["verdict"] == PARTIAL)
    with capsys.disabled():
        print(f"\n500 notes: best {min(times):.3f}s, worst {max(times):.3f}s of {len(times)} runs")
    speed.record('500 notes, best of 3', min(times) * 1000)
