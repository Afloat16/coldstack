import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from coldmemory import card_router, hook_cmd, ledger, live_cards, owner_memory, watch_cmd
from coldmemory.event_log import EventStore
from coldmemory.push import tokens

DAY = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
THREADS = 'Always launch concurrent workstreams as top-level T3 threads (t3_thread_launch), NEVER nested delegate_task.'
STANDING = {
    'always-use-top-level-threads': THREADS,
    'principals-own-domain-workers': 'Principals own their domain; route new domain work to the principal, who launches its workers.',
    'dogfood-coldvoice-always': 'Everything given to the owner to post MUST pass ColdVoice and all 4 AI detectors first.',
}
FILLER = {
    'x-no-links-in-first-post': 'Never put an external link in the first post of a thread.',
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
    'no-bragging-em-dashes': 'Never brag about having zero em dashes.',
    'stranger-test': 'Everything we publish must just work out of the box.',
    'backup-first': 'Snapshot the database before any migration runs.',
    'quiet-hours': 'Send no pager alerts between midnight and six.',
    'budget-cap': 'Keep monthly cloud spend under fifty dollars.',
    'deploy-gate': 'Deploys wait until the owner reviews the diff.',
    'green-checks': 'Merge with green checks on the latest commit.',
    'receipts': 'Write a receipt with the exact command after every verification run.',
    'one-idea-per-message': 'Give me one idea per message and lead with the answer.',
}


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.delenv('COLD_ALLOWED_SCOPES', raising=False)
    root = tmp_path / 'store'
    folder = ledger.book(root, 'private')
    minutes = iter(range(10_000))

    def rule(key, quote, shared=False):
        where = folder if shared else owner_memory.rules_folder(folder)
        return ledger.decide(where, key, quote, source='owner', author='owner',
                             decided=(DAY + timedelta(minutes=next(minutes))).isoformat())

    def sync():
        watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / 'absent.sqlite', roots=()), 0)

    def hook(prompt, session='one'):
        parsed = hook_cmd._fast_parse_exec_args(['--store', str(root), '--format', 'codex', '--local-unsigned',
                                                 '--max-tokens', '480'])
        parsed.packet_tokens, parsed.explicit_deadline = None, False
        event = dict(hook_event_name='UserPromptSubmit', prompt=prompt, session_id=session)
        return hook_cmd._execute_hook(parsed, json.dumps(event))[1]

    return dict(root=root, folder=folder, views=folder / 'views', rule=rule, sync=sync, hook=hook)


def twenty_three(vault):
    for key, quote in {**STANDING, **FILLER}.items():
        vault['rule'](key, quote)
    vault['sync']()
    return [*STANDING, *FILLER]


def test_hard_owner_rule_text_reaches_short_and_task_turns_not_just_its_file_name(vault):
    names = twenty_three(vault)
    spans = len(json.loads((vault['views'] / 'streams.json').read_text())['decisions:global']['spans'])
    for session, prompt in enumerate(('reply to this', 'spawn a worker')):
        packet = vault['hook'](prompt, session=f's{session}')
        assert f'- always-use-top-level-threads: {THREADS}' in packet, packet
        assert all(word in packet for word in ('t3_thread_launch', 'NEVER', 'delegate_task')), packet
        assert f"- dogfood-coldvoice-always: {STANDING['dogfood-coldvoice-always']}" in packet, packet
        assert all(quote in packet for quote in FILLER.values()), packet
        verified = re.search(r'verified (\d+)/(\d+)\]$', packet)
        assert verified[1] == verified[2] and int(verified[1]) in (23, 23 + spans) and spans == 20, packet
        shown = sum(bool(re.search(rf'(?<![\w/-]){re.escape(name)}(?![\w-])', packet)) for name in names)
        assert shown == len(names) == 23, packet
        assert f'L0:{shown} rules' in packet, packet
    assert 'principals-own-domain-workers' in packet, packet


