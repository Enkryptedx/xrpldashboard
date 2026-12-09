"""/.well-known/snapshots/ discovery index must list every sibling route.

Context (Charlie, 2026-12-08, from the Dec 2-8 traffic report): every artifact
under this prefix already served 200 -- chain.json, pubkey.pem, pubkey.json,
receipt_pubkey.pem, receipt_pubkey.json and <date>.json -- but the BARE
directory had no route and 404'd. It took 254 hits in Dec 2-8, 173 of them
human, at a steady 17-49/day across BOTH of that report's windows. Not a
spike: a permanently broken entry point, and trimming a known <date>.json back
to the directory is exactly how a verifier explores.

The load-bearing test here is the one Charlie asked for: **the index must list
every sibling route**. It is computed from this module's own @app.route
decorators rather than a hand-kept list, so adding a seventh artifact without
advertising it fails rather than silently shipping an incomplete index.

Two exclusions, both deliberate and asserted:
  * the index route itself -- it would be listing itself;
  * <date>.json -- a template, not a fixed URL, so it is advertised through
    `dates.url_template` instead. The test requires that key to exist.

Pure text + AST. No DB, no network, no `import app` (which makes live RPC
calls at import time).
"""

from __future__ import annotations

import ast
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app.py")

INDEX_ROUTE = "/.well-known/snapshots/"
DATE_ROUTE = "/.well-known/snapshots/<date>.json"


def _read():
    with open(APP, encoding="utf-8") as fh:
        return fh.read()


def _declared_snapshot_routes():
    """Every @app.route path under the snapshots prefix, from the AST."""
    tree = ast.parse(_read())
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            f = dec.func
            name = getattr(f, "attr", None)
            if name != "route" or not dec.args:
                continue
            a = dec.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str) \
                    and a.value.startswith("/.well-known/snapshots"):
                out.append((a.value, node.name))
    return out


def _index_source():
    src = _read()
    i = src.index("def well_known_snapshots_index(")
    return src[i:i + 6000]


# ───────────────────────────── guard the guard ─────────────────────────────

def test_route_scan_finds_the_expected_population():
    """A rotted scan would make the completeness assertion vacuous."""
    routes = _declared_snapshot_routes()
    paths = {p for p, _ in routes}
    assert len(routes) >= 7, (
        f"expected >=7 snapshot routes (index + 5 artifacts + date "
        f"template), found {len(routes)}: {sorted(paths)}"
    )
    assert INDEX_ROUTE in paths, "the index route itself was not found"
    assert DATE_ROUTE in paths, "the <date>.json route was not found"


# ───────────────────────── the completeness contract ───────────────────────

def test_index_lists_every_sibling_route():
    """THE test Charlie asked for.

    Every declared sibling under the prefix must be advertised by the index,
    except the index itself and the <date>.json template (covered by
    dates.url_template, asserted separately below).
    """
    paths = {p for p, _ in _declared_snapshot_routes()}
    siblings = paths - {INDEX_ROUTE, DATE_ROUTE}
    assert siblings, "no siblings found -- scan is broken"
    body = _index_source()
    missing = [s for s in sorted(siblings)
               if s.split("/.well-known/snapshots/")[1] not in body]
    assert not missing, (
        f"the discovery index does not advertise these sibling routes: "
        f"{missing}. Add them to the response (and to _SNAPSHOT_INDEX_ROUTES) "
        "so a verifier landing on the directory can find every artifact."
    )


def test_declared_sibling_list_matches_the_routes():
    """_SNAPSHOT_INDEX_ROUTES is the human-readable mirror of the scan; it
    must not drift from the actual decorators."""
    src = _read()
    m = re.search(r"_SNAPSHOT_INDEX_ROUTES\s*=\s*\(([^)]*)\)", src, re.S)
    assert m, "_SNAPSHOT_INDEX_ROUTES not found"
    listed = set(re.findall(r'"([^"]+)"', m.group(1)))
    paths = {p for p, _ in _declared_snapshot_routes()}
    expected = paths - {INDEX_ROUTE, DATE_ROUTE}
    assert listed == expected, (
        f"_SNAPSHOT_INDEX_ROUTES drifted from the real routes.\n"
        f"  listed but not routed: {sorted(listed - expected)}\n"
        f"  routed but not listed: {sorted(expected - listed)}"
    )


# ────────────────────────── the four required fields ───────────────────────

def test_index_carries_the_chain_head():
    body = _index_source()
    for key in ("chain_head", "current_root", "leaves_total", "latest_date"):
        assert key in body, f"chain head field {key!r} missing from the index"
    assert "_read_chain_meta()" in body, (
        "the index must derive the head from the LIVE chain, not a literal, "
        "or it will drift from reality"
    )


def test_index_carries_the_pubkey_urls():
    body = _index_source()
    assert "public_keys" in body
    for k in ("pubkey.pem", "pubkey.json",
              "receipt_pubkey.pem", "receipt_pubkey.json"):
        assert k in body, f"{k} missing from the index public_keys block"


def test_index_carries_the_date_range_and_template():
    body = _index_source()
    assert "url_template" in body, (
        "<date>.json is a template, not a fixed URL, so the index must "
        "publish how to address it"
    )
    assert "{date}" in body, "the url_template has no {date} placeholder"
    for k in ("first", "latest", "count"):
        assert f'"{k}"' in body, f"date range field {k!r} missing"


def test_index_carries_the_verify_url():
    body = _index_source()
    assert "verify_url" in body
    assert "/snapshots/verify" in body


# ───────────────────────────── behaviour details ───────────────────────────

def test_index_404s_when_there_is_no_chain():
    """Fail honestly rather than publishing an empty index that looks like a
    chain with no leaves."""
    body = _index_source()
    assert "abort(404)" in body, (
        "the index must 404 when _read_chain_meta() returns None"
    )


def test_index_cache_is_short_like_chain_json():
    """The chain extends daily; a verifier must pick up a new leaf promptly.
    The per-date envelopes are immutable and cached for a year -- this is not
    one of those."""
    body = _index_source()
    m = re.search(r"max-age=(\d+)", body)
    assert m, "no Cache-Control max-age on the index"
    assert int(m.group(1)) <= 300, (
        f"max-age={m.group(1)} is too long for a head that moves daily"
    )


def test_index_is_rate_limited_like_its_siblings():
    src = _read()
    i = src.index('@app.route("/.well-known/snapshots/")')
    assert "limiter.limit" in src[i:i + 200], (
        "the index must carry the same agent-tier limiter as its siblings"
    )
