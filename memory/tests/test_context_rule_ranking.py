import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from coldmemory import card_router, hook_cmd, ledger, live_cards, owner_memory, watch_cmd

DAY = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
GPU = 'NEVER run two GPU jobs at once on forge-01, its power supply trips and the machine reboots.'
BOLD = ('# forge-01 power limit\n\n**Learned:** 2026-11-20 (confirmed from the power log)\n'
        f'**Rule:** {GPU}\n**Why:** it took the whole evening to recover.\n')
PATIENTS = 'NEVER copy Halvorsen Dental patient records off their server.'
GENERAL = {f'general-{n}': f'ALWAYS keep style point number {word} in every written reply.'
           for n, word in enumerate('one two three four five six seven eight nine ten eleven twelve'.split())}
OTHER = {
    'backup-before-migration': 'Snapshot the database before any migration runs.',
    'no-friday-deploys': 'NEVER deploy to production on a Friday.',
    'tidepool-no-orm': 'Tidepool uses plain SQL files; do not bring in an ORM.',
    'marigold-no-popups': 'NEVER add popups or banners to the Marigold site.',
    'osprey-quote-in-euros': 'Quote Osprey Logistics in euros, they pay from Rotterdam.',
    'halvorsen-no-patient-data': PATIENTS,
}


def make_vault(tmp_path, monkeypatch):
    """Built inside each test, not as a fixture, so a broken build fails the test rather than erroring it."""
    monkeypatch.delenv('COLD_ALLOWED_SCOPES', raising=False)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    root, work = tmp_path / 'store', tmp_path / 'work'
    work.mkdir()
    folder = ledger.book(root, 'private')
    rules = owner_memory.rules_folder(folder)
    path = rules / 'forge-01-one-gpu-job.md'
    ledger._mkdir(rules)
    path.write_text(f'---\nkey: forge-01-one-gpu-job\ndecided: {(DAY - timedelta(days=9)).isoformat()}\n'
                    'author: owner\nsource: hand-written\n---\n' + BOLD)
    path.chmod(0o600)
    for n, (key, quote) in enumerate({**OTHER, **GENERAL}.items()):
        ledger.decide(rules, key, quote, source='owner', author='owner', decided=(DAY + timedelta(hours=n)).isoformat())
    watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / 'absent.sqlite', roots=()), 0)

    def hook(prompt, session, budget=400, cwd=None):
        parsed = hook_cmd._fast_parse_exec_args(['--store', str(root), '--format', 'codex', '--local-unsigned',
                                                 '--no-capture', '--max-tokens', str(budget)])
        parsed.packet_tokens, parsed.explicit_deadline = None, False
        event = dict(hook_event_name='UserPromptSubmit', prompt=prompt, session_id=session, cwd=cwd or str(work))
        return hook_cmd._execute_hook(parsed, json.dumps(event))[1]

    return dict(folder=folder, views=folder / 'views', hook=hook, rules=rules)


def test_bold_labels_pick_the_rule_line_not_the_learned_date(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, monkeypatch)
    found = next(rule for rule in owner_memory.rules(vault['folder']) if rule.key == 'forge-01-one-gpu-job')
    assert (found.line, found.quote) == (10, f'**Rule:** {GPU}')
    assert live_cards._inline(found.quote) == GPU
    assert ledger._rule_line([(7, '- **Source:** chat'), (8, '- **Rule**: Footage MUST stay home.')])[0] == 8
    assert ledger._rule_line([(7, '**Learned:** 2026-12-16'), (8, 'Keep one job per host.')])[0] == 8


