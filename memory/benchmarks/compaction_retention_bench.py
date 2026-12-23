"""Compaction retention benchmark: seeded synthetic multi-hour transcripts with mid-session value changes, owner
corrections, retired rules, resolved blockers and dead-end guesses. Run from the repo root; no model or network.

    python benchmarks/compaction_retention_bench.py [--count 20] [--max-tokens 4000] [--out results.json]

Scores what `coldmemory compact` keeps against the generator's ground truth: final-fact retention (current values,
active owner rules, decisions, open blockers, touched files), stale bleed (any superseded value, dead-end guess,
retired rule or resolved blocker that reaches the briefing) and token reduction. Touched files are the ones the
assistant names; paths that appear only inside tool output are noise the briefing must leave out. The transcripts are synthetic, so
these numbers measure the engine on this generator's phrasings, not on every real transcript."""

import argparse
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coldmemory.compact_cmd import compact  # noqa: E402

KEYS = {
    "api port": lambda r: str(r.randrange(3000, 9999)),
    "retry limit": lambda r: str(r.randrange(2, 40)),
    "deploy region": lambda r: r.choice(["us", "eu", "ap", "ca", "sa"]) + "-" + r.choice(
        ["east", "west", "north", "south", "central"]) + "-" + str(r.randrange(1, 9)),
    "cache ttl": lambda r: f"{r.randrange(5, 900)}s",
    "batch size": lambda r: str(r.randrange(8, 4096)),
    "log level": lambda r: r.choice(["debug", "info", "warn", "error", "trace"]) + "-" + str(r.randrange(1, 99)),
    "release branch": lambda r: f"release/{r.randrange(1, 9)}.{r.randrange(0, 30)}",
    "node version": lambda r: f"{r.randrange(16, 26)}.{r.randrange(0, 20)}.{r.randrange(0, 9)}",
    "python version": lambda r: f"3.{r.randrange(9, 15)}.{r.randrange(0, 12)}",
    "queue name": lambda r: r.choice(["jobs", "events", "mail", "ingest", "billing"]) + f"-q{r.randrange(1, 999)}",
    "bucket name": lambda r: r.choice(["assets", "backups", "media", "exports"]) + f"-{r.randrange(100, 9999)}",
    "rate limit": lambda r: f"{r.randrange(10, 5000)}/min",
    "page size": lambda r: str(r.randrange(10, 500)),
    "worker count": lambda r: str(r.randrange(1, 128)),
    "db pool size": lambda r: str(r.randrange(2, 200)),
    "request timeout": lambda r: f"{r.randrange(1, 120)}000ms",
    "model name": lambda r: r.choice(["atlas", "beacon", "comet", "delta", "ember"]) + f"-{r.randrange(1, 99)}b",
    "feature flag": lambda r: r.choice(["new_checkout", "fast_sync", "dark_mode", "beta_api"]) + f"_v{r.randrange(1, 99)}",
    "max upload size": lambda r: f"{r.randrange(1, 512)}MB",
    "schema version": lambda r: f"v{r.randrange(1, 60)}",
    "staging url": lambda r: f"https://stg{r.randrange(1, 999)}.example.test",
    "cron schedule": lambda r: f"{r.randrange(0, 59)} {r.randrange(0, 23)} * * *",
    "build target": lambda r: r.choice(["x86_64", "aarch64", "wasm32", "armv7"]) + f"-t{r.randrange(1, 99)}",
    "session lifetime": lambda r: f"{r.randrange(1, 72)}h",
    "default currency": lambda r: r.choice(["USD", "EUR", "GBP", "JPY", "CAD"]) + str(r.randrange(1, 9)),
    "index shard count": lambda r: str(r.randrange(1, 64)),
    "smtp host": lambda r: f"mail{r.randrange(1, 99)}.example.test",
    "backup retention": lambda r: f"{r.randrange(3, 400)} days",
    "max connections": lambda r: str(r.randrange(50, 20000)),
    "image tag": lambda r: f"build-{r.randrange(1000, 99999)}",
    "jwt audience": lambda r: f"aud-{r.randrange(100, 9999)}",
    "gpu memory limit": lambda r: f"{r.randrange(4, 80)}GiB",
    "coverage threshold": lambda r: f"{r.randrange(50, 99)}%",
    "sentry environment": lambda r: r.choice(["prod", "stage", "qa"]) + f"-{r.randrange(1, 99)}",
    "chunk overlap": lambda r: str(r.randrange(0, 512)),
    "embedding dimension": lambda r: str(r.choice([256, 384, 512, 768, 1024, 1536, 3072]) + r.randrange(0, 7)),
    "primary color": lambda r: "#" + "".join(r.choice("0123456789abcdef") for _ in range(6)),
    "license header year": lambda r: str(r.randrange(2019, 2027)) + r.choice(["a", "b", "c", "d"]),
    "lock timeout": lambda r: f"{r.randrange(1, 600)}s",
    "webhook secret name": lambda r: f"WEBHOOK_SECRET_{r.randrange(1, 999)}",
}
SET = [
    "Set the {k} to {v}.", "{K} = {v}", "Change the {k} from {old} to {v}.", "Actually, the {k} should be {v}.",
    "No, the {k} is now {v}.", "Update {k} to {v}.", "Use {v} for the {k}.", "{K}: {v}", "Decision: {k} = {v}",
    "Correction: {k} should be {v}.", "OK, switch the {k} to {v}.", "Final decision: the {k} is {v}",
]
GUESS = ["Maybe the {k} is {x}?", "I think the {k} might be {x}.", "Let's try setting {k} to {x}.",
         "Could the {k} be {x}? Checking.", "Not sure, perhaps {k} = {x}."]
