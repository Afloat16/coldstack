"""ask() does work in proportion to a long chat that changes the same values over and over, as session logs do."""

from coldmemory import hops
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

SAID = 600


def test_ask_over_a_long_chat_of_repeated_changes_reads_each_line_a_few_times(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    said = (f"On 2024-{1 + n // 28:02d}-{1 + n % 28:02d} we switched Atlas from Flask to Django and moved the Atlas "
            "cache from Redis to Memcached, replacing Celery with Huey for Atlas jobs." for n in range(SAID))
    (root / "Chat.md").write_text("# Chat\n\n## user\n\n" + "\n\n".join(said) + "\n", encoding="utf-8")
    compile_bundle(tmp_path / "store", "x", [parse_source(f"obsidian:{root}")])
    server = Server(tmp_path / "store", local_unsigned=True)
    hops._past.cache_clear()
    answer = server.memory_ask("Which cache does Atlas use now?")
    checks = hops._past.cache_info()
    assert "Memcached" in answer
    assert checks.hits + checks.misses < 100 * SAID, checks
