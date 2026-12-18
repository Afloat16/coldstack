import concurrent.futures, os, pathlib, queue, shutil, subprocess, sys, tempfile, xml.etree.ElementTree as ET
MUTATIONS = [
    ("incognito turn saved", "coldmemory/ledger.py", "if skip_capture(rules, text) or blocked(rules, row.get", "if blocked(rules, row.get"),
    ("withheld event still visible", "coldmemory/memory_control.py", "state = 2 if hidden_event", "state = 0 if hidden_event"),
    ("release restores forgotten keys", "coldmemory/memory_control.py", 'if not old or old["mode"] != "withhold":', 'if not old:'),
    ("controlled turn still searchable", "coldmemory/ledger.py", 'and not blocked(rules, row["quote"])', ''),

    ("password value not redacted", "coldmemory/redact.py", '            text = pattern.sub(lambda m: m["keep"] + MARK + "\\n" * m.group()[len(m["keep"]):].count("\\n"), text)\n', "            pass\n"),
    ("changed bundle file accepted", "coldmemory/cartridge_spec.py", "and sha256_file(path / name) != digest:", "and False:"),
    ("unexpected bundle file accepted", "coldmemory/cartridge_spec.py", "found != expected | {\"SHA256SUMS\"} or ", ""),
    ("edited file reported as unchanged", "coldmemory/verifier.py", "\"current\" if then[\"sha256\"] == note.sha256 else \"current, changed since compile\"", "\"current\""),
    ("changed file on disk trusted", "coldmemory/verifier.py", "if data is None or hashlib.sha256(data).hexdigest() != note.sha256:", "if data is None:"),
    ("linked line holding a query term skipped", "coldmemory/multihop_retriever.py", "                if not found and preferred in unscored:\n", "                if preferred in unscored:\n"),
    ("stale note not replaced", "coldmemory/verifier.py", "if notes[k].sections] if note.stale else []", "if notes[k].sections] if False else []"),
    ("brief scope outside the allowlist served", "coldmemory/__main__.py", "any(name not in configured.split(\",\")", "any(False"),
    ("superseded note kept in the brief", "coldmemory/mcp_server.py", "return not note.stale and", "return True or"),
    ("hook overrides the launcher scope allowlist", "coldmemory/hooks_snippet.py",
     'f"PYTHONPATH={root}", python,', 'f"PYTHONPATH={root}", f"COLD_ALLOWED_SCOPES={scope}", python,'),
    ("signed supersession ignored by the brief", "coldmemory/mcp_server.py",
     ' and not engine.bundle.graph.get(note.key, {}).get("superseded_by")', ""),
    ("fenced example quoted as a rule", "coldmemory/mcp_server.py", "                fence = \"\"\n            continue\n", "                fence = \"\"\n"),
    ("brief builds the search index", "coldmemory/mcp_server.py", "_guarded(engine, engine.corpus.refresh)", "_guarded(engine, engine.refresh)"),
    ("brief served without re-reading disk", "coldmemory/mcp_server.py", "_guarded(engine, engine._reread, sorted(keys)) and not engine.corpus.returned()", "True"),
    ("session secret copied into a note", "coldmemory/sessions.py", "body = scrub(text[:MAX_TEXT])", "body = text[:MAX_TEXT]"),
    ("session replay appends a duplicate", "coldmemory/sessions.py", "note.truncate(part_bytes)\n    note.seek(part_bytes)\n", "note.seek(0, 2)\n"),
    ("session reread from the start", "coldmemory/sessions.py", "stream.seek(offset)", "stream.seek(0)"),
    ("dated sessions dropped as versions of one note", "coldmemory/verifier.py", "if all(entries) and entries[0] != entries[1]:", "if False:"),
    ("quote under Stale notes counted as current", "coldmemory/citations.py", "m.start() < stale_from and ", ""),
]

