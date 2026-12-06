"""Every reader of `token_prices` must tolerate GAPS in the series.

Why (2026-12-06, Charlie's ordering: "before (a3), make each reader tolerate
gaps"): (a3) stops appending a row when the pool has not moved, so the series
is deliberately no longer one-row-per-hour. An inventory at that time found
NO history reader at all — every consumer takes the latest row only:

  * db.read_token_prices_map      -> DISTINCT ON ... ORDER BY snapshot_ts DESC
  * db.read_token_price           -> ORDER BY snapshot_ts DESC LIMIT 1
  * xrpl_stream._refresh_token_price_cache_if_stale -> via the map above

and there is no 24h-change reader, no sparkline over this table (sparklines
come from `token_volume`), no MCP tool and no API route exposing the series.
So gap tolerance holds BY CONSTRUCTION rather than by new code.

That is a property, not a guarantee — it would silently stop being true the
first time someone adds a windowed query. These tests are the tripwire: they
fail if a reader appears that depends on contiguous rows, forcing whoever
adds it to handle gaps on purpose.
"""

from __future__ import annotations

import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

# A window predicate over the price history is exactly what a gap breaks.
_WINDOW_TOKENS = (
    "between",
    "snapshot_ts >=",
    "snapshot_ts >",
    "snapshot_ts <=",
    "snapshot_ts <",
    "interval",
    "lag(",
    "lead(",
    "generate_series",
)

_LATEST_ONLY_MARKERS = ("distinct on", "limit 1")


def _read(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def _select_windows(source, needle="FROM token_prices"):
    """Return a text window around each read of the table.

    SQL here is built from adjacent string literals across several lines, so
    a line-local check would miss the clause that matters. Widened to the
    enclosing statement by taking lines either side.
    """
    lines = source.splitlines()
    out = []
    for i, line in enumerate(lines):
        if needle in line:
            out.append("\n".join(lines[max(0, i - 10):i + 10]).lower())
    return out


def test_every_db_read_of_token_prices_is_latest_row_only():
    windows = _select_windows(_read("db.py"))
    assert windows, "no reads of token_prices found -- scan rotted"
    for w in windows:
        assert any(m in w for m in _LATEST_ONLY_MARKERS), (
            "a read of token_prices is neither DISTINCT ON nor LIMIT 1, so it "
            "may depend on a contiguous series. (a3) skips unchanged rows, so "
            "gaps are normal -- make this reader gap-tolerant deliberately.\n"
            f"window:\n{w}"
        )


def test_no_window_predicate_over_token_prices():
    for w in _select_windows(_read("db.py")):
        for tok in _WINDOW_TOKENS:
            assert tok not in w, (
                f"window predicate {tok!r} found in a token_prices read. The "
                "series has deliberate gaps since (a3); a time-window or "
                "row-offset query over it can silently return nothing.\n"
                f"window:\n{w}"
            )


def test_scan_actually_matches_the_known_readers():
    """Guard the guard: a rotted needle would make every assertion vacuous."""
    src = _read("db.py")
    assert "def read_token_prices_map" in src
    assert "def read_token_price" in src
    # The three known reads: map, single, and the writer's own freshness read.
    assert len(_select_windows(src)) >= 3


def test_mcp_server_exposes_no_token_prices_series():
    assert "token_prices" not in _read("mcp_server.py")


def test_app_does_not_query_token_prices_directly():
    """app.py must go through the db helpers, so one place owns the shape."""
    src = _read("app.py")
    assert "FROM token_prices" not in src
    assert "from token_prices" not in src.lower().replace("import token_prices", "")


def test_sparklines_do_not_come_from_token_prices():
    """The /token sparkline and bars read token_volume; if that ever moved to
    token_prices it WOULD be a windowed reader and would need gap handling."""
    src = _read("db.py")
    spark = [w for w in _select_windows(src, "sparkline")]
    for w in spark:
        assert "token_prices" not in w, (
            "a sparkline is reading token_prices -- that is a windowed read "
            "over a series with deliberate gaps"
        )


def test_writer_skips_unchanged_rows():
    """The property these tests exist to protect must actually be in place.

    Without the skip there are no gaps, and every assertion above is
    technically true but guarding nothing.
    """
    src = _read("db.py")
    assert "def rows_needing_write" in src, "the (a3) skip helper is gone"
    # write_token_prices must actually CALL it, not just define it.
    writer = src.split("def write_token_prices", 1)[1].split("\ndef ", 1)[0]
    assert "rows_needing_write(" in writer, (
        "write_token_prices no longer filters unchanged rows, so the series "
        "has no gaps and these gap-tolerance guards are vacuous"
    )