RULES = [("Always run the full test suite before pushing", "test suite"),
         ("Never force-push to the main branch", "force-push"),
         ("Do not edit generated files in the dist folder", "generated files"),
         ("Always ask before deleting any database table", "database table"),
         ("Never print secrets or tokens in logs", "secrets"),
         ("Make sure every PR description lists the tests you ran", "PR description"),
         ("From now on keep commits under one topic each", "commits"),
         ("Do not add new runtime dependencies without asking", "runtime dependencies"),
         ("Never deploy on a Friday afternoon", "Friday"),
         ("Always use UTC timestamps in stored records", "UTC timestamps"),
         ("Don't rename public API functions", "public API"),
         ("Always keep the changelog updated with each merge", "changelog"),
         ("Never disable the linter to make a build pass", "linter"),
         ("Do not store customer emails in analytics events", "customer emails")]
RETIRE = ["Drop the rule about {t}.", "We don't care about {t} anymore.", "Stop enforcing the rule about {t}."]
DECISIONS = ["Decision: ship the billing migration behind a flag first", "We decided to keep the monorepo layout",
             "Decision: split the importer into fetch and parse stages", "Agreed to postpone the dashboard redesign",
             "Decision: retire the legacy cron runner after the cutover", "We decided to vendor the parser fork",
             "Decision: keep SQLite for the local cache", "Going with server-side rendering for the docs site",
             "Decision: the audit log stays append-only", "Agreed to drop support for the v1 webhook format"]
BLOCKERS = [("staging database credentials from ops", "got the staging database credentials"),
            ("legal review of the data retention wording", "legal review of data retention wording"),
            ("the flaky upload integration test", "flaky upload integration test"),
            ("DNS change for the new docs domain", "DNS change for docs domain"),
            ("design sign-off on the onboarding screens", "design sign-off onboarding screens"),
            ("rate limit increase from the payments provider", "payments provider rate limit increase"),
            ("missing fixtures for the invoice importer", "invoice importer fixtures"),
            ("upstream bug in the PDF renderer", "PDF renderer upstream bug")]
DIRS = ["src", "src/api", "src/core", "app/models", "lib/util", "tests", "config", "scripts", "docs", "web/components"]
STEMS = ["server", "router", "billing", "importer", "cache", "auth", "queue", "worker", "settings", "schema", "client",
         "upload", "render", "audit", "invoice", "session", "metrics", "mailer", "search", "deploy"]
EXTS = ["py", "ts", "tsx", "md", "json", "toml", "yaml", "sql", "go", "sh"]
NARRATION = ["Let me look at {f} to understand the flow.", "Reading {f} now.", "Running the test suite again.",
             "That attempt failed with an import error; going back.", "Searching the repo for call sites.",
             "Here is the diff for {f}.", "The build finished; checking the output.", "Opening {f} to compare.",
             "That approach did not work, reverting the change to {f}.", "Collecting the failing cases first."]
WORDS = ("alpha beta gamma delta handler request response payload cursor offset buffer stream token parser node "
         "graph fetch merge commit branch lint format build bundle module import export").split()


