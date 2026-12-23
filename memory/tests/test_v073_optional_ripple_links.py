import os
import subprocess
import time
from datetime import datetime, timezone
import sys
from pathlib import Path

import pytest

from coldmemory import ledger, mcp_server
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

ROOT = Path(__file__).resolve().parents[1]
JAN, MAR, MAY = 1767225600, 1772323200, 1777593600
DEC_2025, FEB, APR = "2025-12-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"
NAMES = ["amber", "birch", "cedar", "delta", "ember", "fjord", "garnet", "harbor", "indigo", "juniper", "kestrel",
         "lumen", "maple", "nectar", "onyx", "prairie", "quartz", "raven", "sable", "tundra", "umber", "violet",
         "willow", "xenon", "yarrow", "zephyr"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", "1")
    vault = tmp_path / "vault"
    vault.mkdir()
    store = tmp_path / "store"

    class World:
        def note(self, name, text, when=JAN):
            path = vault / name
            path.write_text(text)
            os.utime(path, (when, when))
            return path

        def compile(self):
            compile_bundle(store, "notes", [parse_source(f"obsidian:{vault}")])

        def ask(self, query):
            return Server(store, local_unsigned=True).memory_ask(query)

    w = World()
    w.vault, w.store, w.folder = vault, store, ledger.book(store, "private")
    return w


def block(answer, name):
    """The lines under the citation of one file, up to the next citation."""
    lines = answer.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("- ") and f"{name}:" in line]
    assert starts, f"{name} not cited in:\n{answer}"
    rest = []
    for line in lines[starts[0] + 1:]:
        if line.startswith("- "):
            break
        rest.append(line)
    return "\n".join(rest)


