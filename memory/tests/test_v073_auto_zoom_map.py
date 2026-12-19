"""v0.7.3 auto zoom map: memory_ask answers project overview and project status questions from live notes."""

import datetime
import random
import statistics
import time

import speed
import pytest

from coldmemory import citations, ledger, scope_keys, usage
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.verifier import NO_MATCH

BUDGET = 200
PROJECTS = ["atlas", "birch", "cobalt", "delta", "ember", "fjord", "granite", "harbor", "indigo", "juniper"]
THINGS = ["build cache key", "staging port", "on-call alias", "release branch", "deploy window", "error budget",
          "api version", "feature flag", "dashboard id", "backup bucket", "test shard count", "team channel",
          "primary region", "rate limit", "docs path", "sdk version", "queue name", "cron schedule",
          "service account", "log index", "metrics prefix", "retry limit", "timeout setting", "db schema name",
          "cdn host", "support queue", "pager rotation", "license id", "budget code", "vendor contact id"]
BLOCKERS = ["waiting on vendor contract", "flaky payments sandbox", "missing design sign-off",
            "security review pending", "data migration script failing", "hiring freeze on QA",
            "partner API rate limit", "budget approval stuck", "SSL certificate renewal", "license audit open",
            "legal review of terms", "staging cluster out of memory", "app store rejection", "GPU quota request",
            "pricing page copy unapproved", "SSO metadata from client", "load balancer misconfig",
            "test flakiness in checkout", "backlog of support tickets", "outdated SDK in iOS app",
            "contractor onboarding delay", "warehouse sync lag", "email deliverability drop", "feature flag cleanup"]
SYL = ["ka", "lo", "mi", "ru", "te", "zo", "pa", "ne", "vi", "do", "su", "ra", "ge", "bo", "fi"]
OVERVIEW = ["Which projects are active right now and what is blocking each one?",
            "Give me all active projects and their current blockers.",
            "Portfolio overview: every active project and open blockers.",
            "List all projects that are still active and anything blocked.",
            "What are the open blockers across active projects?"]


