import json
import os
import re
import statistics
import time
from datetime import datetime, timedelta, timezone

import speed
import pytest

from coldmemory import card_router, hook_cmd, ledger, owner_memory, watch_cmd, watch_socket
from coldmemory import cartridge_spec as spec
from coldmemory.ingest import Source
from coldmemory.push import tokens

HEADER = 'Related prior notes (ColdMemory):'
SAID = 'You said before (turns.jsonl):'
DAY = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
TOPIC = "let's polish the website UI"
FRONT_DOOR = ('The website front door comes right after products that work; keep the homepage UI calm, short and '
              'simple.')
UNRELATED = {
    'always-use-top-level-threads': 'ALWAYS launch concurrent workstreams as top-level threads, NEVER nested delegates.',
    'dogfood-voice-always': 'Everything handed over for posting MUST pass the voice checks first.',
    'x-no-links-in-first-post': 'NEVER put an external link in the opening post of a thread.',
    'plain-english-no-jargon': 'ALWAYS talk in plain everyday English with no jargon or hashes.',
    'no-local-only-marketing': 'NEVER market the products around a local-only positioning.',
    'quota-build-workers': 'ALWAYS launch future workers on the default builder model at medium effort.',
    'number-one-keep-simple': 'Keep it simple: the cheapest complete fix wins every time.',
    'ban-old-model-two-rounds': 'NEVER use the banned model; cap reviews at two rounds.',
    'parallel-agents-never-queue': 'NEVER queue independent work behind a busy agent.',
    'no-bragging-dashes': 'NEVER brag about having zero dashes in prose.',
    'principals-ship-autonomously': 'Principals ship their own domain work without waiting for a nod.',
    'cartridges-just-work': 'Cartridges MUST just work out of the box for strangers.',
    'ambassador-cool-projects': 'The ambassador role is settled; spend the time on cool projects instead.',
    'no-wrapper-cartridges': 'NEVER ship a cartridge that is only a prompt wrapper.',
    'benchmark-tables': 'Benchmarks MUST render as sortable tables, never stacked tiles.',
    'quiet-hours': 'Send no pager alerts between midnight and six in the morning.',
    'budget-cap': 'Keep the monthly cloud spend under fifty dollars.',
    'backup-first': 'Snapshot the database before any migration runs.',
    'deploy-gate': 'Deploys wait until the owner reviews the diff.',
    'green-checks': 'Merge with green checks on the latest commit.',
    'receipts': 'Write a receipt with the exact command after every verification run.',
    'one-idea-per-message': 'Give me one idea per message and lead with the answer.',
}
PRINCIPLES = ('# ColdStack front door principles\n\n'
              'The website UI must explain the product in two seconds.\n'
              'Keep the homepage hero short and the website UI calm, with one clear button.\n')
