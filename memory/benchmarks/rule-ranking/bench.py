"""Do the right standing rules reach the agent? Offline: no model, no network, a throwaway vault.

Builds the vault in vault.json (or --vault FILE), sends every prompt through the real `coldmemory hook` entry point
at each budget, and reads the rule text that came back. Two delivery paths are measured: `live` (views are up to
date) and `fallback` (a rule file changed since the last sync, or no watcher ran).

    python3 benchmarks/rule-ranking/bench.py [--vault FILE] [--json OUT] [--misses]
"""
import argparse
import contextlib
import io
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

BUDGETS = (400, 600, 900)
PATHS = ('live', 'fallback')


def said(body):
    """The sentence a rule file states, without its label."""
    if not body.startswith('file:'):
        return body
    return re.search(r'\*\*Rule:\*\* (.*)', body)[1]


def build(root, vault, now):
    """Write rules in a fixed shuffled order, so being new never helps a rule, then publish the live views."""
    from coldmemory import ledger, owner_memory, watch_cmd
    from coldmemory.event_log import EventStore

    store = root / 'store'
    folder = ledger.book(store, 'private')
    rules = owner_memory.rules_folder(folder)
    clock = now - timedelta(days=40)

    def decide(where, key, quote, when, **window):
        ledger.decide(where, key, quote, source='owner', author='owner', decided=when.isoformat(), **window)
    for n, (key, state, quote) in enumerate(vault['stale']):
        when = clock - timedelta(days=30 - n)
        decide(rules, key, quote, when, **(
            dict(valid_from=when.isoformat(), valid_until=(when + timedelta(days=9)).isoformat()) if state == 'expired' else {}))
    order = list(vault['rules'])
    random.Random(7).shuffle(order)
    for n, (key, _, _, body) in enumerate(order):
        when = clock + timedelta(hours=20 * n)
        if body.startswith('file:'):
            path = rules / f'{key}.md'
            path.write_text(f'---\nkey: {key}\ndecided: {when.isoformat()}\nauthor: owner\nsource: hand-written\n---\n' + body[5:])
            path.chmod(0o600)
        else:
            decide(rules, key, body, when)
    for n, (key, quote) in enumerate(vault['decisions']):
        decide(folder, key, quote, now - timedelta(days=3 + n))
    events = EventStore(store)
    try:
        events.checkpoint(dict(fid='bench'), [
            dict(eid=f'{stream}-{n}', fid='bench', native_id=f'{stream}-{n}', revision='1', tier=2, kind='milestone',
                 event_time=(now - timedelta(days=n, minutes=7)).isoformat(), ref=dict(stream_id=stream), text=text)
            for stream, lines in vault['streams'].items() for n, text in enumerate(lines)])
    finally:
        events.close()
    watch_cmd._live_views_pass(dict(folder=folder, db=root / 'absent.sqlite', roots=()), 0)
    for name in [*vault['projects'], 'elsewhere']:
        (root / 'projects' / name).mkdir(parents=True)
    return store, folder


def hook(store, prompt, cwd, session, budget):
    from coldmemory import hook_cmd
    event = json.dumps(dict(hook_event_name='UserPromptSubmit', prompt=prompt, session_id=session, cwd=str(cwd)))
    argv = ['--store', str(store), '--format', 'codex', '--local-unsigned', '--no-capture', '--max-tokens', str(budget)]
    out = io.StringIO()
    with mock.patch.object(sys, 'stdin', io.StringIO(event)), contextlib.redirect_stdout(out):
        started = time.perf_counter()
        code = hook_cmd.main(argv)
        took = (time.perf_counter() - started) * 1000
    if code:
        raise RuntimeError(f'hook failed on {prompt!r}')
    raw = out.getvalue()
    return json.loads(raw)['hookSpecificOutput']['additionalContext'] if raw.strip() else '', took


def shown(packet, texts):
    """Keys whose own words (the first 40 characters, unlabelled) are in the rule lines of the packet."""
    lines = ' \n'.join(line for line in packet.splitlines() if line.startswith('- '))
    return {key for key, text in texts.items() if text[:40] in lines}