def test_note_is_flagged_after_its_decision_changes_and_clears_once_the_note_is_touched(world, tmp_path):
    note = world.note("billing.md", "# Billing\n\ndepends: auth-provider\n\nThe billing webhook talks to Auth0 for "
                                    "login tokens.\n")
    world.compile()
    ledger.decide(world.folder, "auth-provider", "We use Auth0 for login.", decided=DEC_2025)
    query = "What does the billing webhook talk to?"
    before = world.ask(query)
    assert "billing.md:5" in before and "[check:" not in before

    ledger.decide(world.folder, "auth-provider", "We use Okta for login.", decided=FEB)
    after = world.ask(query)
    assert "[check: auth-provider changed]" in block(after, "billing.md")
    assert after.count("[check:") == 1

    env = {k: v for k, v in os.environ.items() if not k.startswith(("COLDMEMORY", "XDG_"))}
    env.update(HOME=str(tmp_path), PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", COLDMEMORY_NO_USAGE_LOG="1")
    cli = subprocess.run([sys.executable, "-m", "coldmemory", "ask", "--store", str(world.store), query],
                         capture_output=True, text=True, env=env, timeout=60)
    assert cli.returncode == 0, cli.stderr
    assert "[check: auth-provider changed]" in block(cli.stdout, "billing.md")

    os.utime(note, (MAR, MAR))
    assert "[check:" not in world.ask(query)


def test_forgotten_decision_flags_its_dependents(world):
    world.note("retention.md", "# Logs\n\nThe log shipper keeps archives on cold storage. depends: log-retention\n")
    world.compile()
    ledger.decide(world.folder, "log-retention", "Keep logs for 30 days.", decided=DEC_2025)
    query = "Where does the log shipper keep archives?"
    assert "[check:" not in world.ask(query)

    ledger.forget(world.folder, "log-retention", when=FEB)
    assert "[check: log-retention forgotten]" in block(world.ask(query), "retention.md")


def test_two_hop_links_and_cycles(world, tmp_path):
    world.note("gateway.md", "# Gateway\n\n- depends: edge-cache\n\nThe gateway router pins the edge cache "
                             "region.\n")
    world.note("loop.md", "---\ndepends: [cycle-a]\n---\n# Loop\n\nThe loop poller retries the cycle queue.\n")
    world.compile()
    ledger.decide(world.folder, "cdn-vendor", "Fastly is our CDN vendor.", decided=DEC_2025)
    ledger.decide(world.folder, "edge-cache", "Edge cache sits in the vendor's EU region.", decided=DEC_2025,
                  depends="cdn-vendor")
    ledger.decide(world.folder, "cycle-a", "Cycle A waits on B.", decided=DEC_2025, depends="cycle-b")
    ledger.decide(world.folder, "cycle-b", "Cycle B waits on A.", decided=DEC_2025, depends=["cycle-a"])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COLDMEMORY", "XDG_"))}
    env.update(HOME=str(tmp_path), PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", COLDMEMORY_NO_USAGE_LOG="1")
    cli = [sys.executable, "-m", "coldmemory", "decide", "--store", str(world.store)]
    made = subprocess.run([*cli, "--depends", "cdn-vendor,edge-cache", "--depends", "cycle-a", "--json", "cli-key",
                           "Set by the command line."], capture_output=True, text=True, env=env, timeout=60)
    assert made.returncode == 0, made.stderr
    assert '"depends": ["cdn-vendor", "edge-cache", "cycle-a"]' in made.stdout
    assert ledger.active_at(world.folder)["cli-key"].depends == ("cdn-vendor", "edge-cache", "cycle-a")
    refused = subprocess.run([*cli, "--depends", "../../etc/passwd", "cli-bad", "Crafted."], capture_output=True,
                             text=True, env=env, timeout=60)
    assert refused.returncode != 0 and "cli-bad" not in ledger.active_at(world.folder)
    gateway, loop = "What does the gateway router pin?", "What does the loop poller retry?"
    assert "[check:" not in world.ask(gateway)
    assert "[check:" not in world.ask(loop)

    ledger.decide(world.folder, "cdn-vendor", "Cloudflare is our CDN vendor.", decided=FEB, depends=())
    hop = block(world.ask(gateway), "gateway.md")
    assert "[check: cdn-vendor changed]" in hop and "edge-cache" not in hop

    ledger.decide(world.folder, "cycle-b", "Cycle B no longer waits.", decided=FEB, depends="cycle-a")
    cycled = block(world.ask(loop), "loop.md")
    assert cycled.count("[check:") == 1 and "[check: cycle-b changed]" in cycled

    ledger.decide(world.folder, "edge-cache", "Edge cache sits in the vendor's EU region for the gateway.",
                  decided="2026-01-15T00:00:00+00:00", depends="cdn-vendor")
    assert ledger.history(world.folder, "edge-cache")[0].depends == ("cdn-vendor",)
    stale_decision = world.ask("Where does the edge cache sit for the gateway?")
    assert "[check: cdn-vendor changed]" in block(stale_decision, "_ledger/private/edge-cache.md")


def name(i):
    return f"{NAMES[i % 26]}{NAMES[(i // 26) % 26]}"


def test_twenty_decisions_sixty_notes_catch_every_stale_note_with_no_false_alarms(world):
    roots, hops = [f"dec-{i:02d}" for i in range(10)], [f"dec-{i:02d}" for i in range(10, 20)]
    for key in roots:
        ledger.decide(world.folder, key, f"Decision {key} picks the first option.", decided=DEC_2025)
    for root, key in zip(roots, hops):
        ledger.decide(world.folder, key, f"Decision {key} builds on {root}.", decided=DEC_2025, depends=root)
    changed = roots[:5] + hops[5:]
    stale_keys = set(changed) | set(hops[:5])
    notes = {}
    for i in range(25):
        key = (roots + hops)[i % 20]
        notes[i] = ("inline", key, f"The {name(i)} widget talks to the provider. depends: {key}\n")
    for i in range(25, 40):
        key = hops[i % 10]
        notes[i] = ("frontmatter", key, f"---\ndepends: {key}\n---\nThe {name(i)} widget reuses that setup.\n")
    for i in range(40, 60):
        key = (roots + hops)[i % 20]
        notes[i] = ("decoy", key, f"The {name(i)} widget team chatted about {key}; this depends on nothing.\n")
    for i, (_, _, text) in notes.items():
        world.note(f"note-{i:02d}.md", f"# Note {i}\n\n{text}")
    world.note("note-03.md", f"# Note 3\n\n{notes[3][2]}", when=MAY)
    world.compile()
    plain = {i: world.ask(f"What does the {name(i)} widget team chat about?") for i in range(40, 60)}

    for key in changed:
        ledger.decide(world.folder, key, f"Decision {key} picks the second option.", decided=APR,
                      depends=ledger.active_at(world.folder)[key].depends)
    expected = {i for i, (role, key, _) in notes.items() if role != "decoy" and key in stale_keys and i != 3}
    flagged, wrong = set(), set()
    for i, (role, key, _) in notes.items():
        query = (f"What does the {name(i)} widget team chat about?" if role == "decoy"
                 else f"What does the {name(i)} widget talk to?" if role == "inline"
                 else f"What does the {name(i)} widget reuse?")
        answer = world.ask(query)
        if "[check:" in block(answer, f"note-{i:02d}.md"):
            (flagged if i in expected else wrong).add(i)
        if role == "decoy":
            assert block(answer, f"note-{i:02d}.md") == block(plain[i], f"note-{i:02d}.md")
    assert len(expected) == 34 and sum(notes[i][1] in hops[:5] for i in expected) == 10
    assert flagged == expected and not wrong


def test_crafted_keys_are_ignored_and_unreadable_scopes_never_leak(world):
    world.note("ops.md", "# Ops\n\ndepends: ../../etc/passwd\ndepends: team-secret\ndepends: deploy-window\n\n"
                         "The ops pager escalates to the on-call lead.\n")
    world.compile()
    team = ledger.book(world.store, "team")
    ledger.decide(team, "team-secret", "The team vault moved.", decided=DEC_2025)
    ledger.decide(world.folder, "deploy-window", "Deploys run Tuesday.", decided=DEC_2025)
    with pytest.raises(ValueError, match="depends"):
        ledger.decide(world.folder, "evil", "Crafted.", depends="../../etc/passwd")
    assert "evil" not in ledger.active_at(world.folder)

    ledger.decide(team, "team-secret", "The team vault moved again.", decided=FEB)
    ledger.decide(world.folder, "deploy-window", "Deploys run Thursday.", decided=FEB)
    answer = world.ask("Who does the ops pager escalate to?")
    lines = block(answer, "ops.md")
    assert "[check: deploy-window changed]" in lines
    assert "team-secret" not in answer and "passwd" not in lines and "etc" not in lines

    cited = f'- {world.vault / "ops.md"}:7 [current]\n  "The ops pager escalates to the on-call lead."'
    sources = [parse_source(f"obsidian:{world.vault}")]
    both = mcp_server.ripple_checks(world.store, ["private", "team"], cited, sources=sources)
    assert both.endswith("\n  [check: team-secret changed] [check: deploy-window changed]")
    assert "passwd" not in both


def test_symlinked_or_vanished_files_are_skipped_without_following_or_crashing(world, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("# Out\n\ndepends: deploy-window\n\nOutside the vault.\n")
    os.utime(outside, (JAN, JAN))
    (world.vault / "link.md").symlink_to(outside)
    ledger.decide(world.folder, "deploy-window", "Deploys run Thursday.", decided=FEB)
    sources = [parse_source(f"obsidian:{world.vault}")]
    for name in ("link.md", "gone.md", "../outside.md"):
        cited = f'- {world.vault}/{name}:5 [current]\n  "Outside the vault."'
        assert mcp_server.ripple_checks(world.store, ["private"], cited, sources=sources) == cited
    cited = f'- {outside}:5 [current]\n  "Outside the vault."'
    assert mcp_server.ripple_checks(world.store, ["private"], cited, sources=sources) == cited
    inside = world.note("inside.md", outside.read_text())
    cited = f'- {inside}:5 [current]\n  "Outside the vault."'
    stamped = mcp_server.ripple_checks(world.store, ["private"], cited, sources=sources)
    assert stamped.endswith("\n  [check: deploy-window changed]")


def test_fenced_examples_and_partial_tokens_are_not_links_but_quoted_frontmatter_lists_are(world):
    world.note("fenced.md", "# Fenced\n\nThe fenced sample shows the link syntax.\n\n```yaml\ndepends: auth-provider\n"
                            "```\n")
    world.note("dotted.md", "# Dotted\n\nThe dotted service reads prod settings. depends: auth-provider.prod\n")
    world.note("quoted.md", '---\ndepends: ["auth-provider"]\n---\n# Quoted\n\nThe quoted worker signs tokens.\n')
    world.compile()
    ledger.decide(world.folder, "auth-provider", "We use Okta for login.", decided=FEB)
    assert "[check:" not in block(world.ask("What does the fenced sample show?"), "fenced.md")
    assert "[check:" not in block(world.ask("What does the dotted service read?"), "dotted.md")
    assert "[check: auth-provider changed]" in block(world.ask("What does the quoted worker sign?"), "quoted.md")


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=0).isoformat()


def test_a_scheduled_replacement_counts_when_it_takes_effect(world):
    day, now = 86400, time.time()
    world.note("soon.md", "# Soon\n\nThe soon job runs nightly. depends: run-window\n", when=now - 60 * day)
    world.note("later.md", "# Later\n\nThe later job runs weekly. depends: far-window\n", when=now - 60 * day)
    world.compile()
    for key in ("run-window", "far-window"):
        ledger.decide(world.folder, key, f"{key} is nightly.", decided=iso(now - 120 * day))
    ledger.decide(world.folder, "run-window", "run-window is hourly.", decided=iso(now - 90 * day),
                  valid_from=iso(now - 30 * day))
    ledger.decide(world.folder, "far-window", "far-window is hourly.", decided=iso(now - 90 * day),
                  valid_from=iso(now + 30 * day))
    assert "[check: run-window changed]" in block(world.ask("When does the soon job run?"), "soon.md")
    assert "[check:" not in block(world.ask("When does the later job run?"), "later.md")


def test_forgetting_a_decision_that_had_already_expired_still_flags(world):
    world.note("expired.md", "# Expired\n\nThe expired cron purges caches. depends: cache-purge\n", when=MAR)
    world.compile()
    ledger.decide(world.folder, "cache-purge", "Purge caches daily.", decided=DEC_2025, valid_until=FEB)
    ledger.forget(world.folder, "cache-purge", when=APR)
    assert ledger.history(world.folder, "cache-purge")[0].retracted_at == APR
    assert "[check: cache-purge forgotten]" in block(world.ask("What does the expired cron purge?"), "expired.md")


def test_stamps_stay_inside_the_word_budget(world):
    keys = [f"key-{i:02d}" for i in range(20)]
    world.note("many.md", "---\ndepends: [" + ", ".join(keys) + "]\n---\n# Many\n\nThe many links widget syncs "
                          "the ledger.\n")
    world.note("other.md", "# Other\n\nThe many links widget also syncs the backup ledger.\n")
    world.compile()
    for key in keys:
        ledger.decide(world.folder, key, f"Value for {key}.", decided=FEB)
    answer = Server(world.store, local_unsigned=True).memory_ask("What does the many links widget sync?",
                                                                max_words=60)
    assert len(answer.split()) <= 60, answer
    assert "[check: key-00 changed]" in block(answer, "many.md")


@pytest.mark.parametrize("line", ["depends: key-a, key-b", "depends: [key-a, key-b]"])
def test_a_body_list_links_every_key(world, line):
    world.note("listed.md", f"# Listed\n\nThe listed relay forwards alerts. {line}\n")
    world.compile()
    ledger.decide(world.folder, "key-a", "Key A stays.", decided=DEC_2025)
    ledger.decide(world.folder, "key-b", "Key B stays.", decided=DEC_2025)
    assert "[check:" not in world.ask("What does the listed relay forward?")
    ledger.decide(world.folder, "key-b", "Key B moved.", decided=FEB)
    stamped = block(world.ask("What does the listed relay forward?"), "listed.md")
    assert "[check: key-b changed]" in stamped and "key-a" not in stamped.split('"')[-1]


LONG = "The rollout essays plan ships in waves " + " ".join(f"step{i}" for i in range(220)) + "."


def citable(answer, max_words):
    from coldmemory.citations import parse_citations

    assert len(answer.split()) <= max_words, len(answer.split())
    found = [c for c in parse_citations(answer) if c.ref.startswith("_ledger/private/rollout.md:")]
    assert found and found[0].quote.startswith("The rollout essays plan ships"), answer
    return answer


def test_one_oversized_stamped_decision_is_fitted_and_still_parses(world):
    ledger.decide(world.folder, "wave-size", "Waves are small.", decided=DEC_2025)
    ledger.decide(world.folder, "rollout", LONG, decided="2026-01-15T00:00:00+00:00", depends="wave-size")
    ledger.decide(world.folder, "wave-size", "Waves are large.", decided=FEB)
    world.note("filler.md", "# Filler\n\nUnrelated filler note.\n")
    world.compile()
    citable(world.ask("What is the rollout essays plan?"), 180)


def test_live_cards_and_a_stamped_decision_fit_without_flattening(world):
    import hashlib

    from coldmemory import live_cards
    from coldmemory.event_log import EventStore

    world.note("filler.md", "# Filler\n\nUnrelated filler note.\n")
    world.compile()
    events = EventStore(world.store)
    try:
        for n in range(6):
            text = f"Essays card {n} keeps the essays rollout plan moving with notes and owners."
            events.checkpoint(dict(fid="test"), [dict(eid=f"e{n}", fid="test", native_id=f"e{n}", revision="1", tier=0,
                                                      event_time="2026-12-07T12:00:00+00:00", kind="decision",
                                                      text=text, ref=dict(stream_id="essays"))],
                              [dict(sid=f"e{n}", eid=f"e{n}", source_path="owner.jsonl", byte_lo=0,
                                    byte_hi=len(text.encode()), line_lo=1, line_hi=1,
                                    sha256=hashlib.sha256(text.encode()).hexdigest())])
        live_cards.materialize_views(events, world.store / "_ledger/private/views")
    finally:
        events.close()
    ledger.decide(world.folder, "wave-size", "Waves are small.", decided=DEC_2025)
    ledger.decide(world.folder, "rollout", LONG, decided="2026-01-15T00:00:00+00:00", depends="wave-size")
    ledger.decide(world.folder, "wave-size", "Waves are large.", decided=FEB)
    answer = citable(world.ask("essays rollout plan"), 180)
    assert "Essays card" in answer
