import importlib.metadata
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

os.environ["COLDMEMORY_NO_USAGE_LOG"] = "1"

# Tests that fail when a few milliseconds are lost. .fleet/verify.sh runs them alone, after the parallel pass.
TIMED = frozenset("""
test_3500_threads_wake_dusty_project
test_unverified_index_without_owner_links_keeps_the_normal_shortlist
test_500_notes_are_planned_correctly_in_under_one_and_a_half_seconds
test_50_stream_rebuild_under_100_ms
test_a_large_disk_vault_brief_reads_few_notes_and_stays_fast
test_archive_wake_budget_grows_with_the_callers_deadline
test_async_logger_drops_instead_of_blocking_when_full
test_battle_2_offline_mid_work_then_reconnect
test_bounded_milestones
test_cold_hook_budget_env_override
test_delayed_whisper_keeps_socket_card_fast_and_skips_suppressed_turns
test_dusty_wake_never_waits_past_the_deadline_for_a_busy_reader
test_end_to_end_sync_notion_reindex_recall_update_and_forget
test_enqueue_adds_no_meaningful_latency_to_the_recall_hot_path
test_exact_name_lookup_uses_an_index_and_a_busy_turn_still_wakes
test_file_scan_refuses_symlink_fifo_and_oversized
test_five_day_layered_diary
test_folding_a_long_ascii_run_before_an_accent_is_linear
test_fresh_fallback_process_beats_the_two_interpreter_launch_it_replaced
test_garden_note_supersedes_chain_and_prescan_speed
test_grep_budget_is_enforced_inside_a_note
test_large_local_index_ask_recall_and_mcp_skip_vault_walk
test_latency_warm_router_and_admission
test_lean_subprocess_and_fallback
test_link_query_shares_one_verify_window_across_index_and_cards
test_links_query_verifies_each_card_at_most_once
test_links_routing_counts_tokens_linearly_and_stays_fast
test_live_dusty_wake_through_route_snapshot
test_live_hook_limits_meter_and_deadline
test_locked_or_late_pointer_lookup_returns_the_normal_packet_fast
test_long_code_blocks_parse_in_linear_time
test_lookup_latency_on_10000_urls
test_missed_hunt_learns_recalls_and_fails_closed
test_overview_and_status_answers_stay_fast
test_pointer_is_refused_through_a_swapped_parent_folder_or_a_fifo
test_pr82_round2_eight_final_polish_regressions
test_prebuilt_brief_is_read_in_well_under_a_millisecond_and_a_cold_build_stays_fast
test_push_hooks_answer_claude_code_events_with_hook_json
test_raw_fallback_file_walk_stops_at_the_deadline
test_recall_p50_stays_under_2_5ms_with_wip_tasks_enabled
test_reloads_are_serialized_and_readers_never_wait
test_rerun_adds_no_duplicate_turns_and_is_fast
test_router_latency_with_allowed_scopes
test_router_with_urls_stays_fast
test_scale
test_scan_performance_on_4kb_claude_md
test_socket_answers_requests_while_a_reload_is_parsing
test_socket_latency_reload_and_fallback
test_wake_fails_closed_and_handles_punctuation
test_warm_hub_and_socket_keep_the_10ms_verify_cap_only_cold_hook_gets_more
test_warm_packet_latency_p95
test_warm_watcher_stays_fast_and_shows_topic_memory
test_warm_watcher_whispers_from_client_context_and_stays_fast
test_watch_socket_passes_the_archive_and_keeps_a_warm_reader
""".split())
PATIENT = dict(deadline_ms=1000.0, verify_cap_ms=1000.0)
SLOWEST_FIRST = ("test_bench_v1.py", "test_stage2_s2_archive_and_obsidian.py", "test_init_onboarding.py", "test_memory_arena.py")


def pytest_configure(config):
    config.addinivalue_line("markers", "timed: has a tight time limit, so it must not share the machine with other tests")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if getattr(item, "originalname", item.name) in TIMED:
            item.add_marker(pytest.mark.timed)
    if hasattr(config, "workerinput"):
        items.sort(key=lambda item: item.path.name not in SLOWEST_FIRST)


@pytest.fixture(autouse=True)
def _isolated_usage_log(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("COLDMEMORY_USAGE_LOG", str(tmp_path_factory.mktemp("usage-log") / "usage.jsonl"))


@pytest.fixture(autouse=True)
def _isolated_active_store(monkeypatch, tmp_path_factory):
    monkeypatch.delenv("COLDMEMORY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))


@pytest.fixture(autouse=True)
def _patient_answers(request, monkeypatch):
    """Untimed tests check what an answer says, so a busy machine must not empty it: raise the router's default limits.
    Limits a test passes itself, and the product's defaults in the timed tests, stay as they are."""
    if request.node.get_closest_marker("timed"):
        return
    from coldmemory import card_router
    for route in (card_router.route_prompt, card_router.route_snapshot):
        code, defaults = route.__code__, route.__defaults__
        names = code.co_varnames[:code.co_argcount][-len(defaults):]
        monkeypatch.setattr(route, "__defaults__", tuple(map(PATIENT.get, names, defaults)))


@pytest.fixture
def offline_build_env():
    def create(folder):
        subprocess.run([sys.executable, "-I", "-m", "venv", str(folder)], check=True, timeout=60)
        python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        site = Path(subprocess.check_output(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
        ).strip())
        backend = importlib.metadata.distribution("setuptools")
        for name in ("setuptools", "_distutils_hack", f"setuptools-{backend.version}.dist-info"):
            shutil.copytree(backend.locate_file(name), site / name, dirs_exist_ok=True)
        return python

    return create