FILLER = {
    'sourdough.md': '# Sourdough starter\n\nFeed the starter with rye flour every morning and keep it near the oven.\n',
    'bike.md': '# Bike repair\n\nTrue the rear wheel and replace the brake pads before the spring ride.\n',
    'garden.md': '# Garden plan\n\nPlant tomatoes and basil along the south fence after the last frost.\n',
    'taxes.md': '# Tax filing\n\nScan receipts into the shared folder and file the quarterly estimate in April.\n',
    'travel.md': '# Lisbon trip\n\nBook the tram tour and the fado dinner for the second evening.\n',
    'piano.md': '# Piano practice\n\nScales in contrary motion, then the slow movement of the sonata.\n',
}
PAST_UI = 'The website UI feels cluttered to me, the homepage hero needs fewer words and one button.'
PAST_OTHER = 'Book the dentist for next Tuesday afternoon please.'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv('COLD_ALLOWED_SCOPES', raising=False)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    root, notes = tmp_path / 'store', tmp_path / 'notes'
    (notes / 'orch-scope').mkdir(parents=True)
    note = notes / 'orch-scope' / 'COLDSTACK-FRONT-DOOR-PRINCIPLES.md'
    note.write_text(PRINCIPLES, encoding='utf-8')
    for name, text in FILLER.items():
        (notes / name).write_text(text, encoding='utf-8')
    folder = ledger.book(root, 'private')
    minutes = iter(range(10_000))

    def decide(key, quote):
        ledger.decide(owner_memory.rules_folder(folder), key, quote, source='owner', author='owner',
                      decided=(DAY + timedelta(minutes=next(minutes))).isoformat())

    decide('coldstack-front-door-priority', FRONT_DOOR)
    for key, quote in UNRELATED.items():
        decide(key, quote)
    watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / 'absent.sqlite', roots=()), 0)
    ledger.remember_turn(folder, PAST_OTHER, when='2026-12-09T14:00:00+00:00')
    ledger.remember_turn(folder, PAST_UI, when='2026-12-09T15:04:00+00:00')

    def hook(prompt, session='one', event_name='UserPromptSubmit', max_tokens=480, **extra):
        parsed = hook_cmd._fast_parse_exec_args(['--store', str(root), '--format', 'codex', '--local-unsigned',
                                                 '--max-tokens', str(max_tokens)])
        parsed.packet_tokens, parsed.explicit_deadline = None, False
        event = dict(hook_event_name=event_name, prompt=prompt, session_id=session, **extra)
        return hook_cmd._execute_hook(parsed, json.dumps(event))[1]

    def topic_turn(session):
        hook('what is for lunch', session=session)
        return hook(TOPIC, session=session)

    spec.compile_bundle(root, 'notes', [Source('obsidian', 'vault', str(notes))], 'private')
    return dict(root=root, notes=notes, note=note, folder=folder, hook=hook, topic_turn=topic_turn, tmp=tmp_path)


def front_door_line(packet):
    return next((line for line in packet.splitlines() if line.startswith('- coldstack-front-door-priority: ')), None)


def excerpt_matches_disk(packet, note):
    found = re.search(r'COLDSTACK-FRONT-DOOR-PRINCIPLES\.md:\d+\]\n  line (\d+): "(.*)"', packet)
    if not found:
        return False
    disk = note.read_text(encoding='utf-8').splitlines()[int(found[1]) - 1]
    return found[2].rstrip('.') and disk.startswith(found[2].removesuffix('...'))


def check_packet(packet, budget):
    for quote in [FRONT_DOOR, *UNRELATED.values()]:
        assert quote in packet, packet
    context = [line for line in packet.splitlines() if not line.startswith('Owner rules')
               and not any(line.endswith(quote) for quote in [FRONT_DOOR, *UNRELATED.values()])]
    assert tokens('\n'.join(context)) <= budget


def test_topic_turn_lifts_buried_rule_and_shows_note_and_past_talk(store):
    quiet = store['hook']('what is for lunch', session='quiet')
    assert front_door_line(quiet), quiet
    packet = store['topic_turn']('ui')
    check_packet(packet, 480)
    assert front_door_line(packet), packet
    assert 'COLDSTACK-FRONT-DOOR-PRINCIPLES.md:1]' in packet, packet
    assert excerpt_matches_disk(packet, store['note']), packet
    assert SAID in packet and '- [2026-12-09 15:04] "The website UI feels cluttered' in packet, packet
    assert 'dentist' not in packet and TOPIC not in packet.split(SAID)[1], packet
    # Same invariant when the whisper uses a shorter relative path (>120-char absolute path on disk).
    snapshot = card_router.load_views(store['folder'] / 'views')
    short_whisper = (f'{HEADER}\n- ColdStack Front Door Principles [orch-scope/COLDSTACK-FRONT-DOOR-PRINCIPLES.md:1]\n'
                     '  line 3: "Keep the website UI dead simple."\n'
                     f'{SAID}\n- [2026-12-09 15:04] "The website UI feels cluttered right now."')
    short_packet = card_router.route_snapshot(snapshot, TOPIC, turn_kind='turn', max_tokens=480, whisper=short_whisper)
    assert front_door_line(short_packet) and short_whisper in short_packet
    check_packet(short_packet, 480)


