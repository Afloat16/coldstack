import os
import re
import tempfile
from pathlib import Path

import pytest

from coldmemory import init_cmd, mcp_server, obsidian_vault, usage
from coldmemory.event_log import EventStore

NOTES = {
    'Harbor Human.md': '---\nproject: alder\nauthorship: owner_attested_written\n---\nStatus: alder ships pier one on Friday\n',
    'Harbor Skill.md': '---\nproject: birch\ngenerator: obsidian-skills\n---\nStatus: birch pier two drafted by the vault skill\n',
    'Harbor Named.md': '---\nproject: cedar\nauthor: sam\n---\nStatus: cedar pier three waits on permits\n',
}
HARBOR = {
    'Harbor Human.md': '---\nproject: harbor\nauthorship: owner_attested_written\n---\nStatus: harbor ships pier one on Friday\n',
    'Harbor Skill.md': '---\nproject: harbor\ngenerator: obsidian-skills\n---\nStatus: harbor pier two drafted by the vault skill\n',
    'Harbor Named.md': '---\nproject: harbor\nauthor: sam\n---\nStatus: harbor pier three waits on permits\n',
}
LABELS = (('Harbor Human.md', 'human'), ('Harbor Skill.md', 'agent'), ('Harbor Named.md', 'unknown'))


@pytest.mark.parametrize('frontmatter, expected', [
    ({'authorship': 'human'}, 'human'),
    ({'authorship': 'owner_attested_written'}, 'human'),
    ({'authorship': 'assistant'}, 'agent'),
    ({'agent': 'codex'}, 'agent'),
    ({'created_by': 'obsidian-skills'}, 'agent'),
    ({'generator': ['obsidian-skills']}, 'agent'),
    ({'authorship': 'mixed'}, 'unknown'),
    ({'authorship': 'human', 'agent': 'codex'}, 'unknown'),
    ({'authorship': 'mixed', 'generator': 'obsidian-skills'}, 'unknown'),
    ({'author': 'sam'}, 'unknown'),
    ({'authorship': 'owner'}, 'unknown'),
    ({}, 'unknown'),
])
def test_authorship_only_from_explicit_declaration(frontmatter, expected):
    assert obsidian_vault.authorship(frontmatter) == expected


def make_vault(tmp_path, notes, nest=('deep-' * 30,)):
    vault = tmp_path.joinpath(*nest, 'vault')
    (vault / '.obsidian').mkdir(parents=True)
    for name, text in notes.items():
        (vault / name).write_text(text, encoding='utf-8')
    root = tmp_path / 'store'
    root.mkdir(mode=0o700)
    return vault, root


def obsidian_tiers(root):
    store = EventStore(root)
    try:
        return {row[0] for row in store.db.execute("SELECT tier FROM event WHERE fid LIKE 'obsidian:%'")}
    finally:
        store.close()


def test_one_query_labels_all_three_obsidian_notes(monkeypatch):
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    with tempfile.TemporaryDirectory(prefix='cm-', dir='/tmp' if os.path.isdir('/tmp') else None) as directory:
        vault, root = make_vault(Path(directory), HARBOR, nest=())
        assert init_cmd._build_live_cards(root, [vault])['notes'] == 3
        answer = mcp_server.Server(root, local_unsigned=True).memory_ask('where is harbor?')
        for name, label in LABELS:
            quote = HARBOR[name].splitlines()[-1]
            assert f'- "{quote}" ({vault.resolve() / name}:5) [author: {label}]' in answer
        assert 'T0_OWNER' not in answer and 'owner_attested' not in answer
        assert {str(vault.resolve() / name) + ':5' for name in HARBOR} <= set(usage.extract_cited_refs(answer))
        assert obsidian_tiers(root) == {1}


def test_long_nested_paths_keep_full_label_and_citation(tmp_path, monkeypatch):
    vault, root = make_vault(tmp_path, NOTES)
    assert len(str(vault)) > 200
    assert init_cmd._build_live_cards(root, [vault])['notes'] == 3
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    server = mcp_server.Server(root, local_unsigned=True)
    for (name, label), project in zip(LABELS, ('alder', 'birch', 'cedar')):
        answer = server.memory_ask(f'where is {project}?')
        quote = NOTES[name].splitlines()[-1]
        assert f'- "{quote}" ({vault.resolve() / name}:5) [author: {label}]' in answer
        assert 'T0_OWNER' not in answer and 'owner_attested' not in answer
        cite = str(vault.resolve() / name) + ':5'
        assert (cite in usage.extract_cited_refs(answer)) == (len(cite) <= usage.MAX_CITE_LEN)
        assert len(answer.split()) <= 180
    assert obsidian_tiers(root) == {1}


def test_usage_reads_labeled_card_citations():
    text = '- "Status: done" (/v/a.md:5) [author: agent]\n- "Status: open" (/v/b.md:7)\n'
    assert [m[1] for m in usage._HOOK_CARD_CITE_RE.finditer(text)] == ['/v/a.md:5', '/v/b.md:7']


def test_changed_note_relabels_without_stale_label(tmp_path, monkeypatch):
    monkeypatch.setenv('COLDMEMORY_NO_USAGE_LOG', '1')
    vault, root = make_vault(tmp_path, {'Harbor Skill.md': NOTES['Harbor Skill.md']})
    note = vault / 'Harbor Skill.md'
    init_cmd._build_live_cards(root, [vault])
    note.write_text(NOTES['Harbor Skill.md'].replace('generator: obsidian-skills', 'authorship: mixed'), encoding='utf-8')
    init_cmd._build_live_cards(root, [vault])
    answer = mcp_server.Server(root, local_unsigned=True).memory_ask('where is birch?')
    assert re.search(r'\(.*Harbor Skill\.md:5\) \[author: unknown\]', answer)
    assert '[author: agent]' not in answer
