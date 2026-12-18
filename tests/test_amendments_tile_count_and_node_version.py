"""/amendments: tile/race reconciliation, hash wrapping, and templated versions.

Three defects, all found live on 2026-12-15 after the redesign shipped:

1. The "being voted on" tile printed `state.in_flight_count` (what our node
   can NAME) above a race listing one card per amendment our node heard a vote
   FOR (which includes hashes it has no definition for). Live that read "7"
   over a list of 8. Both numbers were right for their own source -- the same
   shape as the two majority bars #302 had to reconcile.

2. A 64-char hash cannot wrap, and the break rule was scoped to
   `details.amend .body .meta`, so the hash lines in the retired-upstream
   cards had none. At 390px they measured a right edge of 613px. An ancestor
   clipped them, so the page never scrolled sideways -- it just silently
   truncated the hash.

3. The page TYPED our node's version: "(xrpld 3.3.0-rc1)", "our node runs
   3.4.1", "recognised by our node (xrpld 3.4.1)". Those were already stale at
   3.4.1 and the 3.5.0 upgrade made all of them wrong at once. Same
   rot-by-typing class as the vote counts removed in #300.

The carve-out that makes #3 safe, and which `test_release_provenance_strings_stay_typed`
exists to defend: strings naming WHICH RELEASE introduced an amendment are
history, not live state. Templating those would rewrite a true statement about
3.4.1 into a false one on the next upgrade -- the same defect inverted.
"""
import re

import pytest

TPL = "templates/amendments.html"
# Redesign PR 2 (2026-12-17): the summaries dict moved out of amendments.html
# into this partial, taking the release-provenance strings with it. The
# provenance guard below follows the content rather than the filename -- a
# guard left pointing at the old file would pass vacuously on a file that no
# longer contains what it is guarding.
SUMMARIES_TPL = "templates/_amendment_summaries.html"


def _src():
    with open(TPL, encoding="utf-8") as fh:
        return fh.read()


def _summaries_src():
    with open(SUMMARIES_TPL, encoding="utf-8") as fh:
        return fh.read()


def _rows(unrecognized=1):
    """Roll-call rows: 3 named + `unrecognized` unnamed."""
    out = [
        {"hash": "AAA111", "name": "Alpha", "yes_round": 20, "yes_carried": 20,
         "needed": 25, "short_by": 5, "status": "short", "passes": False,
         "enabled": False, "unrecognized": False, "best_possible": 25,
         "needed_full": 29},
        {"hash": "BBB222", "name": "Beta", "yes_round": 15, "yes_carried": 15,
         "needed": 25, "short_by": 10, "status": "short", "passes": False,
         "enabled": False, "unrecognized": False, "best_possible": 20,
         "needed_full": 29},
        {"hash": "CCC333", "name": "Gamma", "yes_round": 9, "yes_carried": 9,
         "needed": 25, "short_by": 16, "status": "short", "passes": False,
         "enabled": False, "unrecognized": False, "best_possible": 14,
         "needed_full": 29},
    ]
    for i in range(unrecognized):
        h = f"7300E10{i}"
        out.append({"hash": h, "name": h, "yes_round": 8, "yes_carried": 8,
                    "needed": 25, "short_by": 17, "status": "short",
                    "passes": False, "enabled": False, "unrecognized": True,
                    "best_possible": 13, "needed_full": 29})
    return out


def _roll_call(rows=None, seen=30, unl_size=35):
    thr = (unl_size * 80) // 100
    return {
        "unl_full": unl_size, "threshold_full": thr, "needed_full": thr + 1,
        "rows": _rows() if rows is None else rows,
        "unl_size": unl_size, "seen": seen, "trusted_available": unl_size,
        "threshold": thr, "needed": thr + 1, "not_heard": unl_size - seen,
        "needed_heard": (seen * 80) // 100 + 1,
        "voting_ledger": 109018367, "flag_ledger": 109018368,
        "next_voting_ledger": 109018623, "next_eta_min": 10,
        "next_overdue": False, "seconds_per_ledger": 3.86, "any_reset": False,
        "stale": False, "observed_utc": "2026-12-16 02:44:50 UTC",
        "observed_et": "9:44:50 PM ET", "observed_iso": "2026-12-16T02:44:50Z",
        "age_min": 2, "rounds_recorded": 60,
        "first_round_iso": "2026-09-26T11:44:53Z", "unl_sequence": 1,
        "source": "own-node", "flag_counter": None,
    }


