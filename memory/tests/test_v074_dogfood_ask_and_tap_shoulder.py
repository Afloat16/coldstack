import json
from datetime import datetime, timezone

import pytest

from coldmemory import card_router, hook_cmd, ledger, live_cards, tap_shoulder, watch_socket
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.citations import parse_citations
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server, ledger_answer
from coldmemory.push import tokens


def test_auto_finds_named_subject_while_ledger_and_transcript_compete(tmp_path):
    query = 'Which glacier routes have a canyon survey with revised winter permits?'
    store = tmp_path / 'store'
    for bundle, title, body in (
        ('archive', 'Glacier routes', 'The canyon survey records revised winter permits for Alpine Pass.'),
        ('chat', 'Discussion', query + ' Nobody here remembers the glacier routes or the canyon survey.'),
    ):
        folder = tmp_path / bundle
        folder.mkdir()
        (folder / 'entry.md').write_text(f'# {title}\n\n{body}\n')
        compile_bundle(store, bundle, [parse_source(f'obsidian:{folder}')], 'private')
    book = ledger.book(store, 'private')
    for i in range(3):
        ledger.decide(book, f'permit-{i}', 'Winter permits require ' + 'signed copies ' * 20 + str(i))
        ledger.capture(book, f'Winter permits for group {i} ' + 'are still in the mail ' * 10)
    server = Server(store, ['private'], local_unsigned=True)
    answer = server.memory_ask(query, max_words=120)
    assert any('Alpine Pass' in c.quote for c in parse_citations(answer)), answer
    assert len(answer.split()) <= 120
    assert 'Nobody here' in server.archive_ask(query, cartridge='chat')


def test_bounded_archive_remains_superseded_and_citable(tmp_path):
    book = ledger.book(tmp_path, 'private')
    ledger.decide(book, 'deploy-day', 'Deploy on Tuesday.')
    ledger.decide(book, 'deploy-day', 'Deploy on Thursday.')
    ledger.capture(book, 'The deploy day was Tuesday ' + 'some time ago ' * 30)
    answer = ledger_answer(tmp_path, ['private'], 'deploy day', '- notes.md:2 [current]\n  "Deploy on Tuesday."',
                           max_words=80)
    cites = parse_citations(answer)
    assert any(c.quote == 'Deploy on Thursday.' and c.is_current for c in cites)
    assert any(c.ref == 'notes.md:2' and not c.is_current for c in cites)
    assert len(answer.split()) <= 80


def test_named_list_returns_its_catalogue_without_an_incidental_stale_label(tmp_path):
    folder = tmp_path / 'vault'
    folder.mkdir()
    (folder / 'catalogue.md').write_text(
        '# High tides and ferry crossings\n\n'
        'High tides and ferry crossings are indexed here: Bristol, Avonmouth and Portishead.\n\n'
        '1. A winter festival runs every December.\n2. The rolled tickets stay in storage.\n')
    store = tmp_path / 'store'
    compile_bundle(store, 'notes', [parse_source(f'obsidian:{folder}')], 'private')
    ledger.decide(ledger.book(store, 'private'), 'festival', 'For the winter festival use Bristol and '
                  'Avonmouth to supply chairs, tents, safety lights, radios, bikes, blankets and spare clothing.')
    server = Server(store, ['private'], local_unsigned=True)
    answer = server.memory_ask('Which high tides and ferry crossings were rolled into the winter plan?')
    assert any(c.is_current and 'Portishead' in c.quote for c in parse_citations(answer)), answer


def test_incidental_words_in_a_long_owner_turn_do_not_displace_the_archive(tmp_path):
    book = ledger.book(tmp_path, 'private')
    ledger.capture(book, 'Winter permits are available. ' + 'Check the application carefully. ' * 25 +
                   'The polar glacier survey equipment is in another file.')
    source = '- routes.md:2 [current]\n  "The polar glacier survey equipment is stored at the station."'
    result = ledger_answer(tmp_path, ['private'], 'which winter permits cover polar glacier survey equipment',
                           source, max_words=80)
    assert result == source


def test_reminder_scrubs_secrets_and_skips_a_missed_deadline(stream):
    _, views = stream
    snap = card_router.load_views(views)
    card = snap['streams']['expedition']
    secret = 'ghp_' + 'Cd34' * 9
    card['slot_c'][0]['quote'] += ' ' + secret
    topic = 'compare glacier survey permits'
    reminder = tap_shoulder.milestone([card], topic, float('inf'))
    assert 'glacier survey' in reminder and secret not in reminder
    assert tap_shoulder.milestone([card], topic, 0) == ''


@pytest.fixture
def stream(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    store = tmp_path / 'store'
    views = ledger.book(store, 'private') / 'views'
    views.mkdir(parents=True, mode=0o700)
    store.chmod(0o700)
    stamp = datetime.now(timezone.utc).isoformat()
    card = dict(sid='expedition', scope='private', name='Expedition', corpus='owner', state='active',
                source_max_ts=stamp, updated_at=stamp, spans=[], slot_a=[], slot_b=[], links=[],
                slot_c=[dict(eid='a' * 64, timestamp=stamp, quote='Compare glacier survey permits at Alpine Pass.',
                             provider='codex', spans=[])])
    rule = ('ALWAYS record the permit number before leaving camp. Keep a copy with the expedition leader, '
            'record the date in the log, and tell the field office which route the team plans to take.')
    rules = views.parent / 'rules'
    rules.mkdir()
    source = rules / 'permits.md'
    source.write_text('\n' * 6 + rule + '\n')
    source.chmod(0o600)
    (views / 'owner-card-global.txt').write_text(live_cards.OWNER_INDEX + '\n- permits: ' + rule)
    (views / 'streams.json').write_text(json.dumps({'expedition': card}))
    (views / 'alias.json').write_text('{}')
    return store, views


@pytest.mark.parametrize('warm', [False, True])
def test_default_topic_hook_delivers_attributed_milestone_within_150_tokens(stream, warm):
    store, views = stream
    rule = (views.parent / 'rules/permits.md').read_text().strip()
    watcher = watch_socket.WatchSocket(store).start() if warm else None
    try:
        args = hook_cmd._fast_parse_exec_args(['--store', str(store), '--local-unsigned', '--format', 'text',
                                                '--no-capture', '--session', 'dogfood-tap'])
        event = json.dumps(dict(session_id='dogfood-tap', prompt='compare the glacier survey permits'))
        _, packet = hook_cmd._execute_hook(args, event)
        assert '- Prior agent milestone: "Compare glacier survey permits at Alpine Pass." [eid:aaaaaaaaaaaa]' in packet
        assert rule in packet and 'L0:1 rules' in packet
        assert tokens(packet) <= 150
    finally:
        if watcher:
            watcher.close()


def test_milestone_requires_scope_topic_and_normal_turn(stream):
    _, views = stream
    snap = card_router.load_views(views)
    topic = 'compare glacier survey permits'
    for prompt, opts in [(topic, {'allowed_scopes': ['team']}), (topic, {'clean_slate': True}),
                         (topic, {'turn_kind': 'post_compact'}), ('git commit glacier survey permits', {}),
                         ('compare the weather', {})]:
        result = card_router.route_snapshot(snap, prompt, max_tokens=150, **opts)
        assert '- Prior agent milestone:' not in result
    item = snap['streams']['expedition']['slot_c'][0]
    item['spans'] = [{'source_path': 'missing.md'}]
    assert not tap_shoulder.milestone(snap['streams'].values(), topic, float('inf'))