def test_first_turn_and_post_compact_keep_standing_rules_and_budgets(store):
    first = store['hook'](TOPIC, session='fresh')
    check_packet(first, 480)
    hard = [line for line in first.splitlines() if line.startswith('- ') and re.search(r'\b(?:NEVER|ALWAYS|MUST)\b', line)]
    assert len(hard) >= 3, first
    compact = store['hook']('', session='fresh', event_name='PostCompact', max_tokens=150)
    check_packet(compact, 150)
    assert HEADER not in compact and SAID not in compact, compact
    small = store['hook'](TOPIC, session='fresh', max_tokens=150)
    check_packet(small, 150)
    assert HEADER not in small and SAID not in small, small


def test_routine_commands_stay_quiet(store):
    store['topic_turn']('routine')
    for prompt in ('git status', 'ok', 'thanks', 'run the tests'):
        packet = store['hook'](prompt, session='routine')
        assert HEADER not in packet and SAID not in packet, (prompt, packet)


def test_edits_and_deletes_take_effect_on_the_next_turn(store):
    store['note'].write_text(PRINCIPLES.replace('one clear button', 'two big buttons'), encoding='utf-8')
    packet = store['topic_turn']('edit')
    assert 'one clear button' not in packet and excerpt_matches_disk(packet, store['note']), packet
    store['note'].unlink()
    assert 'COLDSTACK-FRONT-DOOR' not in store['hook'](TOPIC, session='edit')
    rule = store['folder'] / 'rules' / 'coldstack-front-door-priority.md'
    lines = rule.read_text(encoding='utf-8').splitlines(keepends=True)
    lines[6] = 'Withdrawn.\n'
    rule.write_text(''.join(lines), encoding='utf-8')
    packet = store['hook'](TOPIC, session='edit')
    assert front_door_line(packet) is None and 'calm, short' not in packet, packet


def test_secrets_in_past_talk_are_scrubbed(store):
    secret = 'ghp_' + 'Ab12' * 9
    turns = store['folder'] / 'turns.jsonl'
    with turns.open('a', encoding='utf-8') as out:
        out.write(json.dumps(dict(when='2026-12-09T16:00:00+00:00', source='',
                                  quote=f'website UI deploy key {secret} for the homepage')) + '\n')
    packet = store['topic_turn']('secret')
    assert '[2026-12-09 16:00]' in packet and secret not in packet and 'Ab12Ab12' not in packet, packet


def test_turns_file_with_loose_mode_is_ignored(store):
    os.chmod(store['folder'] / 'turns.jsonl', 0o644)
    packet = store['topic_turn']('loose')
    assert SAID not in packet and 'COLDSTACK-FRONT-DOOR-PRINCIPLES.md:1]' in packet, packet


def test_empty_l2_shell_is_skipped_when_topic_memory_exists(tmp_path):
    now = '2026-12-10T12:00:00+00:00'
    card = dict(sid='coldstack-orchestrator', name='coldstack-orchestrator', corpus='owner', source_max_ts=now,
                updated_at=now, state='active', slot_a=[], slot_b=[], slot_c=[], spans=[], links=[],
                milestone_counts={}, search_terms=['website', 'ui'])
    views = tmp_path / 'views'
    views.mkdir()
    (views / 'streams.json').write_text(json.dumps({card['sid']: card}))
    (views / 'alias.json').write_text('{}')
    (views / 'owner-card-global.txt').write_text('')
    snapshot = card_router.load_views(views)
    prompt = 'what did we change on the website ui today'
    clock = datetime(2026, 12, 10, 13, tzinfo=timezone.utc)
    shell = card_router.route_snapshot(snapshot, prompt, now=clock, tz_name='UTC')
    assert 'coldstack-orchestrator (' in shell, 'without topic memory the card still shows'
    whisper = f'{HEADER}\n- Front door [/notes/x.md:1]'
    packet = card_router.route_snapshot(snapshot, prompt, now=clock, tz_name='UTC', whisper=whisper)
    assert 'coldstack-orchestrator (' not in packet and 'outcomes in window' not in packet and HEADER in packet, packet


