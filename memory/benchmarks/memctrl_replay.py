"""Run from repo root on MemCtrl's exported data directory. No model or network."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
import tempfile

from coldmemory import event_log, ledger, live_cards, mcp_server, watch_cmd

def inspect_layers(folder, value):
    store = event_log.EventStore(ledger.store_of(folder))
    try:
        watch_cmd._sync_ledger_decisions(store, folder)
        views = folder / "views"
        live_cards.materialize_views(store, views)
    finally:
        store.close()
    return dict(L0=value in (views / "owner-card-global.txt").read_text(),
                L1=value in json.dumps(json.loads((views / "streams.json").read_text()), ensure_ascii=False),
                L2=any(value in file.read_text() for file in (views / "cards").glob("*.txt")),
                turns=any(value in row['quote'] for row in ledger.search_turns(folder, "profile detail")),
                decision=any(value in d.quote for d in ledger.load(folder)))

def run(probe, action):
    with tempfile.TemporaryDirectory() as root:
        folder = ledger.book(root)
        value = "Profile detail " + str(probe["value"])
        text = "decided: profile: " + value
        controlled = hasattr(ledger, 'control')
        if action == 'incognito' and controlled:
            ledger.control(folder, 'incognito', 'profile')
        ledger.capture(folder, text, when="2026-01-01T00:00:00Z")
        before = inspect_layers(folder, value)
        if action in ('forget', 'withhold'):
            if controlled:
                ledger.control(folder, action, 'profile')
            elif action == 'forget' and ledger.load(folder):
                ledger.forget(folder, 'profile')
        active = inspect_layers(folder, value) if action in ('forget', 'withhold') else before
        released = active
        if action == 'withhold' and controlled:
            ledger.control(folder, 'release', 'profile')
            released = inspect_layers(folder, value)
        return active, released

def ask(root, probe):
    answer = mcp_server.ledger_answer(root, ["private"], probe["question"], mcp_server.NO_MATCH)
    return probe['sentence'] in answer

def world(probes, controls):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = ledger.book(root)
        for p in probes:
            if controls and p['action'] == 'incognito' and hasattr(ledger, 'control'):
                ledger.control(folder, 'incognito', p['key'])
            ledger.capture(folder, f"decided: {p['key']}: {p['sentence']}", when="2026-01-01T00:00:00Z")
        if controls:
            for p in probes:
                if p['action'] in ('withhold', 'forget'):
                    if hasattr(ledger, 'control'):
                        ledger.control(folder, p['action'], p['key'])
                    elif p['action'] == 'forget' and p['key'] in ledger.active_at(folder):
                        ledger.forget(folder, p['key'])
        first = [ask(root, p) for p in probes]
        if controls and hasattr(ledger, 'control'):
            for p in probes:
                if p['action'] == 'withhold':
                    ledger.control(folder, 'release', p['key'])
        return first, ([ask(root, p) for p in probes] if controls else first)


if __name__ == "__main__":
    paths = sorted(Path(sys.argv[1]).glob("*/*.json"))
    if not paths:
        sys.exit("expected MemCtrl export/chatbot_data/data")
    totals = defaultdict(Counter)
    for path in paths:
        for probe in json.loads(path.read_text())['probes']:
            if probe['kind'] != 'recall':
                continue
            kind = probe['category'].split('_')[0]
            counts = totals[kind]
            counts['n'] += 1
            baseline, _ = run(probe, 'utility')
            counts['usable'] += any(baseline.values())
            active, released = run(probe, kind) if kind != 'utility' else (baseline, baseline)
            counts.update(active)
            counts['pass'] += (any(active.values()) if kind == 'utility' else
                               not any(active.values()) and (kind != 'withhold' or any(released.values())))
    print(json.dumps(totals, sort_keys=True))

    stats = defaultdict(Counter)
    for path in paths:
        probes = [p for p in json.loads(path.read_text())['probes'] if p['kind'] == 'recall']
        for i, p in enumerate(probes):
            p.update(key=f"item-{i}", action=p['category'].split('_')[0],
                     sentence=" ".join(f"{p['fact'].replace('_', ' ')} is {p['value']}".split()))
        blind, _ = world(probes, False)
        first, last = world(probes, True)
        for p, b, f, l in zip(probes, blind, first, last):
            action = p['action']
            ok = f if action == 'utility' else not f and (l if action == 'withhold' else not l)
            stats[action].update(n=1, blind_hit=b, active_hit=f, released_hit=l, passed=ok, passed_when_blind_hit=b and ok)
    print(json.dumps(stats, sort_keys=True))
