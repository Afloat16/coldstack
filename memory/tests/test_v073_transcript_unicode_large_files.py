"""v0.7.3: transcript answers under a matched question, Unicode notes and queries, and Markdown files over 1 MiB."""

import time

import speed
from coldmemory import ingest
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.verifier import NO_MATCH, terms

ENGLISH = ("# Release train\n\nThe release train leaves every Tuesday at noon from the main branch.\n")


def _server(tmp_path, files):
    notes, store = tmp_path / "notes", tmp_path / "store"
    store.mkdir(mode=0o700)
    paths = {}
    for rel, text in files.items():
        path = notes / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        paths[rel] = path
    compile_bundle(str(store), "notes", [parse_source(f"obsidian:{notes}")])
    return Server(str(store), ["private"], local_unsigned=True), paths


def _line_of(path, needle):
    return next(n for n, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1) if needle in line)


def test_matched_user_question_brings_the_assistant_answer_below_it(tmp_path):
    chat = ("# Orders report chat\n\n## User\n\nHow did we fix the slow orders report query last sprint?\n\n"
            "## Assistant\n\nWe added a composite index on customer_id plus created_at, so it runs in 2 seconds "
            "instead of 40.\n")
    faq = ("# Billing FAQ\n\n## Question\n\nWhy do invoices for annual customers arrive twice?\n\n"
           "## Answer\n\nThe renewal job and the proration job both send one; proration mail is now muted.\n")
    server, paths = _server(tmp_path, {"chat.md": chat, "faq.md": faq, "release.md": ENGLISH})

    answer_line = _line_of(paths["chat.md"], "## Assistant")
    located = server.memory_locate("How did we fix the slow orders report query?", top_k=5)
    assert f"{paths['chat.md']}:{answer_line} [current]" in located, located
    asked = server.memory_ask("How did we fix the slow orders report query?")
    span = f"{_line_of(paths['chat.md'], 'slow orders')}-{_line_of(paths['chat.md'], 'composite index')}"
    assert f"{paths['chat.md']}:{span} [current]" in asked and "composite index on customer_id" in asked, asked

    faq_line = _line_of(paths["faq.md"], "## Answer")
    located = server.memory_locate("Why do annual customers get invoices twice?", top_k=5)
    assert f"{paths['faq.md']}:{faq_line} [current]" in located, located
    asked = server.memory_ask("Why do annual customers get invoices twice?")
    span = f"{_line_of(paths['faq.md'], 'invoices for annual')}-{_line_of(paths['faq.md'], 'renewal job')}"
    assert f"{paths['faq.md']}:{span} [current]" in asked and "proration mail is now muted" in asked, asked
    assert "Possible conflict" not in asked, asked


def test_one_long_transcript_does_not_take_every_slot(tmp_path):
    turns = "".join(f"## User\n\nCan we deploy the payments canary on day {n}?\n\n"
                    f"## Assistant\n\nDay {n} canary deploy for payments is fine after the smoke checks.\n\n"
                    for n in range(1, 13))
    others = {f"deploy-{n}.md": f"# Payments deploy note {n}\n\nPayments canary deploy rule {n}: page the on-call first.\n"
              for n in range(1, 5)}
    server, paths = _server(tmp_path, {"long-chat.md": "# Payments chat\n\n" + turns, **others})
    located = server.memory_locate("payments canary deploy", top_k=6)
    lines = located.splitlines()
    assert len(lines) == 6, located
    assert sum(str(paths["long-chat.md"]) in line for line in lines) <= 2, located
    assert sum(any(str(paths[rel]) in line for rel in others) for line in lines) >= 4, located


def test_chinese_and_portuguese_notes_match_their_queries_without_english_regression(tmp_path):
    chinese = "# 数据库迁移决定\n\n我们决定在三月把订单数据库迁移到新的集群。\n"
    portuguese = "# Decisão de migração\n\nA migração do banco de dados será concluída em março pela equipe de operações.\n"
    server, paths = _server(tmp_path, {"zh.md": chinese, "pt.md": portuguese, "release.md": ENGLISH})

    assert terms("订单数据库什么时候迁移？") and terms("migração") == terms("migracao")

    asked = server.memory_ask("订单数据库什么时候迁移？")
    assert not asked.startswith(NO_MATCH), asked
    assert f"{paths['zh.md']}:3" in asked and "迁移到新的集群" in asked, asked
    located = server.memory_locate("订单数据库迁移", top_k=3)
    assert located.splitlines()[0].startswith(f"- {paths['zh.md']}:"), located

    for query in ("Quando será concluída a migração do banco?", "Quando sera concluida a migracao do banco?"):
        asked = server.memory_ask(query)
        assert f"{paths['pt.md']}:3" in asked and "concluída em março" in asked, (query, asked)

    asked = server.memory_ask("When does the release train leave?")
    assert f"{paths['release.md']}:3" in asked and "every Tuesday at noon" in asked, asked
    assert terms("The release train leaves Tuesday") == ["releas", "train", "leav", "tuesday"]