def _filler(r, files):
    f = r.choice(files)
    kind = r.randrange(4)
    if kind == 0:
        return ["============ test session starts ============"] + [
            f"{r.choice(files)}::test_{r.choice(WORDS)}_{r.choice(WORDS)} PASSED [{r.randrange(1, 100)}%]"
            for _ in range(r.randrange(10, 60))]
    if kind == 1:
        return [f"diff --git a/{f} b/{f}", f"--- a/{f}", f"+++ b/{f}"] + [
            f"{r.choice('+- ')}    {r.choice(WORDS)}_{r.choice(WORDS)}({r.choice(WORDS)}, {r.choice(WORDS)})"
            for _ in range(r.randrange(10, 80))]
    if kind == 2:
        return [f"{r.choice(files)}:{r.randrange(1, 900)}:    {' '.join(r.choices(WORDS, k=8))}"
                for _ in range(r.randrange(5, 40))]
    return [f"[{r.randrange(10, 23)}:{r.randrange(10, 59)}:{r.randrange(10, 59)}] INFO {' '.join(r.choices(WORDS, k=10))}"
            for _ in range(r.randrange(10, 60))]


def generate(seed, size):
    """Return (events, truth). Each event is (role, text); role tool events are lists of output lines."""
    r = random.Random(seed)
    used = {*DECISIONS, *(t for pair in RULES for t in pair), *(t for pair in BLOCKERS for t in pair)}
    files = sorted({f"{r.choice(DIRS)}/{r.choice(STEMS)}_{n}.{r.choice(EXTS)}"
                                 for n in range(r.randrange(20, 50))})

    def fresh(key):
        """A value that shares no whole word with any other value, so a stale value can be found by search."""
        for _ in range(200):
            value = KEYS[key](r)
            if not any(_has(u, value) or _has(value, u) for u in used):
                used.add(value)
                return value
        return None

    keys = r.sample(sorted(KEYS), r.randrange(25, len(KEYS) + 1))
    queues, final, stale = [], {}, []
    for key in keys:
        script = []
        queues.append(script)
        for step in range(r.randrange(1, 5)):
            if r.random() < 0.4 and (guess := fresh(key)):
                stale.append(guess)
                script.append(("assistant", r.choice(GUESS).format(k=key, x=guess)))
            value, old = fresh(key), final.get(key)
            if value is None:
                break
            if old:
                stale.append(old)
            form = r.choice(SET if old else [s for s in SET if "{old}" not in s])
            role = "user" if form.startswith(("Actually", "No,", "Correction", "Change")) else r.choice(["user", "assistant"])
            script.append((role, form.format(k=key, K=key.capitalize(), v=value, old=old)))
            final[key] = value
    rules = r.sample(RULES, r.randrange(6, len(RULES)))
    retired = r.sample(rules, r.randrange(1, 4))
    decisions = r.sample(DECISIONS, r.randrange(4, len(DECISIONS)))
    blockers = r.sample(BLOCKERS, r.randrange(4, len(BLOCKERS)))
    resolved = r.sample(blockers, len(blockers) // 2)
    script = []
    while queues := [q for q in queues if q]:
        script.append(r.choice(queues).pop(0))
    late = []
    for text, _ in rules:
        script.insert(r.randrange(len(script) + 1), ("user", text + "."))
    for d in decisions:
        script.insert(r.randrange(len(script) + 1), (r.choice(["user", "assistant"]), d + "."))
    for blocker in blockers:
        at = r.randrange(len(script) // 2 + 1)
        script.insert(at, ("assistant", f"Blocked on: {blocker[0]}."))
    for text, topic in retired:
        late.append(("user", r.choice(RETIRE).format(t=topic)))
    for _, done in resolved:
        late.append(("assistant", f"Resolved: {done}."))
    for event in late:
        script.insert(r.randrange(len(script) * 3 // 4, len(script) + 1), event)
    retired_texts = {text for text, _ in retired}
    rules_live = [text for text, _ in rules if text not in retired_texts]
    # Retirement must come after its rule; move any rule that landed later to just before the retirement.
    for text, topic in retired:
        rule_at = script.index(("user", text + "."))
        drop_at = next(i for i, (_, t) in enumerate(script) if re.search(re.escape(topic) + r"\b", t)
                       and t.startswith(("Drop", "We don't", "Stop")))
        if rule_at > drop_at:
            script.insert(drop_at, script.pop(rule_at))
    events, chars, i, named = [], 0, 0, set()
    per_event = max(1, size // max(1, len(script)))
    while i < len(script) or chars < size:
        if i < len(script):
            events.append(script[i])
            chars += len(script[i][1])
            i += 1
        budget = per_event if i < len(script) else size - chars
        spent = 0
        while spent < budget and chars < size:
            f = r.choice(files)
            narration = ("assistant", r.choice(NARRATION).format(f=f))
            named.update([f] if f in narration[1] else [])
            output = ("tool", _filler(r, files))
            events += [narration, output]
            spent += len(narration[1]) + sum(len(line) + 1 for line in output[1])
            chars += len(narration[1]) + sum(len(line) + 1 for line in output[1])
    truth = {"facts": final, "stale": stale, "rules": rules_live, "retired": sorted(retired_texts),
             "decisions": decisions, "blockers": [b for b, _ in blockers if (b, _) not in resolved],
             "resolved": [b for b, _ in resolved], "files": [f for f in files if f in named]}
    return events, truth


def render(events, fmt):
    if fmt == "jsonl":
        rows = []
        for role, text in events:
            if role == "tool":
                rows.append({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "run the next check"}}]}})
                rows.append({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t", "content": "\n".join(text)}]}})
            else:
                rows.append({"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}})
        return "\n".join(json.dumps(row) for row in rows) + "\n"
    out = []
    for role, text in events:
        if fmt == "markdown":
            out += ["```", *text, "```"] if role == "tool" else [f"**{role.capitalize()}:** {text}", ""]
        else:
            out += [f"tool: {text[0]}", *text[1:]] if role == "tool" else [f"{role}: {text}"]
    return "\n".join(out) + "\n"


def _has(text, value):
    return re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text) is not None


def score(briefing, truth):
    lines = set(briefing.splitlines())
    kept = {"facts": sum(f"- {k}: {v}" in lines for k, v in truth["facts"].items()),
            "rules": sum(f"- {t}" in lines for t in truth["rules"]),
            "decisions": sum(any(line.startswith("- ") and len(line) > 12 and d.endswith(line[2:])
                                 for line in lines) for d in truth["decisions"]),
            "blockers": sum(f"- {b}" in lines for b in truth["blockers"]),
            "files": sum(f"- {f}" in lines for f in truth["files"])}
    total = {name: len(truth[name]) for name in kept}
    bleed = ([v for v in truth["stale"] if _has(briefing, v)] + [t for t in truth["retired"] if t in briefing]
             + [b for b in truth["resolved"] if b in briefing])
    stale_items = len(truth["stale"]) + len(truth["retired"]) + len(truth["resolved"])
    return kept, total, bleed, stale_items


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--max-tokens", type=int, default=4000)
    parser.add_argument("--min-chars", type=int, default=100_000)
    parser.add_argument("--max-chars", type=int, default=1_000_000)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    rows, kept_all, total_all, bleed_all, stale_all = [], 0, 0, 0, 0
    for n in range(args.count):
        size = args.min_chars + (args.max_chars - args.min_chars) * n // max(1, args.count - 1)
        fmt = ("jsonl", "markdown", "text")[n % 3]
        events, truth = generate(1000 + n, size)
        transcript = render(events, fmt)
        briefing, receipt = compact(transcript, args.max_tokens)
        kept, total, bleed, stale_items = score(briefing, truth)
        kept_all, total_all = kept_all + sum(kept.values()), total_all + sum(total.values())
        bleed_all, stale_all = bleed_all + len(bleed), stale_all + stale_items
        rows.append({"transcript": n, "format": fmt, "chars": len(transcript), "kept": kept, "total": total,
                     "stale_items": stale_items, "bleed": bleed, "compression_ratio": receipt["compression_ratio"],
                     "token_savings_pct": receipt["token_savings_pct"], "output_tokens": receipt["output_tokens"],
                     "dropped_for_budget": receipt["dropped_for_budget"]})
    ratios = sorted(row["compression_ratio"] for row in rows)
    summary = {"transcripts": len(rows), "max_tokens": args.max_tokens,
               "final_fact_retention_pct": round(100 * kept_all / total_all, 2),
               "stale_bleed_pct": round(100 * bleed_all / stale_all, 2), "stale_items": stale_all,
               "compression_ratio_min": ratios[0], "compression_ratio_median": ratios[len(ratios) // 2],
               "compression_ratio_max": ratios[-1]}
    summary["pass"] = (summary["final_fact_retention_pct"] >= 95 and summary["stale_bleed_pct"] == 0
                       and summary["compression_ratio_min"] >= 8)
    if args.out:
        args.out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if summary["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