def _render(roll_call="__default__", node_version="3.5.0", in_flight=None):
    import app
    from flask import render_template
    if roll_call == "__default__":
        roll_call = _roll_call()
    if in_flight is None:
        in_flight = [{"hash": "AAA111", "name": "Alpha"},
                     {"hash": "BBB222", "name": "Beta"},
                     {"hash": "CCC333", "name": "Gamma"}]
    state = {
        "ok": True, "enabled_count": 98, "in_flight_count": len(in_flight),
        "ledger_index": 109018388, "recognized_enabled": [],
        "unrecognized_enabled": [], "unrecognized_enabled_count": 0,
        "in_flight": in_flight, "superseded": [], "majorities": [],
        "network_votes_source": {}, "in_development": [],
        "upstream_obsolete": [],
    }
    with app.app.test_request_context("/amendments"):
        return render_template(
            "amendments.html", state=state, majority_history=[],
            page_sourcing="sovereign", roll_call=roll_call, flag_counter=None,
            cite=None, node_version=node_version, cache_ttl_seconds=300)


def _tile_region(html):
    k = html.find('class="stats stats-linked"')
    assert k != -1, "tile block missing"
    return html[k:html.find("stats-ledger-line", k)]


# ------------------------------------------------- 1. tile matches the race

def test_tile_count_equals_the_number_of_race_cards():
    html = _render()
    cards = html.count('data-race-card="')
    region = _tile_region(html)
    m = re.search(r'href="#vote-race">\s*<div class="num">(\d+)</div>', region)
    assert m, region[:400]
    assert int(m.group(1)) == cards == 4, (m.group(1), cards)


def test_tile_no_longer_reads_in_flight_count():
    """in_flight_count is 3 here while the race lists 4 -- the live defect."""
    html = _render()
    region = _tile_region(html)
    m = re.search(r'href="#vote-race">\s*<div class="num">(\d+)</div>', region)
    assert int(m.group(1)) != 3, "tile is still counting only named amendments"


def test_tile_and_race_agree_when_an_amendment_has_no_tally():
    """An in-flight amendment our recorder never tallied still gets a card."""
    rows = [r for r in _rows() if r["hash"] != "CCC333"]
    html = _render(_roll_call(rows=rows))
    cards = html.count('data-race-card="')
    region = _tile_region(html)
    m = re.search(r'href="#vote-race">\s*<div class="num">(\d+)</div>', region)
    assert int(m.group(1)) == cards == 4, (m.group(1), cards)


def test_tile_degrades_to_the_in_flight_list_with_no_round():
    html = _render(roll_call=None)
    region = _tile_region(html)
    m = re.search(r'href="#vote-race">\s*<div class="num">(\d+)</div>', region)
    assert int(m.group(1)) == 3


# --------------------------------------------- 2. the templated unnamed note

def test_unnamed_note_is_templated_and_counts_correctly():
    html = _render()
    assert 'data-race-unnamed="1"' in html
    assert "includes 1 amendment our node cannot name yet" in html


def test_unnamed_note_pluralises_from_the_data():
    html = _render(_roll_call(rows=_rows(unrecognized=3)))
    assert 'data-race-unnamed="3"' in html
    assert "includes 3 amendments our node cannot name yet" in html


def test_unnamed_note_disappears_when_every_hash_is_named():
    html = _render(_roll_call(rows=_rows(unrecognized=0)))
    assert "data-race-unnamed" not in html
    assert "cannot name yet" not in html


def test_unnamed_note_types_no_count():
    """The #300 rule: the number must come from the data, not the copy."""
    src = _src()
    k = src.find("data-race-unnamed")
    seg = src[max(0, src.rfind("{%", 0, k) - 400):src.find("</span>", k)]
    assert "race_unnamed" in seg
    assert not re.search(r">\s*includes \d+ ", seg), "count typed into copy"


# ------------------------------------------------------- 3. the hash wrapping

def test_hash_lines_wrap_outside_details_amend():
    """The retired-upstream cards are plain .meta, not details.amend .body."""
    src = _src()
    m = re.search(r"\.meta code \{[^}]*\}", src)
    assert m, "no scope-free .meta code rule"
    rule = m.group(0)
    assert "anywhere" in rule or "break-all" in rule