def share(part, whole):
    return round(100 * part / whole, 1) if whole else 0.0


def run(vault):
    from coldmemory.push import tokens
    kind = {key: scope for key, scope, _, _ in vault['rules']}
    hard = {key for key, _, flag, _ in vault['rules'] if flag}
    texts = {key: said(body) for key, _, _, body in vault['rules']}
    old = {f'{key}/{state}': quote for key, state, quote in vault['stale']}
    report, misses = {}, []
    with tempfile.TemporaryDirectory(prefix='rule-ranking-') as name, mock.patch.dict(
            os.environ, dict(XDG_STATE_HOME=f'{name}/state', COLDMEMORY_NO_USAGE_LOG='1', HOME=name)):
        os.environ.pop('COLD_ALLOWED_SCOPES', None)
        root = Path(name)
        store, folder = build(root, vault, datetime.now(timezone.utc).replace(microsecond=0))
        for path in PATHS:
            if path == 'fallback':
                later = time.time() + 5
                os.utime(folder / 'rules' / f"{vault['rules'][0][0]}.md", (later, later))
            for budget in BUDGETS:
                rows = []
                for n, (category, project, prompt, targets) in enumerate(vault['prompts']):
                    cwd, session = root / 'projects' / (project or 'elsewhere'), f'{path}-{budget}-{n}'
                    hook(store, 'hello there', cwd, session, budget)
                    packet, took = hook(store, prompt, cwd, session, budget)
                    seen = shown(packet, texts)
                    rows.append(dict(category=category, targets=targets, seen=seen, tokens=tokens(packet), ms=took,
                                     stale=len(shown(packet, old))))
                    misses += [dict(path=path, budget=budget, category=category, prompt=prompt, rule=key,
                                    hard=key in hard, named=key in packet)
                               for key in targets if key not in seen]
                wanted = [(row['category'], key, key in row['seen']) for row in rows for key in row['targets']]
                safety = [hit for _, key, hit in wanted if key in hard]
                generic = [kind[key] for row in rows if row['category'] == 'generic' for key in row['seen']]
                times = sorted(row['ms'] for row in rows)
                report[f'{path}/{budget}'] = dict(
                    recall=share(sum(hit for _, _, hit in wanted), len(wanted)),
                    **{name: share(sum(hit for c, _, hit in wanted if c == name), sum(c == name for c, _, _ in wanted))
                       for name in ('explicit', 'indirect', 'multi')},
                    safety_miss=share(safety.count(False), len(safety)),
                    noise=share(sum(k not in ('global', 'task') for k in generic), len(generic)),
                    global_shown=round(sum(k == 'global' for k in generic) / sum(r['category'] == 'generic' for r in rows), 1),
                    rules_shown=round(statistics.mean(len(row['seen']) for row in rows), 1),
                    stale=sum(row['stale'] for row in rows),
                    over_budget=sum(row['tokens'] > budget for row in rows),
                    max_tokens=max(row['tokens'] for row in rows),
                    p50_ms=round(statistics.median(times), 1), p95_ms=round(times[int(.95 * len(times))], 1))
    return report, misses


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--vault', type=Path, default=HERE / 'vault.json')
    parser.add_argument('--json', type=Path)
    parser.add_argument('--misses', action='store_true')
    args = parser.parse_args(argv)
    report, misses = run(json.loads(args.vault.read_text()))
    columns = list(next(iter(report.values())))
    print('| path/budget | ' + ' | '.join(columns) + ' |\n|' + ' --- |' * (len(columns) + 1))
    for name, row in report.items():
        print(f'| {name} | ' + ' | '.join(str(row[c]) for c in columns) + ' |')
    if args.misses:
        for miss in misses:
            print(json.dumps(miss))
    if args.json:
        args.json.write_text(json.dumps(dict(report=report, misses=misses), indent=1) + '\n')


if __name__ == '__main__':
    main()