def test_rank_rules_uses_rare_words_concepts_and_the_project_folder():
    rules = list(OTHER.items()) + list(GENERAL.items())
    assert owner_memory.rank_rules(rules, 'ship it to prod this friday')[0] == 'no-friday-deploys'
    assert owner_memory.rank_rules(rules, 'alter the schema for the users table')[0] == 'backup-before-migration'
    assert owner_memory.rank_rules(rules, 'would an ORM help?', '/src/tidepool')[0] == 'tidepool-no-orm'
    assert 'tidepool-no-orm' in owner_memory.rank_rules(rules, 'tidy up this query', '/src/tidepool')
    assert owner_memory.rank_rules(rules, 'explain that again') == []
    assert owner_memory.rank_rules([('gpu', '**Rule:** NEVER run two GPU jobs.')], 'what rule applies here?') == []
    assert owner_memory.rank_rules(rules, 'every written reply') == [], 'words in most rules do not count'


def test_rank_rules_matches_words_outside_plain_english_letters():
    rules = [('keep-db', 'Никогда не удаляй рабочую базу данных.'), ('cafe-menu', 'Le menu du café change le lundi.'),
             *OTHER.items()]
    assert owner_memory.rank_rules(rules, 'удаляй старую базу')[0] == 'keep-db'
    assert owner_memory.rank_rules(rules, 'quel menu au café?')[0] == 'cafe-menu'


def test_squeeze_preserves_both_standing_rules_regardless_of_rank():
    head = live_cards.OWNER_INDEX
    low = '- low-rule: Keep the low ranked thing tidy every time you touch it.'
    best = '- best-rule: Take a fresh snapshot before you wipe the best database.'
    room = card_router._joined_tokens(*map(card_router._sized, [head, best])) + 12
    for keep in (('best-rule', 'low-rule'), ('low-rule', 'best-rule')):
        lines = [head, low, best]
        card_router._fit_owner(lines, room, keep=keep)
        assert lines == [head, low, best]


@pytest.mark.parametrize('stale', [False, True])
def test_matching_safety_rule_reaches_the_packet_inside_a_tight_budget(tmp_path, monkeypatch, stale):
    vault = make_vault(tmp_path, monkeypatch)
    if stale:
        later = time.time() + 5
        os.utime(vault['rules'] / 'general-0.md', (later, later))
    for n, (prompt, rule) in enumerate((('start a second training run on forge-01', GPU),
                                        ('pull the Halvorsen patient list for a test import', PATIENTS))):
        packet = vault['hook'](prompt, session=f's{stale}{n}')
        assert rule in packet and all(text in packet for text in GENERAL.values()), packet
        assert '**Learned:**' not in packet, packet


def test_lifted_rule_survives_the_squeeze_and_keeps_its_name_off_the_more_line(tmp_path, monkeypatch):
    vault = make_vault(tmp_path, monkeypatch)
    snapshot = card_router.load_views(vault['views'])
    packet = card_router.route_snapshot(snapshot, 'quote Osprey for the new route', max_tokens=150)
    lines = packet.splitlines()
    assert lines[1].startswith('- osprey-quote-in-euros: Quote Osprey Logistics in euros'), packet
    assert 'osprey-quote-in-euros' not in ''.join(line for line in lines if line.startswith(live_cards.OWNER_MORE))
    assert all(text in packet for text in GENERAL.values()), packet


@pytest.mark.parametrize('stale', [False, True])
def test_rule_for_the_project_folder_reaches_the_packet_without_being_named(tmp_path, monkeypatch, stale):
    vault = make_vault(tmp_path, monkeypatch)
    if stale:
        later = time.time() + 5
        os.utime(vault['rules'] / 'general-0.md', (later, later))
    project = tmp_path / 'osprey-logistics'
    project.mkdir()
    euros = OTHER['osprey-quote-in-euros']
    assert euros in vault['hook']('draft the cover letter', session=f'a{stale}', budget=150)
    packet = vault['hook']('draft the cover letter', session=f'b{stale}', budget=150, cwd=str(project))
    assert euros in packet and all(text in packet for text in GENERAL.values()), packet
    packet = vault['hook']('go', session=f'c{stale}', budget=150, cwd=str(project))
    assert euros in packet and all(text in packet for text in GENERAL.values()), packet