def test_structured_rule_note_gives_the_rule_line_not_the_source_line(tmp_path):
    folder = owner_memory.rules_folder(ledger.book(tmp_path / 'store', 'private'))
    ledger.decide(folder, 'seed', 'Seed.', source='owner')
    head = '---\nkey: {}\ndecided: 2026-12-09T03:52:51+00:00\nauthor: owner\nsource: hand-written\n---\n'

    def read(key, body):
        path = folder / f'{key}.md'
        path.write_text(head.format(key) + body, encoding='utf-8')
        path.chmod(0o600)
        found = ledger._read(path)
        assert path.read_text(encoding='utf-8').splitlines()[found.line - 1] == found.quote
        return found.quote, found.line

    structured = ('# Standing Versioning Rule\n\n- Source: Owner direct instruction (2026-12-09)\n'
                  '- Rule: Use small patch bumps, never rush to v1.0.\n- Standard: Patch increments only.\n')
    assert read('semver', structured) == ('- Rule: Use small patch bumps, never rush to v1.0.', 10)
    assert read('standard', '- Source: chat\n* Status: current\n- Standard: Tables, never cards.\n') == (
        '- Standard: Tables, never cards.', 9)
    assert read('plain', '# Title\n\nDate: 2026-12-09\n- Owner: me\nShip only with green checks.\nWhy: it broke once.\n') == (
        'Ship only with green checks.', 11)
    assert read('labels-only', '- Source: chat\n- Added: today\n') == ('- Source: chat', 7)
    kept = ledger.decide(folder, 'freeze', 'Status: frozen until the audit lands.', source='owner', why_not=['thaw early'])
    assert (kept.quote, kept.line, kept.why_not) == ('Status: frozen until the audit lands.', 7, ('thaw early',))
    assert live_cards._inline('- Rule: Use small patch bumps, never rush to v1.0.') == 'Use small patch bumps, never rush to v1.0.'


def test_deleting_a_rule_file_drops_its_inline_rule_on_the_next_turn(vault):
    twenty_three(vault)
    assert 't3_thread_launch' in vault['hook']('reply to this')
    (owner_memory.rules_folder(vault['folder']) / 'always-use-top-level-threads.md').unlink()
    routed = card_router.route_prompt(vault['views'], 'reply to this', max_tokens=480)
    assert 'always-use-top-level-threads' not in routed and 'verified 22/23]' in routed, routed
    assert f"- dogfood-coldvoice-always: {STANDING['dogfood-coldvoice-always']}" in routed, routed
    gone = vault['hook']('reply to this')
    assert gone and 't3_thread_launch' not in gone and 'always-use-top-level-threads' not in gone, gone
    vault['sync']()
    after = vault['hook']('reply to this')
    assert 't3_thread_launch' not in after and 'always-use-top-level-threads' not in after and 'L0:22 rules' in after, after
    assert f"- dogfood-coldvoice-always: {STANDING['dogfood-coldvoice-always']}" in after, after


def test_coldverify_in_process_router_owner_memory_and_ledger(vault):
    twenty_three(vault)
    rule = next(r for r in owner_memory.rules(vault['folder']) if r.key == 'always-use-top-level-threads')
    assert (rule.quote, rule.line) == (THREADS, 7)
    card = card_router.load_owner(vault['views'])[0]
    assert card.splitlines()[0] == live_cards.OWNER_INDEX and len(card.splitlines()) == 24, card
    assert card.splitlines()[1:3] == [f"- dogfood-coldvoice-always: {STANDING['dogfood-coldvoice-always']}",
                                      f'- always-use-top-level-threads: {THREADS}'], card
    packet = card_router.route_prompt(vault['views'], 'reply to this', max_tokens=480)
    assert f'- always-use-top-level-threads: {THREADS}' in packet and tokens(packet) > 480, packet
    small = card_router.route_prompt(vault['views'], 'reply to this', max_tokens=150)
    assert all(quote in small for quote in [*STANDING.values(), *FILLER.values()]), small


def test_overlapping_decisions_cannot_replace_standing_rules(vault):
    twins = {'plain-english': 'always talk to the owner in plain everyday english, never use jargon',
             'style-plain-english-jargon-a490428d': 'Always talk to the owner in plain everyday English; never use jargon!',
             'front-door': 'priority one is products that work. Two is the best front door',
             'no-local-only': 'Never market the product around local-only positioning',
             'memory-focus': 'keep coldmemory focused on cross-agent memory: build no side tools.'}
    canon = {'owner-plain-english-no-jargon': 'ALWAYS talk to the owner in plain everyday English. NEVER use jargon.',
             'coldstack-front-door-priority': 'Priority one is products that work; two is the best front door.',
             'no-local-only-marketing-corner': 'NEVER market the product around local-only positioning.',
             'coldmemory-focus-no-side-tools': 'Keep ColdMemory focused on cross-agent memory; build no side tools.'}
    canon['no-deploy-fridays-december'] = 'NEVER deploy on Fridays in December.'
    apart = {'no-deploy-fridays': 'NEVER deploy on Fridays.',
             'backup-first': 'Snapshot the database before any migration runs.',
             'quiet-hours': 'Send no pager alerts between midnight and six.',
             'demo-data': 'Use invented customers in every public screenshot.',
             'budget-cap': 'Keep monthly cloud spend under fifty dollars.'}
    for key, quote in twins.items():
        vault['rule'](key, quote)
    for key, quote in canon.items():
        vault['rule'](key, quote, shared=True)
    for key, quote in apart.items():
        vault['rule'](key, quote)
    vault['sync']()
    packet = vault['hook']('reply to this')
    assert all(quote in packet for quote in [*twins.values(), *canon.values(), *apart.values()]), packet
    assert live_cards.OWNER_MORE not in packet and 'L0:15 rules' in packet, packet
    small = card_router.route_prompt(vault['views'], '', max_tokens=150, clean_slate=True)
    assert all(quote in small for quote in [*twins.values(), *apart.values()]), small
    assert '+5 omitted' in small


