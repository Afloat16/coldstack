import json
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from itertools import count

import speed
import pytest

from coldmemory import card_router, event_log, hook_cmd, ledger, live_cards, owner_memory, session_brief, watch_cmd
from coldmemory.event_log import EventStore
from coldmemory.push import tokens

NOW = datetime.now(timezone.utc).replace(microsecond=0)
PROJECT = 'proj-coldstack'
THREADS_RULE = 'Always launch concurrent workstreams as top-level T3 threads (t3_thread_launch), NEVER nested delegate_task.'
RULES = {
    'always-use-top-level-threads': THREADS_RULE,
    'plain-english': 'Talk to the owner in plain, everyday English with no jargon.',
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
    'green-checks': 'Merge with green checks on the latest commit.',
    'receipts': 'Write a receipt with the exact command after every verification run.',
    'one-idea-per-message': 'Give me one idea per message and lead with the answer.',
}
GOAL = 'Goal: ColdMemory must give any new model the full project picture on turn one, because switching models lost our context.'
SHIPPED = 'Shipped the stream fix in PR 122; 69 targeted tests pass and the signed reader delivers the new decision.'
HELD = 'PR 120 third review is on hold until the owner says yes; nothing is installed live.'
FIXED = 'PR 121 pushed a030176 and the empty startup packet is fixed on both VMs.'
CHILD = 'Subagent report: I grepped twelve files and found nothing worth changing today.'
CHATTER = 'Checking the GPU queue again before the next pass.'
_native = count()


def t3(store, text, *, thread, title='', provider='antigravity', role='assistant', minutes=0, project=PROJECT,
       delegated=False, native=None, revision='1'):
    meta = dict(role=role, finalized=True, threadId=thread, thread_title=title, projectId=project, delegated=delegated)
    if role == 'user':
        meta.update(createdBy='user', creationSource='web')
    native = native or f'{thread}-{next(_native)}'
    when = (NOW - timedelta(minutes=minutes)).isoformat()
    events, spans, edges, _ = event_log._records('t3feed', native, revision, text, 't3', meta, 'statev2#' + native, when, provider)
    assert events, text
    store.checkpoint(dict(fid='t3feed'), events, spans, edges)
    return events[0]['eid']


def agent_a(store):
    t3(store, GOAL, thread='orch-neon', role='user', minutes=180)
    t3(store, SHIPPED, thread='orch-neon', title='ColdStack Orchestrator (Neon 4)', minutes=150)
    t3(store, HELD, thread='mem-principal', title='[PRINCIPAL: ColdMemory] Owner', minutes=110)
    t3(store, FIXED, thread='mem-principal', title='[PRINCIPAL: ColdMemory] Owner', minutes=100)
    t3(store, CHATTER, thread='orch-neon', title='ColdStack Orchestrator (Neon 4)', minutes=80)


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.delenv('COLD_ALLOWED_SCOPES', raising=False)
    root = tmp_path / 'store'
    folder = ledger.book(root, 'private')
    minutes = count()
    for key, quote in RULES.items():
        ledger.decide(owner_memory.rules_folder(folder), key, quote, source='owner', author='owner',
                      decided=(NOW - timedelta(days=2, minutes=-next(minutes))).isoformat())
    store = EventStore(root)

    def sync(*roots):
        watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / 'absent.sqlite', roots=roots), 0)

    def hook(name, fmt, session, prompt=''):
        parsed = hook_cmd._fast_parse_exec_args(['--store', str(root), '--format', fmt, '--local-unsigned',
                                                 '--max-tokens', '480'])
        parsed.packet_tokens, parsed.explicit_deadline = None, False
        event = dict(hook_event_name=name, session_id=session, cwd=str(tmp_path), **({'prompt': prompt} if prompt else {}))
        return hook_cmd._execute_hook(parsed, json.dumps(event))[1]

    yield dict(root=root, folder=folder, views=folder / 'views', store=store, sync=sync, hook=hook)
    store.close()


def assert_owner_and_context(packet, cap):
    required = {f'- {key}: {quote}' for key, quote in RULES.items()}
    assert required <= set(packet.splitlines()), packet
    context = [line for line in packet.splitlines() if line not in required and line != live_cards.OWNER_INDEX]
    assert tokens('\n'.join(context)) <= cap, packet


