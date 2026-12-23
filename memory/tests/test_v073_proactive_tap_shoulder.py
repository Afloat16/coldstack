import json
import re
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

import speed
import pytest

from coldmemory import cartridge_spec as spec
from coldmemory import hook_cmd, ledger, live_cards, owner_memory, watch_cmd, watch_socket
from coldmemory.ingest import Source
from coldmemory.push import tokens

DAY = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
HEADER = 'Related prior notes (ColdMemory):'
VERDICT = ('# Conflict judge test: verdict\n\n'
           'The tiny judge model raised false alarms when two rule notes clash. '
           'Raising the threshold cut the false alarms in half, and clashing pairs now go to the owner.\n')
FILLER = {
    'sourdough.md': '# Sourdough starter\n\nFeed the starter with rye flour every morning and keep it near the oven.\n',
    'bike.md': '# Bike repair\n\nTrue the rear wheel and replace the brake pads before the spring ride.\n',
    'garden.md': '# Garden plan\n\nPlant tomatoes and basil along the south fence after the last frost.\n',
    'taxes.md': '# Tax filing\n\nScan receipts into the shared folder and file the quarterly estimate in April.\n',
    'travel.md': '# Lisbon trip\n\nBook the tram tour and the fado dinner for the second evening.\n',
    'reading.md': '# Reading list\n\nFinish the history of navigation and the biography of a lighthouse keeper.\n',
    'aquarium.md': '# Aquarium\n\nChange a quarter of the water weekly and test the nitrate level.\n',
    'piano.md': '# Piano practice\n\nScales in contrary motion, then the slow movement of the sonata.\n',
    'running.md': '# Running log\n\nTempo run on the river path, easy miles on the hills after.\n',
}
RULES = {
    'always-use-top-level-threads': 'Always launch concurrent workstreams as top-level threads, NEVER nested delegates.',
    'principals-own-domain-workers': 'Principals own their domain; route new domain work to the principal first.',
    'dogfood-voice-always': 'Everything given to the owner to post MUST pass the voice checks first.',
    'x-no-links-in-first-post': 'NEVER put an external link in the first post of a thread.',
    'site-gate': 'No, I need to look at the website first.',
    'plain-english': 'in plain english no jargon please',
    'front-door': 'Having the best front door to the product matters right after products that work.',
    'no-heavy-cpu-on-build-host': 'Never run heavy CPU jobs on the orchestration host; use the big desktop.',
    'parallel-agents-never-queue': 'Never queue independent work behind a busy agent.',
    'semver-patch-bumps': 'Use small patch bumps and never rush toward v1.0.',
    'no-real-contacts-in-demos': 'Never use real contacts or clients in public demo screenshots.',
    'tables-not-cards': 'Benchmarks must render as sortable tables, never stacked cards.',
    'no-wrapper-cartridges': 'Never ship a cartridge that is only a prompt wrapper.',
    'keep-sidebar-clean': 'Archive finished worker threads as soon as they hand off.',
    'stranger-test': 'Everything we publish must just work out of the box.',
    'backup-first': 'Snapshot the database before any migration runs.',
    'quiet-hours': 'Send no pager alerts between midnight and six.',
    'budget-cap': 'Keep monthly cloud spend under fifty dollars.',
    'deploy-gate': 'Deploys wait until the owner reviews the diff.',
    'receipts': 'Write a receipt with the exact command after every verification run.',
    'one-idea-per-message': 'Give me one idea per message and lead with the answer.',
}
TALK = 'The conflict judge keeps raising false alarms when two rule notes clash; maybe the tiny judge needs a threshold.'
FOLLOW_UP = 'Okay how could we fix that'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv('COLD_ALLOWED_SCOPES', raising=False)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    root, notes = tmp_path / 'store', tmp_path / 'notes'
    (notes / 'essays').mkdir(parents=True)
    (notes / 'essays' / 'conflict-judge-verdict.md').write_text(VERDICT, encoding='utf-8')
    for name, text in FILLER.items():
        (notes / name).write_text(text, encoding='utf-8')
    folder = ledger.book(root, 'private')
    minutes = iter(range(10_000))

    def rules(chosen):
        for key, quote in chosen.items():
            ledger.decide(owner_memory.rules_folder(folder), key, quote, source='owner', author='owner',
                          decided=(DAY + timedelta(minutes=next(minutes))).isoformat())
        watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / 'absent.sqlite', roots=()), 0)

    def hook(prompt, session='one', event_name='UserPromptSubmit', max_tokens=480, **extra):
        parsed = hook_cmd._fast_parse_exec_args(['--store', str(root), '--format', 'codex', '--local-unsigned',
                                                 '--max-tokens', str(max_tokens)])
        parsed.packet_tokens, parsed.explicit_deadline = None, False
        event = dict(hook_event_name=event_name, prompt=prompt, session_id=session, **extra)
        return hook_cmd._execute_hook(parsed, json.dumps(event))[1]

    spec.compile_bundle(root, 'notes', [Source('obsidian', 'vault', str(notes))], 'private')
    return dict(root=root, notes=notes, folder=folder, rules=rules, hook=hook, tmp=tmp_path)