FIRST = {
    "incognito turn saved": "tests/test_control_directives.py",
    "withheld event still visible": "tests/test_memory_control.py",
    "release restores forgotten keys": "tests/test_memory_control.py",
    "controlled turn still searchable": "tests/test_memory_control.py",
    "password value not redacted": "tests/test_adversarial_ingest.py",
    "changed bundle file accepted": "tests/test_coldmemory.py::test_damaged_bundle_is_refused",
    "unexpected bundle file accepted": "tests/test_coldmemory.py::test_damaged_bundle_is_refused",
    "edited file reported as unchanged": "tests/test_coldmemory.py::test_rewrite_with_the_same_size_and_mtime_is_noticed",
    "changed file on disk trusted": "tests/test_coldmemory.py::test_throttled_walk_still_drops_a_rewritten_or_deleted_cited_note",
    "linked line holding a query term skipped":
        "tests/test_coldmemory.py::test_line_choice_that_skips_unmatched_lines_matches_scoring_every_line",
    "stale note not replaced": "tests/test_brief_allocation.py",
    "brief scope outside the allowlist served": "tests/test_l0_brief.py",
    "superseded note kept in the brief": "tests/test_disk_index.py::test_live_supersedes_in_brief_before_search_rebuild",
    "hook overrides the launcher scope allowlist": "tests/test_l0_brief.py",
    "signed supersession ignored by the brief": "tests/test_l0_brief.py::test_signed_supersession_holds_when_the_successor_is_deleted",
    "fenced example quoted as a rule": "tests/test_l0_brief.py",
    "brief builds the search index": "tests/test_disk_index.py::test_brief_only_caller_without_disk_index_preserves_note_cache",
    "brief served without re-reading disk":
        "tests/test_l0_brief.py::test_a_cited_file_deleted_while_the_brief_rereads_it_leaves_the_brief",
    "session secret copied into a note": "tests/test_sessions.py",
    "session replay appends a duplicate": "tests/test_sessions.py",
    "session reread from the start": "tests/test_sessions.py",
    "dated sessions dropped as versions of one note": "tests/test_brief_allocation.py",
    "quote under Stale notes counted as current": "tests/test_brief_allocation.py",
}

COPY_IGNORE = shutil.ignore_patterns(".git", ".worktrees", "__pycache__", ".pytest_cache", ".venv", "venv", ".cold", "*.cold", ".scratch", "build", "dist", "*.egg-info", "mutation-check-*",
                                     ".env", ".env.*", "*.gguf", "*.safetensors", "*.bin", "*.pt", ".DS_Store")


def run_tests(tree, env, report, basetemp, *tests):
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-x", f"--junitxml={report}",
         f"--basetemp={basetemp}", *tests],
        cwd=tree,
        capture_output=True,
        text=True,
        env=env,
    )
    failures = errors = 0
    if report.is_file():
        root = ET.fromstring(report.read_text(encoding="utf-8"))
        failures = len(root.findall(".//testcase/failure"))
        errors = len(root.findall(".//testcase/error"))
    return run, failures, errors


def run_mutation(job, trees, tmp_dir, env):
    """Try the tests known to catch this mutation first. Only a miss there runs the whole suite, which decides."""
    idx, (name, rel, old, new) = job
    tree = trees.get()
    try:
        path = tree / rel
        if not path.resolve().is_relative_to(tree.resolve()):
            raise RuntimeError(f"{name}: mutation target {rel} is outside the copy")
        original = path.read_text(encoding="utf-8")
        assert original.count(old) == 1, (name, original.count(old))
        path.write_text(original.replace(old, new), encoding="utf-8")
        try:
            for step, tests in enumerate([[FIRST[name]], []] if name in FIRST else [[]]):
                run, failures, errors = run_tests(tree, env, tmp_dir / f"mut-{idx}-{step}.xml",
                                                  tmp_dir / f"basetemp-{idx}", *tests)
                ok = run.returncode == 1 and failures > 0 and errors == 0
                if ok:
                    break
        finally:
            path.write_text(original, encoding="utf-8")
    finally:
        trees.put(tree)
    lines = (run.stdout.strip() or run.stderr.strip()).splitlines()
    tail = lines[-1] if lines else f"exit {run.returncode}"
    if ok:
        status = "CAUGHT "
    elif run.returncode == 0:
        status = "MISSED "
    else:
        status = f"ERROR(exit={run.returncode},failures={failures},errors={errors}) "
    return ok, status + name + " :: " + tail


def check_mutations(mutations):
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"} | {"PYTHONDONTWRITEBYTECODE": "1"}
    if env.get("COLDMEMORY_V2_SPEC"):
        env["COLDMEMORY_V2_SPEC"] = str(pathlib.Path(env["COLDMEMORY_V2_SPEC"]).resolve())
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    workers = max(1, min(len(mutations), cpus))
    caught = 0
    with tempfile.TemporaryDirectory(prefix="mutation-check-") as tmp:
        tmp_dir = pathlib.Path(tmp)
        trees = queue.Queue()
        for i in range(workers):
            tree = tmp_dir / f"tree-{i}"
            shutil.copytree(".", tree, symlinks=True, ignore=COPY_IGNORE)
            trees.put(tree)
        with concurrent.futures.ThreadPoolExecutor(workers) as pool:
            for ok, line in pool.map(lambda job: run_mutation(job, trees, tmp_dir, env), enumerate(mutations)):
                caught += ok
                print(line, flush=True)
    print(f"{caught}/{len(mutations)} mutations caught")
    return caught == len(mutations)


if __name__ == "__main__":
    sys.exit(not check_mutations(MUTATIONS))