def assert_handoff(packet):
    assert f'- always-use-top-level-threads: {THREADS_RULE}' in packet, packet
    assert session_brief.HEADER in packet, packet
    assert GOAL in packet and 'because switching models lost our context' in packet, packet
    assert 'PR 121 pushed a030176 and the empty startup packet is fixed on both VMs.' in packet, packet
    assert 'Blocked/held: PR 120 third review is on hold until the owner says yes;' in packet, packet
    assert SHIPPED in packet, packet
    assert '- ColdMemory: Owner [antigravity,' in packet and '- ColdStack Orchestrator (Neon 4) [antigravity,' in packet, packet
    assert CHATTER not in packet, packet
    receipt = packet.splitlines()[-1]
    assert re.fullmatch(r'\[ColdMemory: \d+ tok \| L0:\d+ rules \| L1:\d+ streams \| L2:\d+ cards \| verified (\d+)/\1'
                        r' \| brief:2 threads\]', receipt), receipt
    assert int(re.search(r'L0:(\d+) rules', receipt)[1]) >= 10, receipt
    assert packet.splitlines()[0] == session_brief.HEADER, packet
    assert_owner_and_context(packet, 480)


def test_agent_b_in_a_new_harness_gets_owner_rules_and_the_live_project_brief_on_turn_one(vault):
    agent_a(vault['store'])
    vault['sync']()
    assert_handoff(vault['hook']('SessionStart', 'claude', 'agent-b-claude'))
    first = vault['hook']('UserPromptSubmit', 'codex', 'agent-b-codex', 'ok go ahead and pick up where we left off')
    assert_handoff(first)
    later = vault['hook']('UserPromptSubmit', 'codex', 'agent-b-codex', 'ok go ahead and pick up where we left off')
    assert session_brief.HEADER not in later and later.endswith(' cards | verified ' + later.rpartition('verified ')[2]), later
    assert '| brief:' not in later, later
    assert_owner_and_context(later, 480)