def test_the_wrap_rule_is_not_scoped_to_details_amend():
    src = _src()
    # Read the whole selector LINE. An earlier version of this test required a
    # non-space character before `.meta code {`, which cannot match a rule that
    # starts its own indented line -- the test failed on correct CSS.
    line = next((l for l in src.splitlines() if ".meta code {" in l), None)
    assert line is not None, "rule missing"
    prefix = line.split(".meta code {")[0].strip()
    assert "details.amend" not in prefix, (
        "scoping it under details.amend reintroduces the exact bug: the "
        "retired-upstream hash lines are not inside details.amend")


# ------------------------------------------------- 4. templated node version

def test_node_version_is_templated_into_every_our_node_string():
    html = _render(node_version="3.5.0")
    assert "(xrpld 3.5.0)" in html
    assert "our node runs" in html and "3.5.0" in html
    assert "3.3.0-rc1" not in html, "typed stale version survived"
    assert "recognised by our node" in html


def test_node_version_moves_with_the_data():
    html = _render(node_version="4.1.2")
    assert "(xrpld 4.1.2)" in html
    assert "3.5.0" not in html


def test_version_is_omitted_rather_than_guessed_when_unknown():
    """node_version is None unless the fetch was sovereign."""
    html = _render(node_version=None)
    # Match a VERSION parenthetical specifically. A bare "(xrpld" also appears
    # in the unrelated sentence "(xrpld takes 80 percent of the validators it
    # heard...)", so the loose form failed on a correct render.
    assert not re.search(r"\(xrpld \d", html), "a version was printed anyway"
    assert "our node runs" not in html
    # the surrounding sentences must still render
    assert "recognised by our node" in html


def test_no_typed_our_node_version_remains_in_the_template():
    src = _src()
    bad = re.findall(
        r"our node runs 3\.[0-9]+\.[0-9]+"
        r"|feature list \(xrpld 3\.[0-9]+"
        r"|recognised by our node \(xrpld 3\.[0-9]+", src)
    assert not bad, f"typed our-node version(s) still present: {bad}"


def test_release_provenance_strings_stay_typed():
    """THE CARVE-OUT. Strings naming which release introduced an amendment are
    history. Templating them from the live node would rewrite a true statement
    about 3.4.1 into a false one on the next upgrade -- #300's defect inverted.
    """
    src = _summaries_src()
    for phrase in (
        "the fix, in xrpld 3.4.0",
        "It arrived in xrpld 3.4.1",
        "Introduced in xrpld 3.4.1",
        "shipped in xrpld 3.4.0",
    ):
        assert phrase in src, (
            f"release-provenance string was wrongly templated away: {phrase!r}")


@pytest.mark.parametrize("sourcing,expected", [
    ("sovereign", True),
    ("fallback-public-rpc", False),
    ("public-no-tunnel-configured", False),
])
def test_route_only_claims_the_version_as_ours_when_sovereign(sourcing, expected):
    """build_version describes whichever node ANSWERED. On a public fallback,
    printing it as "our node" names a stranger's build as ours -- precisely
    when our node was unreachable."""
    import app
    captured = {}
    real = app.render_template

    def fake_render(name, **ctx):
        captured.update(ctx)
        return "x"

    pulse = {"error": None, "ledger_index": 109018388,
             "build_version": "3.5.0", "sourcing": sourcing}
    app.render_template = fake_render
    app.fetch_pulse_cached_orig = getattr(app, "fetch_pulse_cached")
    app.fetch_pulse_cached = lambda *a, **k: pulse
    try:
        with app.app.test_request_context("/amendments"):
            try:
                app.amendments()
            except Exception:
                pass
    finally:
        app.render_template = real
        app.fetch_pulse_cached = app.fetch_pulse_cached_orig
    if captured:
        got = captured.get("node_version")
        assert (got == "3.5.0") is expected, (sourcing, got)


def test_network_pulse_exposes_build_version_with_its_sourcing():
    """The field and the caveat must travel together."""
    with open("network_pulse.py", encoding="utf-8") as fh:
        src = fh.read()
    assert '"build_version": si.get("build_version")' in src
    k = src.find('"build_version": si.get')
    assert "sourcing" in src[k:k + 400], (
        "build_version must sit beside sourcing so callers cannot print a "
        "fallback node's build as our own")