def _write(path, day, title, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    date = datetime.date(2026, 1, 1) + datetime.timedelta(days=day)
    path.write_text(f"---\ndate: {date.isoformat()}\n---\n# {title}\n{text}\n", encoding="utf-8")


def _workload(notes):
    rng = random.Random(20261210)
    blockers, used = list(BLOCKERS), set()
    rng.shuffle(blockers)
    active = set(rng.sample(PROJECTS, 7))
    truth, files = {}, {}
    for p in PROJECTS:
        final = rng.choice(["on track", "at risk", "blocked"]) if p in active else "archived"
        earlier = [s for s in ["on track", "at risk", "blocked", "paused"] if s != final]
        statuses = [rng.choice(earlier), rng.choice(earlier), final]
        for k, s in enumerate(statuses, 1):
            _write(notes / "status" / f"{p}-{k}.md", 10 * k, f"{p} status update {k}",
                   f"{p} status update {k}: {s}.")
        resolved = blockers.pop()
        _write(notes / "blocker" / f"{p}-old.md", 5, f"{p} old blocker", f"{p} blocker: {resolved}.")
        _write(notes / "resolved" / f"{p}-old.md", 25, f"{p} blocker fixed", f"{p} blocker resolved: {resolved}.")
        open_b = [blockers.pop() for _ in range(rng.choice([1, 2]) if p in active else 0)]
        for n, b in enumerate(open_b):
            files[p, b] = notes / "blocker" / f"{p}-{n}.md"
            _write(files[p, b], 15 + n, f"{p} blocker {n}", f"{p} blocker: {b}.")
        facts = {}
        for n, thing in enumerate(THINGS):
            while (value := f"{rng.choice(SYL)}{rng.choice(SYL)}{rng.choice(SYL)}-{rng.randint(100, 999)}") in used:
                pass
            used.add(value)
            facts[thing] = value
            _write(notes / "facts" / f"{p}-{n:02}.md", n, f"{p} {thing}", f"{p} {thing} is {value}.")
        for n in range(8):
            _write(notes / "standup" / f"{p}-{n}.md", 30 + n, f"{p} standup {n}",
                   f"{p} standup: talked about the {rng.choice(THINGS)} again, no change.")
        truth[p] = {"active": p in active, "status": f"{p} status update 3: {final}.", "resolved": resolved,
                    "open": open_b, "facts": facts}
    return truth, files


@pytest.fixture
def vault(tmp_path):
    notes, store = tmp_path / "notes", tmp_path / "store"
    store.mkdir(mode=0o700)
    truth, files = _workload(notes)
    compile_bundle(str(store), "notes", [parse_source(f"obsidian:{notes}")])
    return type("Vault", (), dict(notes=notes, store=store, truth=truth, files=files,
                                  server=Server(str(store), ["private"], local_unsigned=True)))


def _score(text, need):
    low = text.lower()
    return sum(n.lower() in low for n in need) / len(need)


def _overview_need(truth):
    return [p for p in PROJECTS if truth[p]["active"]] + [b for p in PROJECTS for b in truth[p]["open"]]


def test_overview_questions_cover_every_active_project_and_open_blocker_in_200_words(vault):
    need = _overview_need(vault.truth)
    for q in OVERVIEW:
        text = vault.server.memory_ask(q, max_words=BUDGET)
        assert len(text.split()) <= BUDGET, text
        assert _score(text, need) == 1.0, text
        assert not text.startswith(NO_MATCH) and "exceeds the brief limit" not in text, text
        for p in PROJECTS:
            assert vault.truth[p]["resolved"].lower() not in text.lower(), text


def test_overview_lines_cite_the_live_file_and_line_they_quote(vault):
    text = vault.server.memory_ask("Give me all active projects and their current blockers.", max_words=BUDGET)
    p = next(p for p in PROJECTS if vault.truth[p]["open"])
    blocker = vault.truth[p]["open"][0]
    path = vault.files[p, blocker]
    line = path.read_text(encoding="utf-8").split("\n")[4]
    assert f'- {path}:5 [current]\n  "{line}"' in text, text
    status = vault.server.memory_ask(f"How is {p} going, anything blocking it?", max_words=BUDGET)
    for answer in (text, status):
        cited = citations.parse_citations(answer)
        zoom = [c for c in cited if c.ref.startswith(str(vault.notes))][:3]
        assert len(zoom) == 3 and all(c.is_current for c in zoom), cited
        assert f"{path}:5" in usage.extract_cited_refs(answer), answer


def test_project_status_questions_return_latest_status_and_open_blockers(vault):
    scores = []
    for p in PROJECTS:
        need = [vault.truth[p]["status"], *vault.truth[p]["open"]]
        for q in (f"What is the current status of {p} and its blockers?", f"How is {p} going, anything blocking it?"):
            text = vault.server.memory_ask(q, max_words=BUDGET)
            assert len(text.split()) <= BUDGET, text
            scores.append(_score(text, need))
            other = next(o for o in PROJECTS if o != p and vault.truth[o]["open"])
            assert vault.truth[other]["open"][0] not in text, text
    assert statistics.mean(scores) == 1.0


def test_bad_lines_never_become_project_state(vault):
    _write(vault.notes / "runbooks" / "atlas.md", 300, "Atlas",
           "Example:\n```\natlas status: EXAMPLE ONLY\natlas blocker: FENCED-7Q\n```\n"
           "HTTP status: 200 from the gateway.\nJSON status: parsed.\nThe status of testing: ongoing")
    overview = vault.server.memory_ask("Give me all active projects and their current blockers.", max_words=BUDGET)
    status = vault.server.memory_ask("How is atlas going, anything blocking it?", max_words=BUDGET)
    for text in (overview, status):
        assert vault.truth["atlas"]["status"] in text, text
        for bad in ("EXAMPLE ONLY", "FENCED-7Q", "HTTP status", "JSON status", "ongoing"):
            assert bad not in text, text


def test_exact_needle_questions_stay_untouched_between_overview_questions(vault):
    rng = random.Random(7)
    need = _overview_need(vault.truth)
    for n, p in enumerate(PROJECTS):
        overview = vault.server.memory_ask(OVERVIEW[n % len(OVERVIEW)], max_words=BUDGET)
        assert _score(overview, need) == 1.0, overview
        for thing in rng.sample(THINGS, 4):
            text = vault.server.memory_ask(f"What is the {thing} for {p}?", max_words=BUDGET)
            assert vault.truth[p]["facts"][thing] in text, text
            assert "Project overview" not in text and "Project status" not in text, text
    _write(vault.notes / "api" / "gateway.md", 3, "Gateway", "The health check timeout for atlas is 9s.\n"
           "The HTTP status code for health check is 204.")
    for q in ("What is the health check timeout for atlas?", "Which folder contains projects?",
              "What is the HTTP status code for health check?"):
        text = vault.server.memory_ask(q, max_words=BUDGET)
        assert "Project overview" not in text and "Project status" not in text, text


def test_deleted_blocker_note_leaves_the_overview_on_the_next_query(vault):
    p = next(p for p in PROJECTS if vault.truth[p]["open"])
    blocker = vault.truth[p]["open"][0]
    q = "Give me all active projects and their current blockers."
    assert blocker in vault.server.memory_ask(q, max_words=BUDGET)
    vault.files[p, blocker].unlink()
    text = vault.server.memory_ask(q, max_words=BUDGET)
    assert blocker not in text, text
    assert str(vault.files[p, blocker]) not in text, text
    assert blocker not in vault.server.memory_ask(f"How is {p} going?", max_words=BUDGET)


def test_edited_status_and_resolved_blocker_update_on_the_next_query(vault):
    p = next(p for p in PROJECTS if vault.truth[p]["open"])
    blocker = vault.truth[p]["open"][0]
    _write(vault.notes / "status" / f"{p}-4.md", 90, f"{p} status update 4", f"{p} status update 4: shipped to beta.")
    _write(vault.files[p, blocker], 15, f"{p} blocker 0", f"{p} blocker resolved: {blocker}.")
    text = vault.server.memory_ask(f"How is {p} going, anything blocking it?", max_words=BUDGET)
    assert f"{p} status update 4: shipped to beta." in text, text
    assert vault.truth[p]["status"] not in text, text
    assert f"{p} blocker: {blocker}" not in text, text
    overview = vault.server.memory_ask("Portfolio overview: every active project and open blockers.", max_words=BUDGET)
    assert "shipped to beta" in overview and blocker not in overview, overview


def test_secrets_in_status_and_blocker_lines_never_reach_the_overview(vault):
    token = "ghp_" + ("Ab12" * 9)
    aws = "AKIA" + ("ABCD" * 4)
    _write(vault.notes / "blocker" / "atlas-secret.md", 40, "atlas secret blocker",
           f"atlas blocker: deploy token {token} expired.")
    _write(vault.notes / "status" / "atlas-9.md", 95, "atlas status update 9", f"atlas status update 9: key {aws} rotated.")
    for q in ("Give me all active projects and their current blockers.", "How is atlas going?"):
        text = vault.server.memory_ask(q, max_words=BUDGET)
        assert "atlas" in text and "expired" in text, text
        assert token not in text and aws not in text, text


@pytest.mark.parametrize("change", ["edit", "delete", "symlink", "unresolve"])
def test_warm_map_rereads_its_sources_when_the_walk_is_throttled(vault, monkeypatch, tmp_path, change):
    monkeypatch.setenv("COLDMEMORY_WALK_SECONDS", "3600")
    p = next(p for p in PROJECTS if vault.truth[p]["active"] and vault.truth[p]["open"])
    blocker, resolved = vault.truth[p]["open"][0], vault.truth[p]["resolved"]
    q = "Give me all active projects and their current blockers."
    warm = vault.server.memory_ask(q, max_words=BUDGET)
    assert blocker in warm and resolved not in warm, warm
    path = vault.files[p, blocker]
    if change == "edit":
        _write(path, 15, f"{p} blocker 0", f"{p} blocker resolved: {blocker}.")
    elif change == "delete":
        path.unlink()
    elif change == "symlink":
        outside = tmp_path / "outside.md"
        _write(outside, 15, "evil", f"{p} blocker: EVIL-SWAP-7Q.")
        path.unlink()
        path.symlink_to(outside)
    else:
        (vault.notes / "resolved" / f"{p}-old.md").unlink()
    text = vault.server.memory_ask(q, max_words=BUDGET)
    assert "EVIL-SWAP-7Q" not in text, text
    if change == "unresolve":
        assert blocker in text and resolved in text, text
    else:
        assert blocker not in text, text
        assert vault.truth[p]["status"].split(": ")[1].rstrip(".") in text, text


def test_explicit_only_stack_keeps_no_match_and_answers_when_asked_by_name(vault):
    server = Server(str(vault.store), ["private:ro,explicit"], local_unsigned=True)
    q = "Give me all active projects and their current blockers."
    assert server.memory_ask(q, max_words=BUDGET).startswith(NO_MATCH)
    named = server.memory_ask(q, max_words=BUDGET, scope="private")
    assert _score(named, _overview_need(vault.truth)) == 1.0, named


@pytest.fixture
def scoped(tmp_path):
    store = tmp_path / "store"
    keys, trust = {}, {}
    (tmp_path / "keys").mkdir()
    for scope, project, blocker in (("client-a", "aurora", "AURORA-ONLY-7Q"), ("client-b", "borealis", "BOREALIS-ONLY-7Q")):
        keys[scope] = scope_keys.generate(tmp_path / "keys", scope)
        vault = tmp_path / f"{scope}-vault"
        _write(vault / f"{project}-status.md", 1, f"{project} status", f"{project} status: on track.")
        _write(vault / f"{project}-blocker.md", 2, f"{project} blocker", f"{project} blocker: {blocker}.")
        compile_bundle(store, f"{scope}-notes", [parse_source(f"obsidian:{vault}")], scope,
                       sign_key=keys[scope] / "sign.pem", policy={"mosaics": []})
        ledger.decide(ledger.book(store, scope), f"{project}-note", f"The {project} policy is fixed.")
        trust[scope] = f"{scope}={keys[scope] / 'trust.pem'}"
    return store, trust


def test_overview_never_crosses_scope_boundaries(scoped):
    store, trust = scoped
    q = "Give me all active projects and their current blockers."
    alone = Server(str(store), ["client-a"], trust_keys=[trust["client-a"]]).memory_ask(q, max_words=BUDGET)
    assert "aurora" in alone and "AURORA-ONLY-7Q" in alone, alone
    assert "borealis" not in alone.lower() and "BOREALIS-ONLY-7Q" not in alone, alone
    both = Server(str(store), ["client-a", "client-b"], trust_keys=list(trust.values()))
    for scope, mine, other in (("client-a", "AURORA", "BOREALIS"), ("client-b", "BOREALIS", "AURORA")):
        text = both.memory_ask(q, max_words=BUDGET, scope=scope)
        assert f"{mine}-ONLY-7Q" in text and f"{other}-ONLY-7Q" not in text, text
        status = both.memory_ask(f"How is {other.lower()} going?", max_words=BUDGET, scope=scope)
        assert f"{other}-ONLY-7Q" not in status, status


def test_overview_and_status_answers_stay_fast(vault):
    q = "Give me all active projects and their current blockers."
    vault.server.memory_ask(q, max_words=BUDGET)
    overview, needle = [], []
    for _ in range(15):
        started = time.thread_time()
        text = vault.server.memory_ask(q, max_words=BUDGET)
        overview.append(time.thread_time() - started)
        started = time.thread_time()
        vault.server.memory_ask("What is the staging port for atlas?", max_words=BUDGET)
        needle.append(time.thread_time() - started)
    assert _score(text, _overview_need(vault.truth)) == 1.0, text
    speed.record('overview answer p50', statistics.median(overview) * 1000)
    speed.record('single fact answer p50', statistics.median(needle) * 1000)