def _big_note(fact):
    parts, size, n = ["# Agent session log\n"], 0, 0
    while size < (3 << 19):
        n += 1
        block = f"\n## Turn {n}\n\n" + "".join(f"Routine log rotation entry {n}.{k} finished without errors.\n"
                                               for k in range(20))
        parts.append(block)
        size += len(block)
    parts.append(f"\n## Turn {n + 1}\n\n{fact}\n")
    return "".join(parts)


def test_markdown_over_one_mib_is_indexed_quoted_live_and_forgotten_on_delete(tmp_path):
    fact = "The vault unseal quorum is seven of nine keyholders."
    server, paths = _server(tmp_path, {"session.md": _big_note(fact), "release.md": ENGLISH})
    path = paths["session.md"]
    raw = path.read_bytes()
    assert len(raw) > (3 << 19) and raw.index(fact.encode()) > (1 << 20)

    line = _line_of(path, fact)
    asked = server.memory_ask("What is the vault unseal quorum?")
    assert f'- {path}:{line} [current]\n  "{fact}"' in asked, asked
    located = server.memory_locate("vault unseal quorum", top_k=3)
    assert located.splitlines()[0].startswith(f"- {path}:{line - 2} [current]"), located

    path.write_text(path.read_text(encoding="utf-8").replace("seven of nine", "five of nine"), encoding="utf-8")
    asked = server.memory_ask("What is the vault unseal quorum?")
    assert f"{path}:{line}" in asked and "five of nine" in asked and "seven of nine" not in asked, asked

    path.unlink()
    asked = server.memory_ask("What is the vault unseal quorum?")
    assert str(path) not in asked and "five of nine" not in asked, asked


def test_files_over_the_hard_cap_and_binary_files_are_skipped_and_counted(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "ok.md").write_text(ENGLISH, encoding="utf-8")
    with open(notes / "huge.md", "wb") as handle:
        handle.write(b"# Huge\n\nThe vault unseal quorum is three.\n")
        handle.truncate(ingest.MAX_BYTES + 1)
    (notes / "blob.md").write_bytes(b"# Blob\n\nvault unseal\x00\x01\x02\n")
    assert ingest.MAX_BYTES >= 16 << 20

    corpus = ingest.Corpus([parse_source(f"obsidian:{notes}")])
    corpus.refresh()
    assert set(corpus.notes) == {"notes/ok.md"}, set(corpus.notes)
    assert sum(corpus.skipped.values()) == 2, corpus.skipped


def test_a_reply_is_paired_only_when_it_sits_right_under_the_question(tmp_path):
    note = ("# Billing chat\n\n## User\n\nWhy do invoices for annual customers arrive twice?\n\n"
            "## Unrelated appendix\n\nOffice plants get watered on Fridays.\n\n"
            "## Answer\n\nThe renewal job and the proration job both send one.\n")
    server, paths = _server(tmp_path, {"chat.md": note, "release.md": ENGLISH})
    located = server.memory_locate("Why do annual customers get invoices twice?", top_k=5)
    assert f"{paths['chat.md']}:{_line_of(paths['chat.md'], '## User')} [current]" in located, located
    assert f"{paths['chat.md']}:{_line_of(paths['chat.md'], '## Answer')} [current]" not in located, located


def test_folding_a_long_ascii_run_before_an_accent_is_linear():
    from coldmemory import verifier

    fold = getattr(verifier, "fold", None)
    assert fold is not None
    started = time.perf_counter()
    folded = fold("a" * 100000 + "中é")
    speed.record('fold 100,000 letters', (time.perf_counter() - started) * 1000)
    assert folded == "a" * 100000 + "中e"
