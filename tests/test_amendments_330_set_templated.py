"""The rippled 3.3.0 box states the enabled/voting split from the NODE.

Until 2026-12-31 the box typed:

    "fixCleanup3_3_0 is already enabled on mainnet; the other five still have
     to hold more than 80 percent of trusted validators for 14 consecutive
     days before activation."

and, below it, "... and are tracked below in the in-flight list with their
live trusted-validator vote counts."

Both were wrong that afternoon. Ground truth from our own node's `feature`
RPC: ENABLED = BatchV1_1, PermissionDelegationV1_1, fixCleanup3_3_0 (three,
not one); STILL VOTING = ConfidentialTransfer, DynamicMPT, Sponsor (three,
not five). fixCleanup3_3_0 is genuinely enabled even though it carries no
amendment_majority_history row and is absent from /amendments.json's
per_amendment block -- the feature RPC is the authority on enabled.

So every COUNT, every NAME LIST and every plural is templated from
`state.recognized_enabled`. The release-history half ("The 3.3.0 release
bundles six amendments ... <the six>") stays TYPED, and
`test_release_history_stays_typed` defends that: which six that release
introduced is history, and templating it would rewrite a true statement into a
false one on every upgrade.

Assertion notes (both learned the hard way on this page):
  * `{{ _() }}` output is NOT HTML-escaped here, so the apostrophe and the em
    dash are asserted literally -- never as entities.
  * The partial carries markup only, but the host page ships a big inline
    <style> block, so every slice is anchored on a `data-` attribute rather
    than a class name, and backed up to the enclosing `<`.
"""
import re

import pytest

SIX = ["BatchV1_1", "ConfidentialTransfer", "DynamicMPT",
       "PermissionDelegationV1_1", "Sponsor", "fixCleanup3_3_0"]

# The live 2026-12-31 state, verified against the node's feature RPC.
LIVE_ENABLED = ["BatchV1_1", "PermissionDelegationV1_1", "fixCleanup3_3_0"]

APPROVED_STATUS = (
    "The 3.3.0 release bundles six amendments aimed at institutional "
    "Multi-Purpose-Token tokenization: BatchV1_1, ConfidentialTransfer, "
    "DynamicMPT, PermissionDelegationV1_1, Sponsor, and fixCleanup3_3_0. "
    "Three of the six are now enabled on mainnet — BatchV1_1, "
    "PermissionDelegationV1_1 and fixCleanup3_3_0. The other three — "
    "ConfidentialTransfer, DynamicMPT and Sponsor — still have to hold more "
    "than 80 percent of trusted validators for 14 consecutive days before "
    "activation."
)

APPROVED_TRACKING = (
    "All six are recognised by our node (xrpld 3.5.0) from the feature RPC. "
    "The three still voting are tracked below with their live "
    "trusted-validator vote counts; the three already enabled are counted in "
    "live on mainnet. No manual edit here — the page follows the wire."
)


def _render(enabled_names, node_version="3.5.0"):
    import app
    from flask import render_template
    state = {
        "ok": True, "enabled_count": 98, "in_flight_count": 0,
        "ledger_index": 109018388,
        "recognized_enabled": [{"hash": "H" + n, "name": n}
                               for n in enabled_names],
        "unrecognized_enabled": [], "unrecognized_enabled_count": 0,
        "in_flight": [], "superseded": [], "majorities": [],
        "network_votes_source": {}, "in_development": [],
        "upstream_obsolete": [],
    }
    with app.app.test_request_context("/amendments"):
        return render_template(
            "amendments.html", state=state, majority_history=[],
            page_sourcing="sovereign", roll_call=None, flag_counter=None,
            cite=None, node_version=node_version, cache_ttl_seconds=300)


def _para(html, attr):
    """Visible text of one paragraph of the box, by data- attribute.

    Anchored on the attribute (the inline <style> block has none) and backed up
    to the enclosing `<` so the opening tag is a complete tag and its attribute
    values cannot survive the tag strip into the 'visible text'.
    """
    k = html.find(attr)
    assert k != -1, f"{attr} missing -- the 3.3.0 box did not render"
    start = html.rfind("<", 0, k)
    assert start != -1
    end = html.find("</p>", start)
    assert end != -1, "paragraph never closed"
    return " ".join(re.sub(r"<[^>]+>", "", html[start:end]).split())


def _status(html):
    return _para(html, 'data-release-status="3.3.0"')


def _tracking(html):
    return _para(html, 'data-release-tracking="3.3.0"')


# --------------------------------------------- 1. the approved copy, verbatim

def test_status_sentence_matches_the_approved_copy_word_for_word():
    assert _status(_render(LIVE_ENABLED)) == APPROVED_STATUS


def test_tracking_sentence_matches_the_approved_copy_word_for_word():
    assert _tracking(_render(LIVE_ENABLED)) == APPROVED_TRACKING


def test_the_old_typed_claim_is_gone():
    html = _render(LIVE_ENABLED)
    assert "fixCleanup3_3_0 is already enabled on mainnet" not in html
    assert "the other five" not in html
    assert "tracked below in the in-flight list" not in html


# ------------------------------------------------- 2. the templated branches