def test_stale_thread_cards_never_take_room_from_inline_owner_rules(vault):
    rules = dict(list(STANDING.items()) + list(FILLER.items())[:7])
    for key, quote in rules.items():
        vault['rule'](key, quote)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    store = EventStore(vault['root'])
    try:
        store.checkpoint(dict(fid='test'), [dict(
            eid=f'm{n}', fid='test', native_id=f'm{n}', revision='1', tier=2, kind='milestone',
            event_time=(old + timedelta(minutes=n)).isoformat(), ref=dict(stream_id='launch-prep'),
            text=f'Launch prep step {n}: drafted the announcement thread and queued the demo video for review.')
            for n in range(6)])
    finally:
        store.close()
    vault['sync']()
    quiet = card_router.route_prompt(vault['views'], 'reply to this', max_tokens=480)
    asked = card_router.route_prompt(vault['views'], 'what is the launch prep status', max_tokens=480)
    owner = [line for line in quiet.splitlines() if line.startswith(('Owner rules', '- '))]
    assert len(owner) == 11 and set(asked.splitlines()[:11]) == set(owner), asked
    assert all(f'- {key}: {quote}' in asked for key, quote in rules.items()), asked
    assert 'launch-prep (owner, stale by' in asked and tokens(asked) <= 480, asked
    assert tokens('\n'.join(owner)) > live_cards.OWNER_TOKENS


def test_rule_file_behind_a_symlink_or_readable_by_others_is_not_trusted(vault):
    twenty_three(vault)
    rules = owner_memory.rules_folder(vault['folder'])
    linked, loose = rules / 'always-use-top-level-threads.md', rules / 'dogfood-coldvoice-always.md'
    linked.rename(vault['root'] / 'elsewhere.md')
    linked.symlink_to(vault['root'] / 'elsewhere.md')
    loose.chmod(0o644)
    routed = card_router.route_prompt(vault['views'], 'reply to this', max_tokens=480)
    assert 'verified 21/23]' in routed and 'principals-own-domain-workers' in routed, routed
    assert not any(gone in routed for gone in ('t3_thread_launch', linked.stem, loose.stem)), routed


def test_all_standing_rules_survive_both_card_paths(vault, tmp_path):
    from coldmemory import push

    rules = {f'guard-{n}': f'Check document {n} before publishing. ' + 'Verify the source carefully. ' * 4 + f'End {n}.'
             for n in range(34)}
    for key, quote in rules.items():
        vault['rule'](key, quote)
    folder = vault['folder']
    owner_memory.card_path(folder).write_text('obsolete truncated card')
    card, keys = owner_memory.card(folder)
    assert set(keys) == set(rules)
    assert owner_memory.card_path(folder).read_text().strip() == card
    belt = tmp_path / 'GEMINI.md'
    owner_memory.sync_belt_block(belt, card)
    compact = push.handle(folder, dict(hook_event_name='PostCompact', session_id='compact'), packet_tokens=150)[1]
    vault['sync']()
    for text in (card, belt.read_text(), compact, vault['hook']('check documents'),
                 card_router.load_owner(vault['views'])[0],
                 card_router.route_prompt(vault['views'], '', max_tokens=150, clean_slate=True)):
        assert tokens(text) > 150
        for quote in rules.values():
            assert quote in text


def test_optional_decisions_counted_when_budget_runs_out(vault):
    vault['rule']('required', 'Always retain the full rule.')
    for n in range(34):
        vault['rule'](f'optional-{n}', f'Consider suggestion number {n} when relevant.', shared=True)
    vault['sync']()
    packet = card_router.route_prompt(vault['views'], '', max_tokens=150)
    assert 'Always retain the full rule.' in packet
    shown = len(set(re.findall(r'optional-\d+', packet)))
    assert shown < 34 and f'+{34 - shown} omitted' in packet


def test_ledger_and_materialized_views_use_the_same_renderer(vault, monkeypatch):
    vault['rule']('shared-renderer', 'Retain every standing rule.')
    calls = []
    render = owner_memory.owner_card_text

    def record(entries):
        calls.append(entries)
        return render(entries)

    monkeypatch.setattr(owner_memory, 'owner_card_text', record)
    direct = owner_memory.render_card(vault['folder'])
    assert calls
    calls.clear()
    vault['sync']()
    assert calls
    assert card_router.load_owner(vault['views'])[0].strip() == direct.split('\n', 1)[1]