def whisper_of(packet):
    lines = packet.splitlines()
    if HEADER not in lines:
        return []
    start = lines.index(HEADER)
    return lines[start:start + 1 + sum(1 for line in lines[start + 1:start + 3] if line.startswith('- '))]


def inline_rules(packet):
    return {line for line in packet.splitlines() if re.match(r'- [a-z0-9-]+(?::\d+)?: ', line)}


def test_short_follow_up_after_talk_names_the_matching_prior_note(store):
    store['rules']({'plain-english': RULES['plain-english']})
    store['hook'](TALK)
    packet = store['hook'](FOLLOW_UP)
    shown = whisper_of(packet)
    assert shown and len(shown) <= 3, packet
    assert 'conflict-judge-verdict.md:1]' in shown[1] and 'Conflict judge test: verdict' in shown[1], packet
    assert not any(name.removesuffix('.md') in '\n'.join(shown) for name in FILLER), packet
    assert tokens('\n'.join(shown)) <= 100, shown


def test_last_assistant_reply_in_the_transcript_counts_as_recent_talk(store):
    store['rules']({'plain-english': RULES['plain-english']})
    transcript = store['tmp'] / 'transcript.jsonl'
    rows = [{'type': 'user', 'message': {'role': 'user', 'content': 'what went wrong overnight'}},
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': TALK}]}}]
    transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    packet = store['hook'](FOLLOW_UP, session='fresh', transcript_path=str(transcript))
    assert 'conflict-judge-verdict.md:1]' in '\n'.join(whisper_of(packet)), packet
    assert not whisper_of(store['hook'](FOLLOW_UP, session='other')), 'no recent talk, nothing to match'


def test_routine_commands_stay_quiet_even_right_after_a_matching_talk(store):
    store['rules']({'plain-english': RULES['plain-english']})
    store['hook'](TALK)
    assert whisper_of(store['hook'](FOLLOW_UP)), 'the follow-up itself must whisper'
    for prompt in ('run the tests', 'merge PR #105', 'git status', 'looks good', 'ok', 'thanks', 'push it',
                   'yes go ahead'):
        store['hook'](TALK)
        packet = store['hook'](prompt)
        assert HEADER not in packet, (prompt, packet)


def check_packet(packet, budget):
    assert all(quote in packet for quote in RULES.values()), packet
    context = [line for line in packet.splitlines() if not line.startswith('Owner rules') and line not in inline_rules(packet)]
    assert tokens('\n'.join(context)) <= budget


def test_whisper_preserves_rules_and_skips_post_compact(store):
    store['rules'](RULES)
    quiet = store['hook']('what is for lunch', session='quiet')
    check_packet(quiet, 480)
    assert HEADER not in quiet, quiet
    store['hook'](TALK, session='loud')
    loud = store['hook'](FOLLOW_UP, session='loud')
    assert whisper_of(loud), loud
    check_packet(loud, 480)
    hard = {line for line in inline_rules(quiet) if live_cards.shouted(line)}
    assert len(hard) >= 3 and hard <= inline_rules(loud) <= inline_rules(quiet), (quiet, loud)
    more = re.search(r'\+(\d+) more', loud)
    shown = sum(bool(re.search(rf'(?<![\w/-]){re.escape(name)}(?![\w-])', loud)) for name in RULES)
    assert shown + (int(more[1]) if more else 0) == len(RULES), loud
    compact = store['hook']('', session='loud', event_name='PostCompact', max_tokens=150)
    check_packet(compact, 150)
    assert HEADER not in compact, compact
    store['hook'](TALK, session='small')
    small = store['hook'](FOLLOW_UP, session='small', max_tokens=150)
    check_packet(small, 150)
    assert HEADER not in small, small


def test_edited_or_deleted_note_stops_showing_on_the_very_next_turn(store):
    store['rules']({'plain-english': RULES['plain-english']})
    verdict = store['notes'] / 'essays' / 'conflict-judge-verdict.md'
    store['hook'](TALK)
    assert 'conflict-judge-verdict.md' in '\n'.join(whisper_of(store['hook'](FOLLOW_UP))), 'whispers before the edit'
    verdict.write_text('# Conflict judge test: verdict\n\nWithdrawn.\n', encoding='utf-8')
    store['hook'](TALK)
    assert HEADER not in store['hook'](FOLLOW_UP), 'an edited note must not be quoted from its old text'
    verdict.write_text(VERDICT, encoding='utf-8')
    store['hook'](TALK)
    assert 'conflict-judge-verdict.md' in '\n'.join(whisper_of(store['hook'](FOLLOW_UP))), 'restored note shows again'
    verdict.unlink()
    store['hook'](TALK)
    packet = store['hook'](FOLLOW_UP)
    assert HEADER not in packet and 'conflict-judge-verdict' not in packet, packet


def test_secrets_are_scrubbed_and_unbundled_notes_never_show(store):
    store['rules']({'plain-english': RULES['plain-english']})
    secret = 'ghp_' + ('Ab12' * 9)
    (store['notes'] / 'essays' / 'conflict-judge-verdict.md').write_text(
        VERDICT.replace('verdict\n', f'verdict {secret}\n', 1), encoding='utf-8')
    hidden = store['tmp'] / 'elsewhere'
    hidden.mkdir()
    (hidden / 'private-judge.md').write_text('# Private judge diary\n\n' + VERDICT * 3, encoding='utf-8')
    store['hook'](TALK)
    packet = store['hook'](FOLLOW_UP)
    shown = '\n'.join(whisper_of(packet))
    assert 'conflict-judge-verdict.md' in shown, packet
    assert secret not in packet and 'Ab12Ab12' not in packet, packet
    assert 'Private judge diary' not in packet and 'private-judge' not in packet, packet


def test_warm_watcher_whispers_from_client_context_and_stays_fast(store):
    store['rules'](RULES)
    watcher = watch_socket.WatchSocket(str(store['root']))
    assert watcher.whisper(FOLLOW_UP, TALK), 'warm-up whisper must find the matching note'
    argv = ['--store', str(store['root']), '--format', 'codex', '--local-unsigned', '--max-tokens', '480']
    event = dict(hook_event_name='UserPromptSubmit', prompt=FOLLOW_UP, session_id='warm', context=[TALK])
    timings, outputs = [], []
    for _ in range(21):
        started = time.process_time()
        output = watcher.raw_hook(argv, json.dumps(event).encode())
        timings.append((time.process_time() - started) * 1000)
        outputs.append(output and output[0])
    packet = json.loads(outputs[-1])['hookSpecificOutput']['additionalContext'] if outputs[-1] else ''
    assert 'conflict-judge-verdict.md:1]' in '\n'.join(whisper_of(packet)), packet
    check_packet(packet, 480)
    print(f'\nwarm hook with whisper: first={timings[0]:.1f} ms p50={statistics.median(timings[1:]):.2f} ms')
    speed.record('warm hook with whisper p50', statistics.median(timings[1:]))


def test_slow_whisper_is_waited_for_a_stuck_one_is_reported_and_suppressed_turns_skip_it(store):
    from coldmemory import card_router, limits
    store['rules']({'plain-english': RULES['plain-english']})
    watcher = watch_socket.WatchSocket(str(store['root']))
    release = threading.Event()
    watcher.whisper = lambda prompt, context: time.sleep(0.15) or HEADER + '\n- slow note'
    watcher.start()
    try:
        req = dict(prompt=FOLLOW_UP, context=TALK, turn_kind='turn', max_tokens=480)
        slow = watch_socket.query_watch_socket(str(store['root']), req, timeout_ms=20000)
        watcher.whisper = lambda prompt, context: release.wait(60) and ''
        stuck = watch_socket.query_watch_socket(str(store['root']), dict(req, deadline_ms=2000), timeout_ms=20000)
    finally:
        release.set()
        watcher.close()
    assert slow and 'plain-english' in slow and '- slow note' in slow and limits.NOTICE not in slow, slow
    assert stuck and 'plain-english' in stuck and HEADER not in stuck and stuck.startswith(limits.NOTICE), stuck

    stub = object.__new__(watch_socket.WatchSocket)
    stub.refresh = card_router.empty_snapshot
    stub.archive = lambda: None
    stub.missed_hunts = lambda: None
    stub_calls = []
    stub.whisper = lambda prompt, context: (stub_calls.append(prompt) or time.sleep(0.15) or '')
    for suppressed in (
        dict(prompt=FOLLOW_UP, context=TALK, turn_kind='turn', max_tokens=480, clean_slate=True),
        dict(prompt='/clean-slate ' + FOLLOW_UP, context=TALK, turn_kind='turn', max_tokens=480),
        dict(prompt=FOLLOW_UP, context=TALK, turn_kind='turn', max_tokens=150),
    ):
        stub.route(dict(suppressed))
    assert stub_calls == [], stub_calls

    packet = stub.route(dict(prompt=FOLLOW_UP, context=TALK, turn_kind='turn', max_tokens=480, deadline_ms=1))
    assert packet == limits.NOTICE