def test_six_enabled_drops_the_voting_sentence_entirely():
    text = _status(_render(SIX))
    assert text.endswith("All six are now enabled on mainnet."), text
    assert "before activation" not in text
    assert "80 percent" not in text


def test_six_enabled_tracking_line_drops_the_voting_clause():
    text = _tracking(_render(SIX))
    assert "still voting" not in text, text
    assert "The six already enabled are counted in live on mainnet." in text


def test_one_enabled_is_singular_and_names_it():
    text = _status(_render(["Sponsor"]))
    assert "One of the six is now enabled on mainnet — Sponsor." in text, text
    assert ("The other five — BatchV1_1, ConfidentialTransfer, DynamicMPT, "
            "PermissionDelegationV1_1 and fixCleanup3_3_0 — still have to hold "
            "more than 80 percent of trusted validators for 14 consecutive "
            "days before activation.") in text, text


def test_one_still_voting_uses_the_singular_has():
    """The has/have trap -- same class as the minute/minutes fix. Five enabled
    leaves exactly one voting, and 'still have to hold' would be wrong."""
    text = _status(_render([n for n in SIX if n != "DynamicMPT"]))
    assert ("The last one — DynamicMPT — still has to hold more than 80 "
            "percent of trusted validators for 14 consecutive days before "
            "activation.") in text, text
    assert "still have to hold" not in text, "plural verb on a single amendment"


def test_one_still_voting_tracking_line_is_singular_too():
    text = _tracking(_render([n for n in SIX if n != "DynamicMPT"]))
    assert "The one still voting is tracked below with its live " \
           "trusted-validator vote count;" in text, text
    assert "vote counts" not in text, text


def test_none_enabled_says_so_and_keeps_the_rule():
    text = _status(_render([]))
    assert ("None of the six are enabled on mainnet yet. All six still have to "
            "hold more than 80 percent of trusted validators for 14 "
            "consecutive days before activation.") in text, text
    assert "The other" not in text
    assert "The last one" not in text


def test_none_enabled_tracking_line_drops_the_enabled_clause():
    text = _tracking(_render([]))
    assert "The six still voting are tracked below with their live " \
           "trusted-validator vote counts." in text, text
    assert "already enabled" not in text, text


def test_counts_follow_the_node_not_the_copy():
    """Two enabled, four voting: nothing in the prose is pinned to three."""
    text = _status(_render(["BatchV1_1", "Sponsor"]))
    assert "Two of the six are now enabled on mainnet — BatchV1_1 and Sponsor." in text, text
    assert ("The other four — ConfidentialTransfer, DynamicMPT, "
            "PermissionDelegationV1_1 and fixCleanup3_3_0 — still have to hold"
            ) in text, text


def test_name_lists_print_in_the_canonical_six_order():
    """Not vote order, not the order the feature RPC happened to answer in."""
    text = _status(_render(list(reversed(LIVE_ENABLED))))
    assert "— BatchV1_1, PermissionDelegationV1_1 and fixCleanup3_3_0." in text, text


def test_an_amendment_outside_the_set_does_not_enter_the_box():
    text = _status(_render(LIVE_ENABLED + ["fixCleanup3_5_0"]))
    assert text == APPROVED_STATUS, "an unrelated activation moved the counts"


# --------------------------------------------------------- 3. standing rules

def test_eighty_percent_is_spelled_out_everywhere_in_the_partial():
    """A literal % inside a {{ _() }} string is a render-killer here: Babel
    reads it as a format spec and the page dies with 'TypeError: %o format'."""
    with open("templates/_amendments_330_set.html", encoding="utf-8") as fh:
        src = fh.read()
    for m in re.finditer(r"\{\{\s*_\(\s*'((?:[^'\\]|\\.)*)'", src):
        assert "%" not in m.group(1), f"literal % inside _(): {m.group(1)!r}"
    assert "80 percent" in src
    assert "80%" not in src


def test_release_history_stays_typed():
    """THE CARVE-OUT. Which six amendments 3.3.0 introduced is history, not
    live state -- templating it would make a true sentence false on the next
    upgrade. The six names and the release number stay typed."""
    with open("templates/_amendments_330_set.html", encoding="utf-8") as fh:
        src = fh.read()
    assert ("The 3.3.0 release bundles six amendments aimed at institutional "
            "Multi-Purpose-Token tokenization:") in src
    for name in SIX:
        assert f"<code>{name}</code>" in src, f"{name} was templated away"


def test_the_host_template_carries_only_the_include():
    """Owner standing rule: the markup lives in the partial, amendments.html
    gets one line. A second copy of the box would drift from this one."""
    with open("templates/amendments.html", encoding="utf-8") as fh:
        src = fh.read()
    assert '{% include "_amendments_330_set.html" %}' in src
    assert 'id="rippled-3-3-0"' not in src, "the box is still inline too"


def test_the_node_version_is_still_templated_and_omitted_when_unknown():
    html = _render(LIVE_ENABLED, node_version="4.1.2")
    assert "(xrpld 4.1.2)" in _tracking(html)
    html = _render(LIVE_ENABLED, node_version=None)
    assert not re.search(r"\(xrpld \d", _tracking(html))
    assert "All six are recognised by our node from the feature RPC." in _tracking(html)
