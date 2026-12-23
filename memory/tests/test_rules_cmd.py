"""Unit and CLI integration tests for `coldmemory rules` (multi-agent instruction linter)."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coldmemory import __main__ as cli_main
from coldmemory import rules_cmd


def _write(base: Path, rel: str, content: str) -> Path:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


REPO_ROOT = str(Path(__file__).resolve().parents[1])


def _run_cli(*argv: str, cwd: Path | None = None):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": REPO_ROOT}
    done = subprocess.run(
        [sys.executable, "-B", "-m", "coldmemory", *argv],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "Traceback" not in done.stdout + done.stderr, done.stderr
    return done.returncode, done.stdout, done.stderr


def test_multi_agent_discovery_and_subfolder_overrides(tmp_path):
    _write(tmp_path, ".claude/CLAUDE.md", "# Claude Config\n- Always run lint before PR.\n")
    _write(tmp_path, "CLAUDE.md", "# Root Claude\n- Always use pnpm.\n")
    _write(tmp_path, ".claude/rules/testing.md", "---\ndescription: tests\n---\n- Always run pytest.\n")
    _write(tmp_path, "CLAUDE.local.md", "# Local\n- Keep notes concise.\n")
    _write(tmp_path, "packages/api/CLAUDE.md", "# API Claude\n- Always validate API payloads.\n")
    _write(tmp_path, "packages/api/v2/CLAUDE.md", "# API v2 Claude\n- Always version API routes.\n")
    _write(tmp_path, "apps/web/.claude/CLAUDE.md", "# Web Claude\n- Prefer semantic HTML.\n")

    _write(tmp_path, ".codex/AGENTS.md", "# Codex Config\n- Keep diffs small.\n")
    _write(tmp_path, "AGENTS.md", "# Root Agents\n- Always use pnpm.\n")
    _write(tmp_path, "AGENTS.override.md", "# Override Agents\n- Run focused checks first.\n")
    _write(tmp_path, "packages/api/AGENTS.md", "# API Agents\n- Always validate API payloads.\n")

    _write(tmp_path, ".cursorrules", "Always use pnpm.\n")
    _write(
        tmp_path,
        ".cursor/rules/style.mdc",
        "---\ndescription: Style\nalwaysApply: true\nglobs: src/**/*.ts\n---\n- Always use pnpm.\n",
    )
    _write(tmp_path, "packages/web/.cursor/rules/ui.mdc", "---\nalwaysApply: false\n---\n- Keep components small.\n")
    _write(tmp_path, ".windsurfrules", "Always use pnpm.\n")
    _write(tmp_path, ".windsurf/rules/core.md", "# Windsurf Core\n- Always use pnpm.\n")
    _write(tmp_path, "packages/web/.windsurf/rules/web.md", "# Web Windsurf\n- Keep components small.\n")
    _write(tmp_path, ".github/copilot-instructions.md", "# Copilot\n- Always use pnpm.\n")
    _write(tmp_path, ".github/instructions/api.instructions.md", "# Copilot API\n- Validate payloads.\n")
    _write(tmp_path, ".gemini/GEMINI.md", "# Gemini Config\n- Keep outputs structured.\n")
    _write(tmp_path, "GEMINI.md", "# Root Gemini\n- Always use pnpm.\n")
    _write(tmp_path, "services/ml/GEMINI.md", "# ML Gemini\n- Log seed values.\n")

    # Ignored directories must not be scanned.
    _write(tmp_path, "node_modules/pkg/CLAUDE.md", "Always use npm.\n")
    _write(tmp_path, ".git/CLAUDE.md", "Always use yarn.\n")
    _write(tmp_path, ".venv/AGENTS.md", "Always use pip.\n")
    _write(tmp_path, ".hidden_other/CLAUDE.md", "Always use bun.\n")

    report = rules_cmd.lint_workspace(tmp_path)
    discovered = {f["path"] for f in report["files"]}

    expected = {
        ".claude/CLAUDE.md",
        "CLAUDE.md",
        ".claude/rules/testing.md",
        "CLAUDE.local.md",
        "packages/api/CLAUDE.md",
        "packages/api/v2/CLAUDE.md",
        "apps/web/.claude/CLAUDE.md",
        ".codex/AGENTS.md",
        "AGENTS.md",
        "AGENTS.override.md",
        "packages/api/AGENTS.md",
        ".cursorrules",
        ".cursor/rules/style.mdc",
        "packages/web/.cursor/rules/ui.mdc",
        ".windsurfrules",
        ".windsurf/rules/core.md",
        "packages/web/.windsurf/rules/web.md",
        ".github/copilot-instructions.md",
        ".github/instructions/api.instructions.md",
        ".gemini/GEMINI.md",
        "GEMINI.md",
        "services/ml/GEMINI.md",
    }
    assert discovered == expected
    assert report["summary"]["active_agents"] == ["claude", "codex", "cursor", "windsurf", "copilot", "gemini"]
    assert report["summary"]["unconfigured_agents"] == []
    assert report["conflicts"] == []

    # Verify frontmatter parsing on .cursor/rules/style.mdc.
    cursor_rule = next(f for f in report["files"] if f["path"] == ".cursor/rules/style.mdc")
    assert cursor_rule["frontmatter"]["alwaysApply"] is True
    assert cursor_rule["frontmatter"]["globs"] == "src/**/*.ts"

    # Verify precedence order (lowest -> highest) for each agent.
    claude_order = [p["path"] for p in report["agents"]["claude"]["precedence"]]
    assert claude_order[:4] == [".claude/CLAUDE.md", "CLAUDE.md", ".claude/rules/testing.md", "CLAUDE.local.md"]
    assert claude_order.index("packages/api/CLAUDE.md") < claude_order.index("packages/api/v2/CLAUDE.md")
    assert report["agents"]["claude"]["winner"] == "CLAUDE.local.md"
    assert "packages/api/v2/CLAUDE.md" in report["agents"]["claude"]["subfolder_overrides"]

    codex_order = [p["path"] for p in report["agents"]["codex"]["precedence"]]
    assert codex_order == [".codex/AGENTS.md", "AGENTS.md", "AGENTS.override.md", "packages/api/AGENTS.md"]
    assert report["agents"]["codex"]["winner"] == "AGENTS.override.md"

    cursor_order = [p["path"] for p in report["agents"]["cursor"]["precedence"]]
    assert cursor_order == [
        "AGENTS.md", ".cursorrules", ".cursor/rules/style.mdc", "packages/api/AGENTS.md", "packages/web/.cursor/rules/ui.mdc",
    ]
    assert report["agents"]["cursor"]["winner"] == ".cursor/rules/style.mdc"

    windsurf_order = [p["path"] for p in report["agents"]["windsurf"]["precedence"]]
    assert windsurf_order == [".windsurfrules", ".windsurf/rules/core.md", "packages/web/.windsurf/rules/web.md"]
    assert report["agents"]["windsurf"]["winner"] == ".windsurf/rules/core.md"

    copilot_order = [p["path"] for p in report["agents"]["copilot"]["precedence"]]
    assert copilot_order == [".github/copilot-instructions.md", ".github/instructions/api.instructions.md"]
    assert report["agents"]["copilot"]["winner"] == ".github/instructions/api.instructions.md"

    gemini_order = [p["path"] for p in report["agents"]["gemini"]["precedence"]]
    assert gemini_order == [".gemini/GEMINI.md", "GEMINI.md", "services/ml/GEMINI.md"]
    assert report["agents"]["gemini"]["winner"] == "GEMINI.md"


def test_blind_spot_detection_single_and_multi_agent(tmp_path):
    # Case 1: Only CLAUDE.md exists -> Codex, Cursor, Windsurf, Copilot, Gemini are blind.
    _write(
        tmp_path,
        "CLAUDE.md",
        "# Rules\n\n- Never deploy on Fridays without sign-off.\n- Always use pnpm for packages.\n",
    )
    single = rules_cmd.lint_workspace(tmp_path)
    assert single["summary"]["active_agents"] == ["claude"]
    assert len(single["blind_spots"]) == 2
    assert single["blind_spots"][0]["cite"] == "CLAUDE.md:3"
    assert single["blind_spots"][0]["visible_to"] == ["claude"]
    assert "codex" in single["blind_spots"][0]["blind_agents"]
    assert "cursor" in single["blind_spots"][0]["blind_agents"]

    # Case 2: Add AGENTS.md mirroring pnpm, but NOT the Friday deploy rule -> only Friday rule is a blind spot.
    _write(tmp_path, "AGENTS.md", "# Agent Rules\n\n- Use pnpm to install packages.\n")
    multi = rules_cmd.lint_workspace(tmp_path)
    cites = {b["cite"]: b for b in multi["blind_spots"]}
    assert "CLAUDE.md:3" in cites
    assert cites["CLAUDE.md:3"]["visible_to"] == ["claude"]
    assert cites["CLAUDE.md:3"]["blind_configured_agents"] == ["codex", "cursor"]
    # The pnpm rule is covered by both CLAUDE.md and AGENTS.md (which covers codex + cursor).
    assert "CLAUDE.md:4" not in cites
    assert "AGENTS.md:3" not in cites

    # Case 3: Add .cursor/rules/only.mdc with a Cursor-only rule -> claude and codex are blind.
    _write(
        tmp_path,
        ".cursor/rules/only.mdc",
        "---\nalwaysApply: true\n---\n- Always wrap database writes in transactions.\n",
    )
    with_cursor = rules_cmd.lint_workspace(tmp_path)
    cursor_blind = [b for b in with_cursor["blind_spots"] if b["path"] == ".cursor/rules/only.mdc"]
    assert len(cursor_blind) == 1
    assert cursor_blind[0]["cite"] == ".cursor/rules/only.mdc:4"
    assert cursor_blind[0]["visible_to"] == ["cursor"]
    assert set(cursor_blind[0]["blind_configured_agents"]) == {"claude", "codex"}


def test_blind_spot_single_agents_md_reports_claude_blind(tmp_path):
    # Even though AGENTS.md activates both codex and cursor, claude/windsurf/copilot/gemini are still blind.
    _write(tmp_path, "AGENTS.md", "# Rules\n- Never edit production configs directly.\n")
    report = rules_cmd.lint_workspace(tmp_path)
    assert len(report["blind_spots"]) == 1
    assert report["blind_spots"][0]["visible_to"] == ["codex", "cursor"]
    assert "claude" in report["blind_spots"][0]["blind_agents"]


def test_conflict_detection_exact_file_line_and_no_false_positives(tmp_path):
    _write(
        tmp_path,
        "CLAUDE.md",
        "\n".join([
            "# Project Rules",
            "",
            "## Tooling",
            "- Always use pnpm, never use npm.",
            "- Always squash-merge pull requests.",
            "- Never force-push to shared branches.",
            "- Use tabs for indentation.",
            "- Always run migrations inside transactions.",
            "```bash",
            "npm install  # fenced example must not conflict",
            "```",
        ]) + "\n",
    )
    _write(
        tmp_path,
        "AGENTS.md",
        "\n".join([
            "# Codex Instructions",
            "",
            "- Use npm for package installation.",
            "- Merge strategy: rebase",
            "- Always force-push when updating PR branches.",
            "- Indent with 2 spaces.",
            "- Never run migrations inside transactions.",
        ]) + "\n",
    )

    report = rules_cmd.lint_workspace(tmp_path)
    by_domain = {c["domain"]: c for c in report["conflicts"]}

    assert "package_manager_js" in by_domain
    pm_cites = {e["cite"] for e in by_domain["package_manager_js"]["entries"]}
    assert pm_cites == {"CLAUDE.md:4", "AGENTS.md:3"}
    assert by_domain["package_manager_js"]["cross_file"] is True

    assert "merge_strategy" in by_domain
    merge_cites = {e["cite"] for e in by_domain["merge_strategy"]["entries"]}
    assert merge_cites == {"CLAUDE.md:5", "AGENTS.md:4"}

    assert "force_push" in by_domain
    fp_cites = {e["cite"] for e in by_domain["force_push"]["entries"]}
    assert fp_cites == {"CLAUDE.md:6", "AGENTS.md:5"}

    assert "indentation" in by_domain
    indent_cites = {e["cite"] for e in by_domain["indentation"]["entries"]}
    assert indent_cites == {"CLAUDE.md:7", "AGENTS.md:6"}

    assert "directive_polarity" in by_domain
    pol_cites = {e["cite"] for e in by_domain["directive_polarity"]["entries"]}
    assert pol_cites == {"CLAUDE.md:8", "AGENTS.md:7"}

    assert report["ok"] is False


def test_agreeing_contrast_clause_has_zero_conflicts(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm, never use npm or yarn.\n- Always use uv instead of pip.\n")
    _write(tmp_path, "AGENTS.md", "- Use pnpm, not npm.\n- Prefer uv for Python.\n")
    report = rules_cmd.lint_workspace(tmp_path)
    assert report["conflicts"] == []
    assert report["ok"] is True


def test_same_agent_override_conflict_reports_winner(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use npm.\n")
    _write(tmp_path, "packages/web/CLAUDE.md", "- Always use pnpm.\n")
    report = rules_cmd.lint_workspace(tmp_path)
    assert len(report["conflicts"]) == 1
    conflict = report["conflicts"][0]
    assert conflict["domain"] == "package_manager_js"
    assert conflict["same_agent_winners"] == {"claude": "packages/web/CLAUDE.md"}


def test_bloat_warnings_per_file_and_per_agent_budget(tmp_path):
    # Each file ~300 tokens (1200 chars): below file limit 400, but 2 files = ~600 > agent limit 500.
    chunk = "- Always verify outputs before merging.\n" * 30
    _write(tmp_path, ".claude/CLAUDE.md", chunk)
    _write(tmp_path, "CLAUDE.md", chunk)
    # One huge file ~600 tokens: exceeds per-file limit 400.
    _write(tmp_path, "GEMINI.md", chunk * 2)

    report = rules_cmd.lint_workspace(tmp_path, max_file_tokens=400, max_agent_tokens=500)
    kinds = {(b["kind"], b.get("path"), b.get("agent")) for b in report["bloat"]}
    assert ("file_oversized", "GEMINI.md", None) in kinds
    assert ("agent_budget_exceeded", "CLAUDE.md", "claude") in kinds
    assert report["ok"] is False


def test_secret_redaction_in_output(tmp_path):
    fake_ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    fake_sk = "sk-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
    fake_pw = "UnitTestCred" + "987654321"
    pw_assign = "pass" + "word=" + fake_pw
    _write(
        tmp_path,
        ".cursor/rules/auth.mdc",
        f"---\ndescription: auth token {fake_ghp}\nglobs: {fake_sk}\n---\n"
        f"- Always export token {fake_sk} in staging.\n",
    )
    _write(
        tmp_path,
        "CLAUDE.md",
        f"- Never export token {fake_sk} in staging.\n"
        f"- Always set {pw_assign} locally.\n",
    )
    _write(tmp_path, "AGENTS.md", f"- Never set {pw_assign} locally.\n")

    report = rules_cmd.lint_workspace(tmp_path)
    rendered = rules_cmd.render_text(report)
    serialized = json.dumps(report)
    for secret in (fake_ghp, fake_sk, fake_pw):
        assert secret not in rendered
        assert secret not in serialized
    assert "[REDACTED]" in serialized


def test_sibling_scopes_no_false_conflict_and_effective_token_budgets(tmp_path):
    # Sibling scopes a/ and b/ are mutually exclusive: no conflict, no combined token inflation.
    body_a = "- Always use pnpm.\n" + ("# padding line for package a\n" * 20)
    body_b = "- Always use npm.\n" + ("# padding line for package b\n" * 20)
    _write(tmp_path, "packages/a/AGENTS.md", body_a)
    _write(tmp_path, "packages/b/AGENTS.md", body_b)

    report = rules_cmd.lint_workspace(tmp_path, max_file_tokens=500, max_agent_tokens=250)
    assert report["conflicts"] == []
    codex = report["agents"]["codex"]
    assert codex["effective_tokens"] < codex["total_tokens"]
    assert codex["effective_tokens"] <= 250
    assert report["bloat"] == []
    assert report["ok"] is True


def test_codex_same_directory_shadowing_effective_tokens(tmp_path):
    # Codex loads only AGENTS.override.md when both AGENTS.md and AGENTS.override.md exist in the same dir.
    chunk = "- Keep changes focused and well tested.\n" * 25  # ~250 tokens
    _write(tmp_path, "AGENTS.md", chunk)
    _write(tmp_path, "AGENTS.override.md", chunk)

    report = rules_cmd.lint_workspace(tmp_path, max_file_tokens=400, max_agent_tokens=350)
    codex = report["agents"]["codex"]
    assert codex["winner"] == "AGENTS.override.md"
    by_path = {p["path"]: p for p in codex["precedence"]}
    assert by_path["AGENTS.md"]["shadowed_by"] == "AGENTS.override.md"
    assert "shadowed_by" not in by_path["AGENTS.override.md"]
    assert codex["effective_tokens"] == by_path["AGENTS.override.md"]["tokens"]
    assert report["bloat"] == []


def test_agent_filtering_excludes_unrelated_conflicts_bloat_and_refusals(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm.\n")
    _write(tmp_path, "AGENTS.md", "- Always use npm.\n")
    _write(tmp_path, ".cursorrules", "x" * 2000)
    (tmp_path / "GEMINI.md").symlink_to(tmp_path / "missing.md")
    (tmp_path / ".windsurf").symlink_to(tmp_path / "missing_dir")

    # Filtering strictly to claude must ignore AGENTS.md conflict, .cursorrules bloat, and GEMINI/.windsurf refusals.
    code, out, err = _run_cli("rules", str(tmp_path), "--agent", "claude", "--max-tokens", "100", "--strict", "--json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True
    assert [f["path"] for f in payload["files"]] == ["CLAUDE.md"]
    assert payload["conflicts"] == []
    assert payload["bloat"] == []
    assert payload["refused"] == []

    # Filtering to claude+codex catches the conflict while still excluding .cursorrules bloat and GEMINI/.windsurf refusals.
    code2, out2, _ = _run_cli("rules", str(tmp_path), "--agent", "claude,codex", "--max-tokens", "100", "--strict", "--json")
    assert code2 == 1
    payload2 = json.loads(out2)
    assert len(payload2["conflicts"]) == 1
    assert payload2["bloat"] == []
    assert payload2["refused"] == []


def test_multi_requirement_line_does_not_suppress_blind_spot(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm and always squash-merge pull requests.\n")
    _write(tmp_path, "AGENTS.md", "- Always use pnpm.\n")

    report = rules_cmd.lint_workspace(tmp_path)
    cites = {b["cite"]: b for b in report["blind_spots"]}
    assert "CLAUDE.md:1" in cites
    assert "codex" in cites["CLAUDE.md:1"]["blind_configured_agents"]


def test_nested_structured_extra_tokens_no_typeerror_and_no_unrelated_suppression(tmp_path):
    # Regression 1: Nested Claude rule with extra tokens + root Codex rule without nested scope must not raise TypeError.
    _write(tmp_path, "packages/api/CLAUDE.md", "- Always use pnpm and validate schema payloads.\n")
    # Regression 2: Unrelated/negated Codex rule mentioning "schema payloads" must NOT suppress the blind spot.
    _write(tmp_path, "AGENTS.md", "- Always use pnpm.\n- Never validate schema payloads.\n")

    report = rules_cmd.lint_workspace(tmp_path)
    cites = {b["cite"]: b for b in report["blind_spots"]}
    assert "packages/api/CLAUDE.md:1" in cites
    assert "codex" in cites["packages/api/CLAUDE.md:1"]["blind_configured_agents"]


def test_repeated_directives_deduplicated_and_bounded(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm.\n" * 300)
    _write(tmp_path, "AGENTS.md", "- Always use npm.\n" * 300)

    report = rules_cmd.lint_workspace(tmp_path)
    assert len(report["conflicts"]) == 1
    assert report["conflicts"][0]["domain"] == "package_manager_js"
    assert report["conflicts_truncated"] is False


def test_codex_shadowing_excludes_shadowed_file_from_conflicts_and_blind_spots(tmp_path):
    _write(tmp_path, "AGENTS.md", "- Always use npm.\n- Never deploy on Tuesdays.\n")
    _write(tmp_path, "AGENTS.override.md", "- Always use pnpm.\n")

    # Codex-only strict mode: AGENTS.md is shadowed by AGENTS.override.md -> zero conflicts, ok=True.
    codex_report = rules_cmd.lint_workspace(tmp_path, agents=["codex"], strict=True)
    assert codex_report["ok"] is True
    assert codex_report["conflicts"] == []
    assert codex_report["blind_spots"] == []

    # Full multi-agent mode: Cursor still loads AGENTS.md while Codex loads AGENTS.override.md.
    full_report = rules_cmd.lint_workspace(tmp_path)
    assert len(full_report["conflicts"]) == 1
    assert full_report["conflicts"][0]["agents_affected"] == ["codex", "cursor"]
    assert full_report["conflicts"][0]["same_agent_winners"] == {}


def test_blind_spot_matching_scales_linearly_on_shared_tokens(tmp_path, monkeypatch):
    calls = 0
    real_match = rules_cmd._text_rules_match

    def _counting_match(a, b):
        nonlocal calls
        calls += 1
        return real_match(a, b)

    monkeypatch.setattr(rules_cmd, "_text_rules_match", _counting_match)

    # 200 identical rules sharing common words -> O(1) exact index, zero fuzzy comparisons.
    identical = "\n".join(f"- Always verify widget_{i:03d} schema before release." for i in range(200)) + "\n"
    _write(tmp_path, "CLAUDE.md", identical)
    _write(tmp_path, "AGENTS.md", identical)
    rep_exact = rules_cmd.lint_workspace(tmp_path)
    assert rep_exact["blind_spots"] == []
    assert calls == 0

    # 200 paraphrased rules sharing common word "verify" -> rare-token posting list keeps work linear.
    paraphrased_a = "\n".join(f"- Always verify widget_{i:03d} schema payload cleanly." for i in range(200)) + "\n"
    paraphrased_b = "\n".join(f"- Always verify widget_{i:03d} schema payload strictly." for i in range(200)) + "\n"
    _write(tmp_path, "CLAUDE.md", paraphrased_a)
    _write(tmp_path, "AGENTS.md", paraphrased_b)
    rep_fuzzy = rules_cmd.lint_workspace(tmp_path)
    assert rep_fuzzy["blind_spots"] == []
    assert calls <= 600


def test_blind_spot_exact_match_across_many_files_avoids_quadratic_scope_checks(tmp_path, monkeypatch):
    scope_checks = 0
    real_scope_applies = rules_cmd._scope_applies

    def _counting_scope(a, b):
        nonlocal scope_checks
        scope_checks += 1
        return real_scope_applies(a, b)

    monkeypatch.setattr(rules_cmd, "_scope_applies", _counting_scope)

    # 150 distinct sibling subfolders each repeating the exact same rule in both CLAUDE.md and AGENTS.md.
    rule_line = "- Always validate schema payloads before persistence.\n"
    for i in range(150):
        _write(tmp_path, f"pkg_{i:03d}/CLAUDE.md", rule_line)
        _write(tmp_path, f"pkg_{i:03d}/AGENTS.md", rule_line)

    # Both agent budget calculation and exact-match blind-spot lookup use O(depth) ancestor dict keys -> 0 _scope_applies calls!
    report = rules_cmd.lint_workspace(tmp_path)
    assert report["blind_spots"] == []
    assert scope_checks == 0
    # Verify _detect_blind_spots itself performs zero _scope_applies calls on exact matches.
    scope_checks = 0
    rules_sample = [
        {
            "path": f"pkg_{i:03d}/CLAUDE.md", "line": 1, "cite": f"pkg_{i:03d}/CLAUDE.md:1",
            "scope": f"pkg_{i:03d}", "agents": ["claude"], "text": rule_line.strip(),
            "tokens": frozenset({"validate", "schema", "payload", "persistence"}),
            "extra_tokens": frozenset({"validate", "schema", "payload", "persistence"}),
            "negated": False, "structured_keys": frozenset(),
        }
        for i in range(200)
    ] + [
        {
            "path": f"pkg_{i:03d}/AGENTS.md", "line": 1, "cite": f"pkg_{i:03d}/AGENTS.md:1",
            "scope": f"pkg_{i:03d}", "agents": ["codex", "cursor"], "text": rule_line.strip(),
            "tokens": frozenset({"validate", "schema", "payload", "persistence"}),
            "extra_tokens": frozenset({"validate", "schema", "payload", "persistence"}),
            "negated": False, "structured_keys": frozenset(),
        }
        for i in range(200)
    ]
    spots, trunc = rules_cmd._detect_blind_spots(
        rules_sample,
        {"claude", "codex", "cursor"},
        {"claude", "codex", "cursor"},
        {frozenset({"claude"}), frozenset({"codex", "cursor"})},
    )
    assert spots == [] and trunc is False
    assert scope_checks == 0


def test_symlink_out_of_tree_broken_fifo_and_binary_refusals(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.md"
    outside_secret.write_text("- Always use npm.\nSECRET_SENTINEL_DO_NOT_READ\n", encoding="utf-8")
    outside_dir = outside / "escape_dir"
    outside_dir.mkdir()
    (outside_dir / "CLAUDE.md").write_text("- Always use yarn.\nSECRET_DIR_SENTINEL\n", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    _write(ws, "CLAUDE.md", "- Always use pnpm.\n")

    # Broken symlink
    (ws / "GEMINI.md").symlink_to(ws / "does_not_exist.md")
    # Out-of-tree file symlink
    (ws / "AGENTS.md").symlink_to(outside_secret)
    # In-tree file symlink
    (ws / ".cursorrules").symlink_to(ws / "CLAUDE.md")
    # Broken config-directory symlink must also be reported in refused.
    (ws / ".claude").symlink_to(ws / "missing_claude_dir")
    # Out-of-tree config directory symlink
    (ws / ".windsurf").symlink_to(outside_dir)
    # Out-of-tree regular subfolder symlink (must never be descended into)
    (ws / "packages").mkdir()
    (ws / "packages" / "escape").symlink_to(outside_dir)
    # Binary file (NUL byte)
    (ws / ".github").mkdir()
    (ws / ".github" / "copilot-instructions.md").write_bytes(b"binary\x00content")
    # Named pipe (FIFO) must never block
    if hasattr(os, "mkfifo"):
        os.mkfifo(ws / ".windsurfrules")

    report = rules_cmd.lint_workspace(ws)
    serialized = json.dumps(report)
    assert "SECRET_SENTINEL_DO_NOT_READ" not in serialized
    assert "SECRET_DIR_SENTINEL" not in serialized

    refused_map = {r["path"]: r["reason"] for r in report["refused"]}
    assert refused_map["GEMINI.md"] == "broken symlink"
    assert refused_map[".claude"] == "broken symlink"
    assert refused_map["AGENTS.md"] == "symlink escapes workspace"
    assert refused_map[".cursorrules"] == "symlink refused (not followed)"
    assert refused_map[".windsurf"] == "symlink escapes workspace"
    assert "binary" in refused_map[".github/copilot-instructions.md"]
    if hasattr(os, "mkfifo"):
        assert refused_map[".windsurfrules"] == "not a regular file"

    # Only the legitimate regular CLAUDE.md was parsed.
    assert [f["path"] for f in report["files"]] == ["CLAUDE.md"]
    assert report["ok"] is False

    # Symlinked workspace root (bare, trailing slash, and trailing '/.') must all be refused.
    ws_link = tmp_path / "ws_link"
    ws_link.symlink_to(ws)
    for bad_root in (ws_link, str(ws_link) + os.sep, str(ws_link) + os.sep + ".", str(ws_link) + os.sep + "." + os.sep):
        with pytest.raises(ValueError, match="workspace root is a symlink"):
            rules_cmd.lint_workspace(bad_root)


def test_read_only_guarantee_and_truncated_walk(tmp_path):
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm.\n")
    _write(tmp_path, "a/b/CLAUDE.md", "- Always run pytest.\n")
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    report = rules_cmd.lint_workspace(tmp_path, max_dirs=1)
    assert report["truncated"] is True
    assert report["ok"] is False

    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert after == before


def test_cli_json_schema_strict_exit_codes_and_agent_filter(tmp_path):
    # 1. Clean workspace -> exit 0 in both default and --strict modes.
    _write(tmp_path, "CLAUDE.md", "- Always use pnpm.\n")
    _write(tmp_path, "AGENTS.md", "- Always use pnpm.\n")

    code, out, err = _run_cli("rules", str(tmp_path), "--strict")
    assert code == 0, err
    assert "Agent Coverage & Precedence" in out
    assert "Claude Code" in out
    assert "Summary: 2 file(s), 0 conflict(s), 0 bloat warning(s)" in out

    # 2. JSON schema check on clean workspace.
    code, out, err = _run_cli("rules", str(tmp_path), "--json", "--strict")
    assert code == 0, err
    payload = json.loads(out)
    for key in ("ok", "strict", "workspace", "thresholds", "files", "agents", "conflicts", "bloat", "blind_spots", "refused", "truncated", "summary"):
        assert key in payload
    assert payload["ok"] is True
    assert payload["strict"] is True
    assert payload["summary"]["files"] == 2

    # 3. Conflict -> exit 0 without --strict, exit 1 with --strict.
    _write(tmp_path, "AGENTS.md", "- Always use npm.\n")
    code_loose, out_loose, _ = _run_cli("rules", str(tmp_path))
    assert code_loose == 0
    assert "Conflicts (1):" in out_loose
    assert "CLAUDE.md:1" in out_loose and "AGENTS.md:1" in out_loose

    code_strict, out_strict, _ = _run_cli("rules", str(tmp_path), "--strict", "--json")
    assert code_strict == 1
    strict_payload = json.loads(out_strict)
    assert strict_payload["ok"] is False
    assert strict_payload["summary"]["conflicts"] == 1

    # 4. --agent filter narrows output cleanly.
    code_agent, out_agent, _ = _run_cli("rules", str(tmp_path), "--agent", "claude", "--json")
    assert code_agent == 0
    agent_payload = json.loads(out_agent)
    assert list(agent_payload["agents"]) == ["claude"]

    # 5. Oversized file fails under --strict with custom --max-tokens.
    _write(tmp_path, "AGENTS.md", "- Always use pnpm.\n")
    code_bloat, out_bloat, _ = _run_cli("rules", str(tmp_path), "--max-tokens", "2", "--strict", "--json")
    assert code_bloat == 1
    assert json.loads(out_bloat)["summary"]["bloat"] >= 1

    # 6. Broken symlink fails under --strict, passes without --strict.
    (tmp_path / "GEMINI.md").symlink_to(tmp_path / "missing.md")
    assert _run_cli("rules", str(tmp_path))[0] == 0
    assert _run_cli("rules", str(tmp_path), "--strict")[0] == 1

    # 7. Default path '.' works when run from workspace cwd.
    code_cwd, out_cwd, _ = _run_cli("rules", "--json", cwd=tmp_path)
    assert code_cwd == 0
    assert json.loads(out_cwd)["workspace"] == os.path.realpath(tmp_path)


def test_cli_error_handling_invalid_paths_and_flags(tmp_path):
    missing = tmp_path / "no_such_dir"
    code, out, err = _run_cli("rules", str(missing))
    assert code != 0
    assert "does not exist" in err

    code_json, out_json, _ = _run_cli("rules", str(missing), "--json")
    assert code_json == 1
    err_payload = json.loads(out_json)
    assert err_payload["ok"] is False
    assert "does not exist" in err_payload["error"]

    code_bad_agent, _, err_agent = _run_cli("rules", str(tmp_path), "--agent", "unknownbot")
    assert code_bad_agent != 0
    assert "unknown agent" in err_agent

    code_bad_tok, _, err_tok = _run_cli("rules", str(tmp_path), "--max-tokens", "0")
    assert code_bad_tok != 0
    assert "--max-tokens" in err_tok


def test_in_process_cli_dispatch_and_run(tmp_path, capsys):
    _write(tmp_path, "CLAUDE.md", "- Always use uv.\n")
    cli_main.main(["rules", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["ok"] is True
    assert data["summary"]["files"] == 1

    buf = io.StringIO()
    import argparse
    ns = argparse.Namespace(path=str(tmp_path), json=False, strict=False, max_tokens=4000, max_agent_tokens=8000, agent=None)
    assert rules_cmd.run(ns, stdout=buf) == 0
    assert "CLAUDE.md:1" in buf.getvalue()
