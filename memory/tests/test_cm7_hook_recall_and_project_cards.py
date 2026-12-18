"""Antigravity and T3 hooks deliver recalled project facts beside the owner rules, from cards named after projects."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coldmemory import __main__, card_router, event_log, ledger, live_cards, owner_memory, watch_cmd
from coldmemory.event_log import EventStore
from coldmemory.push import tokens
from coldmemory.watch_socket import WatchSocket

FAST_HOOK = str(Path(__main__.__file__).with_name('fast_hook.py'))
NOW = datetime.now(timezone.utc).replace(microsecond=0)
ROOTS = {
    'mcp:11111111-1111-4111-8111-111111111111': '/home/owner/projects/ColdStack',
    'mcp:22222222-2222-4222-8222-222222222222': '/home/owner/projects/soundkit-private',
    'mcp:33333333-3333-4333-8333-333333333333': '/home/owner/projects/coldstack-docs',
    'mcp:44444444-4444-4444-8444-444444444444': '/home/owner/projects/Keycheck/.worktrees/live-main',
    'mcp:55555555-5555-4555-8555-555555555555': '/home/owner/projects',
    'mcp:66666666-6666-4666-8666-666666666666': '/home/owner/projects/cold-cartridges',
}
STACK, VOICE, SITE, PASS, LOOSE, CARTRIDGES = ROOTS
SPEEDUP = 'Mutation checks now run from a target map, so the SoundKit suite finishes in 110 seconds.'
HARNESS = 'Vendor Console client approval link is merged and all 51 cartridges pass the harness gate.'
SITE_FACT = 'The release folder builds self-contained and the pricing page waits on new screenshots.'
RULES = {f'standing-rule-number-{n:02d}': f'NEVER let gate{n:02d} skip receipt{n:02d} when builder{n:02d} hands step{n:02d} '
                                         f'to checker{n:02d} and archive{n:02d} is open.' for n in range(35)}


def t3(store, text, title, project, *, thread, minutes=0):
    meta = dict(role='assistant', finalized=True, threadId=thread, thread_title=title, projectId=project)
    when = (NOW - timedelta(minutes=minutes)).isoformat()
    events, spans, edges, _ = event_log._records('t3feed', 'm-' + thread, '1', text, 't3', meta,
                                                 'statev2#m-' + thread, when, 'claudeAgent')
    assert events, text
    store.checkpoint(dict(fid='t3feed'), events, spans, edges)


@pytest.fixture
def world(tmp_path):
    with tempfile.TemporaryDirectory(prefix='c', dir=tmp_path.parent.parent, ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        folder = ledger.book(root, 'private')
        for n, (key, quote) in enumerate(RULES.items()):
            ledger.decide(owner_memory.rules_folder(folder), key, quote, source='owner', author='owner',
                          decided=(NOW - timedelta(days=2, minutes=n)).isoformat())
        database = tmp_path / 'statev2.sqlite'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT, deleted_at TEXT)')
            db.executemany('INSERT INTO projection_projects VALUES (?,?,NULL)', ROOTS.items())
        db.close()
        store = EventStore(root)
        t3(store, SPEEDUP, '[OPUS 5.5 MED] SoundKit CI Speedup', VOICE, thread='voice', minutes=30)
        t3(store, HARNESS, '[ASTRA 6.3 MED] Vendor Console', STACK, thread='harness', minutes=20)
        t3(store, SITE_FACT, '[OPUS 5.5 MED] coldstack-docs Prep: Self-Contained release/', SITE, thread='site', minutes=10)

        def sync():
            watch_cmd._live_views_pass(dict(folder=folder, db=database, roots=()), 0)

        def hook(payload, fmt='antigravity'):
            done = subprocess.run([sys.executable, '-I', '-S', FAST_HOOK, '--store', str(root), '--scope', 'private',
                                   '--local-unsigned', '--format', fmt, '--max-tokens', '480'],
                                  input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=60,
                                  env=dict(os.environ, XDG_STATE_HOME=str(tmp_path / 'state'), COLDMEMORY_NO_USAGE_LOG='1',
                                           COLDMEMORY_COLD_HOOK_DEADLINE_MS='1000'))
            out = json.loads(done.stdout or '{}')
            if fmt != 'antigravity':
                return out.get('hookSpecificOutput', {}).get('additionalContext', '')
            assert set(out) <= {'injectSteps'}
            return out['injectSteps'][0]['systemMessage']['systemMessage'] if out else ''

        sync()
        try:
            yield dict(root=root, folder=folder, views=folder / 'views', store=store, sync=sync, hook=hook)
        finally:
            store.close()


def antigravity(event, cwd, **fields):
    """The common fields Antigravity's hooks.md documents for every event, plus the event's own."""
    return dict(conversationId='ec33ebf9-0cba-4100-8142-c61503f6c587', workspacePaths=[cwd], cwd=cwd, modelName='auto',
                transcriptPath=cwd + '/transcript.jsonl', artifactDirectoryPath=cwd + '/artifacts', hookEventName=event, **fields)


def turn(prompt, steps, cwd=ROOTS[STACK], number=0):
    return antigravity('PreInvocation', cwd, invocationNum=number, initialNumSteps=steps, lastUserInput=prompt)


def receipt(packet):
    found = re.search(r'L0:(\d+) rules \| L1:(\d+) streams \| L2:(\d+) cards', packet.splitlines()[-1])
    assert found, packet
    return tuple(map(int, found.groups()))


def assert_rules_and_budget(packet, cap, extra=()):
    lines = packet.splitlines()
    for quote in (*RULES.values(), *extra):
        matches = [line for line in lines if line.startswith('- ') and quote in line]
        assert len(matches) == 1, packet
        lines.remove(matches[0])
    assert tokens('\n'.join(lines)) <= cap, packet


def assert_recalled(packet, fact):
    rules, _, cards = receipt(packet)
    assert cards > 0 and fact in packet, packet
    assert rules == len(RULES), packet
    assert_rules_and_budget(packet, 480)


@pytest.mark.parametrize('warm', [False, True])
def test_antigravity_session_gets_project_facts_beside_thirty_five_owner_rules(world, warm):
    socket = WatchSocket(world['root']).start() if warm else None
    try:
        world['hook'](antigravity('SessionStart', ROOTS[STACK]))
        assert_recalled(world['hook'](turn('What is the status of the soundkit mutation checks?', 4)), SPEEDUP)
        assert world['hook'](turn('What is the status of the soundkit mutation checks?', 6, number=1)) == ''
        assert_recalled(world['hook'](turn('Is the vendor console approval link merged?', 12)), HARNESS)
        assert_recalled(world['hook'](turn('And the soundkit mutation checks again?', 90)), SPEEDUP)
    finally:
        if socket:
            socket.close()


def test_antigravity_still_recalls_while_the_views_lag_behind_a_new_rule(world):
    fresh = 'ALWAYS answer with the receipt path first.'
    time.sleep(.02)
    ledger.decide(owner_memory.rules_folder(world['folder']), 'receipt-path-first', fresh, source='owner', author='owner')
    packet = world['hook'](turn('What is the status of the soundkit mutation checks?', 4))
    assert SPEEDUP in packet and receipt(packet)[2] > 0, packet
    assert_rules_and_budget(packet, 480, [fresh])


@pytest.mark.parametrize('event', ['SessionStart', 'UserPromptSubmit'])
def test_lagging_views_keep_new_ledger_decision_beside_all_rules(world, event):
    ledger.decide(world['folder'], 'retry-policy', 'Retry failed deliveries twice.', source='owner')
    os.utime(world['views'] / 'streams.json', (1, 1))
    packet = world['hook'](dict(hook_event_name=event, session_id='fresh',
                                prompt='Which retry policy applies?'), fmt='claude')
    assert_rules_and_budget(packet, 480)
    assert 'Retry failed deliveries twice.' in packet, packet


def test_compaction_restores_the_state_of_the_project_in_use(world):
    for cwd in (ROOTS[VOICE], '/home/owner/.t3/worktrees/soundkit-private/fix-something-1234'):
        packet = world['hook'](dict(hook_event_name='SessionStart', source='compact', session_id='s', cwd=cwd), fmt='claude')
        assert 'Mutation checks now run' in packet and receipt(packet)[2] == 1 and receipt(packet)[0] > 0, packet
        assert_rules_and_budget(packet, 150)


def test_compaction_shortens_long_milestone_without_losing_rules_or_citation(world):
    snapshot = card_router.load_views(world['views'])
    milestone = snapshot['streams']['soundkit']['slot_c'][0]
    milestone['quote'] = ('Mutation checks now run in parallel. ' * 14)[:480]
    packet = card_router.route_snapshot(snapshot, 'soundkit mutation checks', cwd=ROOTS[VOICE],
                                        turn_kind='post_compact', max_tokens=150, deadline_ms=1000)
    assert 'Mutation checks now run in parallel' in packet and '... [t3:voice]' in packet, packet
    assert receipt(packet)[0] == len(RULES)
    assert_rules_and_budget(packet, 150)


def test_unused_card_room_goes_back_to_the_owner_rules(world):
    snapshot = card_router.load_views(world['views'])
    plain = card_router.route_snapshot(snapshot, 'zebra', now=NOW)
    recalled = card_router.route_snapshot(snapshot, 'soundkit mutation checks', now=NOW)
    assert receipt(plain)[2] == 0 and tokens(plain) > 400
    assert receipt(recalled)[2] > 0 and tokens(recalled) > 400


def test_threads_group_under_real_projects(world):
    store = world['store']
    for n, (title, project) in enumerate({
        '[OPUS 5.5] W16-T106: Build Brand Refresh Playbook Pack': STACK,
        'fable-w11-t77 golden health suite': STACK,
        'Confirm PR 292 test server fix': STACK,
        'Review PR 292 startup speed fix': STACK,
        'New thread': STACK,
        '[FABLE 5.2 HIGH] ColdCartridge: Grade the sales pack': STACK,
        '[ASTRA 6.3] coldstack.dev: Update the beta page': SITE,
        'Rotate the vault screens': PASS,
        '[NEON 4] SoundKit Orchestrator 12.15': LOOSE,
        'Review PR 12 wording': LOOSE,
    }.items()):
        t3(store, f'Finished piece number {n} of the planned work.', title, project, thread=f'extra-{n}', minutes=n)
    world['sync']()
    streams = json.loads((world['views'] / 'streams.json').read_text())
    assert set(streams) == {'soundkit', 'coldstack', 'coldstack-docs', 'cold-cartridges', 'keycheck', 'general', 'decisions:global'}
    assert len(streams['soundkit']['slot_c']) == 2 and len(streams['coldstack']['slot_c']) == 6
    assert 'soundkit' in (world['views'] / 'world-map.txt').read_text().splitlines()


def test_a_product_named_by_several_threads_gets_its_own_card(world):
    for n, title in enumerate(('[FABLE 5.2 MED] Vendor Console v5: Exact Skin', '[OPUS 5.5] Vendor Console R2 Fix #6: Retrieval')):
        t3(world['store'], f'Harness piece number {n} is finished and merged.', title, STACK, thread=f'harness-{n}', minutes=n)
    world['sync']()
    streams = json.loads((world['views'] / 'streams.json').read_text())
    assert len(streams['vendor-console']['slot_c']) == 3 and 'coldstack' not in streams


def test_titles_name_the_project_without_t3_metadata():
    def sid(title):
        return live_cards._stream(dict(ref=dict(thread_title=title), text='x', project_id='', actor_id='', native_locator=''))[0]
    assert sid('[OPUS 5.5 MED] SoundKit CI Speedup') == 'soundkit'
    assert sid('[ASTRA 6.3 MED] Vendor Console') == 'vendor-console'
    assert sid('opus-w16-t106') == sid('Confirm PR 292 test server fix') == 'general'
    assert sid('[keycheck] Rotate keys') == 'keycheck-rotate-keys'


def test_a_fully_named_project_outranks_one_that_shares_a_word(world):
    for n in range(6):
        t3(world['store'], f'SoundKit landing page piece number {n} about CI speedup checks is finished.', f'Landing page {n}',
           'mcp:77777777-7777-4777-8777-777777777777', thread=f'landing-{n}')
    roots = {**ROOTS, 'mcp:77777777-7777-4777-8777-777777777777': '/home/owner/projects/soundkit-site'}
    live_cards.materialize_views(world['store'], world['views'], project_roots=roots)
    snapshot = card_router.load_views(world['views'])
    for prompt, sid in (('How far along is the SoundKit CI speedup?', 'soundkit'), ('What is left on soundkit-site?', 'soundkit-site')):
        packet = card_router.route_snapshot(snapshot, prompt, deadline_ms=1000)
        assert re.findall(r'^(\S+) \(owner, ', packet, re.M)[:1] == [sid], packet


def test_dated_folders_do_not_name_cards():
    event = dict(ref=dict(source_root='/vault'), text='x', project_id='', actor_id='',
                 native_locator='/vault/Conversations/T3-Neon/2026/12/2026-12-02_chat.md')
    assert live_cards._stream(event)[0] == 't3-neon'


def test_the_fact_the_prompt_asks_for_is_listed_before_newer_ones(world):
    for n in range(12):
        t3(world['store'], f'Unrelated piece number {n} of ordinary planned work is finished, reviewed and saved for later reading.',
           f'Ordinary work {n}', STACK, thread=f'noise-{n}')
    world['sync']()
    packet = world['hook'](turn('Is the vendor console approval link merged?', 12))
    assert HARNESS in packet, packet