def test_a_plain_claude_code_chat_reaches_a_fresh_codex_session_without_t3(vault, tmp_path):
    asked = 'Decision for this sprint: ship the invoice export behind the invoice_v2 flag on Friday.'
    answered = 'Got it. invoice_v2 ships Friday and BUG-8812 on the staging webhook is the open blocker.'
    base = dict(sessionId='agent-a', cwd='/work/app', userType='external', isSidechain=False, entrypoint='cli')
    rows = [dict(base, type='user', uuid='u0', timestamp=(NOW - timedelta(minutes=5)).isoformat(),
                 message=dict(role='user', content=asked)),
            dict(base, type='assistant', uuid='a0', timestamp=(NOW - timedelta(minutes=4)).isoformat(),
                 message=dict(role='assistant', stop_reason='end_turn', content=[dict(type='text', text=answered)]))]
    child = dict(base, type='assistant', uuid='a1', isSidechain=True, timestamp=(NOW - timedelta(minutes=3)).isoformat(),
                 message=dict(role='assistant', stop_reason='end_turn', content=[dict(type='text', text=CHILD)]))
    claude_root = tmp_path / 'claude-projects'
    (claude_root / '-work-app').mkdir(parents=True)
    (claude_root / '-work-app' / 'agent-a.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    (claude_root / '-work-app' / 'agent-a-child.jsonl').write_text(json.dumps(child) + '\n')
    vault['sync'](claude_root)
    packet = vault['hook']('UserPromptSubmit', 'codex', 'agent-b-codex', 'pick up where the last agent left off')
    assert packet.splitlines()[0] == session_brief.HEADER, packet
    assert 'Owner asked: ' + asked in packet and '- claude chat [claude, ' in packet and answered in packet, packet
    assert '(t3:' not in packet and CHILD not in packet, packet
    assert_owner_and_context(packet, 480)


def test_a_managed_codex_child_session_stays_out_of_the_brief_without_delegated_markers(vault, tmp_path):
    def session(name, parent, said):
        meta = dict(id=name, source='cli', cwd='/work/app', **({'parent_thread_id': parent} if parent else {}))
        rows = [dict(type='session_meta', timestamp=(NOW - timedelta(minutes=6)).isoformat(), payload=meta),
                dict(type='response_item', timestamp=(NOW - timedelta(minutes=4)).isoformat(),
                     payload=dict(type='message', role='assistant', phase='final_answer',
                                  content=[dict(type='output_text', text=said)]))]
        (codex_root / f'{name}.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    codex_root = tmp_path / 'codex-sessions'
    codex_root.mkdir()
    parent_said = 'Parent update: the invoice_v2 export is merged and staging is green for Friday.'
    session('parent', None, parent_said)
    session('child', 'parent', CHILD)
    vault['sync'](codex_root)
    briefs = session_brief.build_briefs(vault['store'].db, now=NOW)
    assert parent_said in briefs['all'] and CHILD not in briefs['all'], briefs['all']


def test_a_real_project_root_beats_a_same_named_folder_of_another_project():
    briefs = dict(all='ALL', projects=dict(alpha='ALPHA', beta='BETA'),
                  roots={'/srv/alpha': 'alpha', '/opt/very-long/beta': 'beta'})
    assert session_brief.pick(briefs, '/srv/alpha/beta') == 'ALPHA'
    assert session_brief.pick(briefs, '/opt/very-long/beta/src') == 'BETA'
    assert session_brief.pick(briefs, '/home/me/.t3/worktrees/beta/x') == 'BETA'
    assert session_brief.pick(briefs, '/elsewhere') == 'ALL'


def test_cards_keep_the_real_milestone_text_and_the_title_beside_it(tmp_path):
    store = EventStore(tmp_path)
    try:
        agent_a(store)
        card = live_cards.resolve_streams(store, NOW)['streams']['coldmemory']
        assert {item['title'] for item in card['slot_c']} == {'Owner'}
        assert FIXED in [item['quote'] for item in card['slot_c']], card['slot_c']
        views = tmp_path / '_ledger/private/views'
        live_cards.materialize_views(store, views, NOW)
        packet = card_router.route_prompt(views, 'what is the coldmemory owner doing on the startup packet?',
                                          turn_kind='turn', now=NOW, deadline_ms=1000)
        assert f'Owner: {FIXED}' in packet, packet
    finally:
        store.close()


def test_prebuilt_brief_is_read_in_well_under_a_millisecond_and_a_cold_build_stays_fast(vault):
    for i in range(200):
        agent_a(vault['store'])
    vault['sync']()
    briefs = json.loads((vault['views'] / session_brief.BRIEF_FILE).read_text())
    snapshot = card_router.load_views(vault['views'])
    picks = []
    for _ in range(50):
        start = time.thread_time()
        session_brief.pick(snapshot['briefs'], '/anywhere')
        picks.append((time.thread_time() - start) * 1000)
    speed.record('brief pick p50', statistics.median(picks))
    builds = []
    for _ in range(5):
        start = time.thread_time()
        built = session_brief.build_briefs(vault['store'].db)
        builds.append((time.thread_time() - start) * 1000)
    assert built == {key: briefs[key] for key in ('all', 'projects')}
    speed.record('brief build p50', statistics.median(builds))
    assert tokens(briefs['all']) <= session_brief.BRIEF_TOKENS


def test_brief_leaves_out_other_projects_old_delegated_secret_and_retracted_text(vault):
    store = vault['store']
    agent_a(store)
    t3(store, 'Bluepine ticket import finished with 40 records verified today.', thread='other', project='bluepine')
    t3(store, 'Old December first plan that is now stale and replaced by newer work.', thread='ancient', minutes=60 * 72)
    t3(store, 'Subagent scratch result that should never reach the project brief.', thread='child', delegated=True,
       provider='claudeAgent', minutes=5)
    secret = 'ghp_' + 'Ab12' * 9
    t3(store, f'Use the deploy token {secret} for the release push tonight please.', thread='orch-neon', role='user',
       minutes=30)
    retracted = t3(store, 'Always ship the nightly build straight to production without any review at all.',
                   thread='orch-neon', role='user', minutes=20)
    witness = t3(store, 'Forget that last rule about shipping nightly builds without any review.', thread='orch-neon',
                 role='user', minutes=10)
    store.checkpoint(dict(fid='t3feed'), edges=[(witness, 'retracts', retracted, witness)])
    briefs = session_brief.build_briefs(store.db)
    mine = briefs['projects'][PROJECT]
    assert 'Bluepine' not in mine, mine
    for text in ('December first', 'Subagent scratch', secret, 'straight to production'):
        assert text not in mine and text not in briefs['all'], text
    assert 'Bluepine ticket import' in briefs['projects']['bluepine']
    assert '[REDACTED]' in mine and 'Forget that last rule' in mine, mine


def test_unrelated_merge_keeps_the_held_pr_in_the_same_thread(vault):
    store = vault['store']
    t3(store, HELD, thread='mem-principal', minutes=5)
    merged = 'PR #121 merged today after all checks passed.'
    t3(store, merged, thread='mem-principal')
    brief = session_brief.build_brief(store.db, project_id=PROJECT)
    assert merged in brief
    assert f'Blocked/held: {HELD}' in brief


def test_edited_owner_request_only_shows_the_current_instruction(vault):
    store = vault['store']
    old = 'Deploy this build to production after all checks pass.'
    current = 'Keep this build on staging until I approve it.'
    for revision, text in [('1', old), ('2', current)]:
        t3(store, text, thread='mem-principal', role='user', native='request', revision=revision)
    briefs = session_brief.build_briefs(store.db)
    for brief in (briefs['all'], briefs['projects'][PROJECT]):
        assert current in brief
        assert old not in brief


def test_cleared_hold_is_dropped_and_an_empty_log_writes_no_brief(vault):
    store = vault['store']
    vault['sync']()
    assert not (vault['views'] / session_brief.BRIEF_FILE).exists()
    agent_a(store)
    t3(store, 'The owner said yes, PR 120 merged after the third review today.', thread='mem-principal',
       title='[PRINCIPAL: ColdMemory] Owner', provider='codex', minutes=1)
    brief = session_brief.build_brief(store.db, project_id=PROJECT)
    assert 'Blocked/held' not in brief and 'PR 120 merged' in brief, brief


def test_brief_only_reaches_private_start_turns_and_picks_the_project_by_folder(vault, tmp_path):
    agent_a(vault['store'])
    t3(vault['store'], 'Bluepine ticket import finished with 40 records verified today.', thread='other',
       title='Bluepine importer', project='bluepine', minutes=1)
    store = vault['store']
    vault['sync']()
    live_cards.materialize_views(store, vault['views'], project_roots={PROJECT: '/srv/coldstack', 'bluepine': '/srv/bluepine'})
    snapshot = card_router.load_views(vault['views'])
    start = dict(turn_kind='session_start', deadline_ms=1000)
    assert 'Bluepine' not in card_router.route_snapshot(snapshot, '', cwd='/srv/coldstack/.worktrees/x', **start)
    assert 'Bluepine' not in card_router.route_snapshot(snapshot, '', cwd='/home/me/.t3/worktrees/coldstack/b', **start)
    assert SHIPPED not in card_router.route_snapshot(snapshot, '', cwd='/srv/bluepine', **start)
    assert 'Bluepine' in card_router.route_snapshot(snapshot, '', cwd='/elsewhere', **start)
    for kind in ('turn', 'post_compact'):
        assert session_brief.HEADER not in card_router.route_snapshot(snapshot, 'hello there', turn_kind=kind, deadline_ms=1000)
    assert session_brief.HEADER not in card_router.route_snapshot(snapshot, '', allowed_scopes={'public'}, **start)
    assert session_brief.HEADER not in card_router.route_snapshot(snapshot, 'clean slate: hi', **start)
    small = card_router.route_snapshot(snapshot, '', cwd='/srv/coldstack', max_tokens=150, **start)
    assert_owner_and_context(small, 150)
    mid = card_router.route_snapshot(snapshot, '', cwd='/srv/coldstack', max_tokens=300, **start)
    assert mid.splitlines()[0] == session_brief.HEADER, mid
    assert '| brief:' in mid.splitlines()[-1], mid
    assert_owner_and_context(mid, 300)
    for cap in (60, 100, 150, 200, 250, 300, 400, 480):
        packet = card_router.route_snapshot(snapshot, '', cwd='/srv/coldstack', max_tokens=cap, **start)
        assert_owner_and_context(packet, cap)


def test_numbered_list_is_not_cut_after_its_first_number(tmp_path):
    store = EventStore(tmp_path)
    try:
        t3(store, 'Three quick answers: 1. Neon keeps orchestrating tonight. 2. Codex resets at midnight.',
           thread='orch', title='Orchestrator')
        assert 'Three quick answers: 1. Neon keeps orchestrating tonight. 2. Codex resets at midnight.' in \
            session_brief.build_brief(store.db, project_id=PROJECT)
    finally:
        store.close()