def test_warm_watcher_stays_fast_and_shows_topic_memory(store):
    watcher = watch_socket.WatchSocket(str(store['root']))
    assert watcher.whisper(TOPIC, ''), 'warm-up whisper finds the note from the prompt alone'
    argv = ['--store', str(store['root']), '--format', 'codex', '--local-unsigned', '--max-tokens', '480']
    store['hook']('what is for lunch', session='warm')
    event = dict(hook_event_name='UserPromptSubmit', prompt=TOPIC, session_id='warm')
    timings, outputs = [], []
    for _ in range(21):
        started = time.process_time()
        output = watcher.raw_hook(argv, json.dumps(event).encode())
        timings.append((time.process_time() - started) * 1000)
        outputs.append(output and output[0])
    packet = json.loads(outputs[-1])['hookSpecificOutput']['additionalContext'] if outputs[-1] else ''
    assert front_door_line(packet) and 'COLDSTACK-FRONT-DOOR-PRINCIPLES.md:1]' in packet, packet
    check_packet(packet, 480)
    speed.record('warm hook p50', statistics.median(timings[1:]))
    watcher.start()
    try:
        started = time.process_time()
        sent = watch_socket.query_watch_socket(str(store['root']), dict(prompt=TOPIC, context='', turn_kind='turn',
                                                                         max_tokens=480), timeout_ms=1000.0)
        elapsed_ms = (time.process_time() - started) * 1000
    finally:
        watcher.close()
    check_packet(sent, 480)
    assert sent is not None
    speed.record('socket answer', elapsed_ms)


def test_rule_missing_from_the_owner_card_is_loaded_from_the_all_rules_view_and_lifted(store):
    from coldmemory import live_cards
    views = store['folder'] / 'views'
    assert not (views / live_cards.OWNER_CARD).exists()
    card = views / 'owner-card-global.txt'
    lines = [line for line in card.read_text(encoding='utf-8').splitlines()
             if not line.startswith('- coldstack-front-door-priority')]
    more = live_cards.OWNER_MORE
    card.write_text('\n'.join(lines + [more + '+1 more']) + '\n', encoding='utf-8')
    assert 'coldstack-front-door-priority' not in card.read_text(encoding='utf-8')
    snapshot = card_router.load_views(views)
    assert any(entry['item'] == 'coldstack-front-door-priority' for entry in snapshot['owner_all']), snapshot['owner_all']
    lifted = card_router.route_snapshot(snapshot, TOPIC, max_tokens=480)
    assert lifted.splitlines()[1] == f'- coldstack-front-door-priority: {FRONT_DOOR}', lifted
    check_packet(lifted, 480)
    assert 'verified' in lifted, lifted
    check_packet(card_router.route_snapshot(snapshot, 'what is for lunch', max_tokens=480), 480)


def test_shouted_rules_and_a_short_whisper_both_stay_when_they_fit(tmp_path):
    from coldmemory import live_cards
    views = tmp_path / 'views'
    views.mkdir()
    rules = [f'- rule-{name}: Every {name} change MUST be reviewed by two people, logged in the {name} journal, '
             f'tested on the staging box first, and announced in the {name} channel before it ships to anyone.'
             for name in ('billing', 'payroll', 'shipping', 'refunds')]
    (views / 'owner-card-global.txt').write_text('\n'.join([live_cards.OWNER_INDEX, *rules]) + '\n', encoding='utf-8')
    snapshot = card_router.load_views(views)
    whisper = f'{HEADER}\n- Parser notes [/notes/parser.md:1]'
    assert tokens('\n'.join([live_cards.OWNER_INDEX, *rules])) > 480 - 30 - card_router.TOPIC_ROOM
    packet = card_router.route_snapshot(snapshot, 'how should the tokenizer treat quotes', max_tokens=480,
                                        whisper=whisper)
    assert all(rule in packet for rule in rules) and whisper in packet, packet
    assert tokens(packet) <= 480, packet
