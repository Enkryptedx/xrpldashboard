"""Upstream-retired amendments render from data; each majority bar names its source.

Why this exists (2026-12-15), two defects with one root:

1. `amendments_network_votes._parse_amendments` SKIPPED every entry the
   aggregator marks `retired` or `obsolete`. Downstream that is
   indistinguishable from "we never fetched it", so /amendments printed no
   vote line at all for XChainBridge and fixXChainRewardRounding while our
   node kept reporting them supported-but-not-enabled. They sat in the
   in-flight list at a live roll-call 0, and the only figure a reader saw was
   a typed October number in the hand-written copy (removed in #300).

2. The page prints TWO majority bars from two sources against two different
   denominators -- our own validations stream, and the Foundation feed -- and
   neither said whose count it was. They can disagree outright: the signed
   leaf for 2026-12-10 carries roll_call votes_needed 29 of unl_size 35
   beside a Foundation threshold_display of "25/30". Unlabelled, that reads
   as one number contradicting itself.

The parser now emits a marker entry carrying the status and NO tally;
amendments_state classifies those into `upstream_obsolete` instead of
`in_flight`; the template labels each bar and prints one reconciliation line
when the denominators differ. Nothing is hardcoded per amendment, so an
amendment the aggregator un-retires returns to in-flight by itself.
"""

from pathlib import Path

import amendments_network_votes as anv
import amendments_state

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "amendments.html"

LIVE_HASH = "2110E4A19966E2EF517C0A8C56A5F35099D7665B0BB89D7B126B30D50B86AAD5"
OBSOLETE_HASH = "C98D98EE9616ACD36E81FDEB8D41D349BF5F1B41DD64A0ABC1FE9AA5EA267E9C"
RETIRED_HASH = "2BF037D90E1B676B17592A8AF55E88DB465398B4B597AE46EECEE1399AB05699"


def _payload():
    """Shaped like the real VHS response, including the obsolete/retired arms."""
    return {
        "amendments": [
            {
                "id": LIVE_HASH,
                "name": "ConfidentialTransfer",
                "threshold": "28/35",
                "consensus": "60.00%",
                "voted": {
                    "count": 24,
                    "validators": [
                        {"unl": "vl.ripple.com"} for _ in range(21)
                    ] + [{"unl": None}, {"unl": None}, {"unl": None}],
                },
            },
            {
                "id": OBSOLETE_HASH,
                "name": "XChainBridge",
                "threshold": "28/35",
                "consensus": "0.00%",
                "obsolete": True,
                "voted": {"count": 3, "validators": []},
            },
            {
                "id": RETIRED_HASH,
                "name": "fixXChainRewardRounding",
                "threshold": "28/35",
                "consensus": "0.00%",
                "retired": True,
                "voted": {"count": 3, "validators": []},
            },
        ]
    }


# ── 1. the parser keeps the status instead of dropping the entry ──

def test_parser_emits_marker_for_obsolete_and_retired():
    out = anv._parse_amendments(_payload(), "http://x", "2026-12-15T21:00:00Z")
    assert out[OBSOLETE_HASH]["upstream_status"] == "obsolete"
    assert out[RETIRED_HASH]["upstream_status"] == "retired"


def test_marker_entries_carry_no_tally():
    """A marker must never be mistaken for a vote count of any kind."""
    out = anv._parse_amendments(_payload(), "http://x", "2026-12-15T21:00:00Z")
    for h in (OBSOLETE_HASH, RETIRED_HASH):
        assert "count" not in out[h], "a retired amendment has no tally to show"
        assert "validations" not in out[h]


def test_live_amendment_still_parses_normally():
    """Guard the guard: the marker path must not swallow real tallies."""
    out = anv._parse_amendments(_payload(), "http://x", "2026-12-15T21:00:00Z")
    live = out[LIVE_HASH]
    assert live["count"] == 21
    assert live["validations"] == 35
    assert live["needed"] == 29
    assert "upstream_status" not in live


def test_absent_hash_still_means_not_fetched():
    """The module contract: MISSING means not fetched, never zero votes."""
    out = anv._parse_amendments({"amendments": []}, "http://x", "i")
    assert out == {}


# ── 2. the state layer moves them out of in-flight ──

class _Fetcher:
    sourcing = "sovereign"

    def call(self, method, params):
        if method == "feature":
            return {
                "features": {
                    LIVE_HASH: {"name": "ConfidentialTransfer", "supported": True,
                                "enabled": False},
                    OBSOLETE_HASH: {"name": "XChainBridge", "supported": True,
                                    "enabled": False},
                    RETIRED_HASH: {"name": "fixXChainRewardRounding",
                                   "supported": True, "enabled": False},
                }
            }
        return {"node": {"Amendments": [], "Majorities": []}, "ledger_index": 109013503}


def _state(monkeypatch):
    parsed = anv._parse_amendments(_payload(), "http://x", "2026-12-15T21:00:00Z")
    monkeypatch.setattr(
        amendments_state.amendments_network_votes,
        "fetch_network_vote_tallies_cached",
        lambda: {"data": parsed, "status": "ok",
                 "as_of_iso": "2026-12-15T21:00:00Z", "source_url": "http://x"},
        raising=True,
    )
    return amendments_state.fetch_amendments_state(fetcher=_Fetcher())


def test_obsolete_amendments_leave_the_in_flight_list(monkeypatch):
    st = _state(monkeypatch)
    in_flight_hashes = {a["hash"] for a in st["in_flight"]}
    assert OBSOLETE_HASH not in in_flight_hashes
    assert RETIRED_HASH not in in_flight_hashes


def test_obsolete_amendments_land_in_their_own_bucket(monkeypatch):
    st = _state(monkeypatch)
    by_hash = {a["hash"]: a for a in st["upstream_obsolete"]}
    assert set(by_hash) == {OBSOLETE_HASH, RETIRED_HASH}
    assert by_hash[OBSOLETE_HASH]["upstream_status"] == "obsolete"
    assert by_hash[RETIRED_HASH]["upstream_status"] == "retired"
    assert st["upstream_obsolete_count"] == 2


def test_live_amendment_stays_in_flight_with_its_vote(monkeypatch):
    """Guard the guard: classification must not empty the in-flight list."""
    st = _state(monkeypatch)
    by_hash = {a["hash"]: a for a in st["in_flight"]}
    assert LIVE_HASH in by_hash
    assert by_hash[LIVE_HASH]["network_vote"]["count"] == 21
    assert st["in_flight_count"] == 1


# ── 3. the template labels each bar and reconciles differing denominators ──

def _src() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def test_each_bar_names_its_source():
    src = _src()
    assert 'data-bar-source="own-node"' in src, "the roll-call bar must name its source"
    assert "Counted from our own node\\'s validations stream." in src
    assert "Counted by the XRPL Foundation validator history" in src


def test_reconciliation_wording_is_as_approved():
    src = _src()
    assert (
        "This bar and the roll-call bar above count against different lists: "
        "the Foundation feed counted"
    ) in src
    assert "validators, while our node heard" in src


def test_reconciliation_line_is_conditional_on_a_real_difference():
    """It must print only when the denominators actually differ."""
    src = _src()
    k = src.find("data-bar-reconcile")
    assert k != -1, "the reconciliation line is missing"
    guard = src[max(0, k - 400):k]
    assert "nv.validations != roll_call.seen" in guard, (
        "the reconciliation line must be gated on the denominators differing, "
        "or it will print on every render and say nothing"
    )


def test_reconciliation_line_counts_what_we_HEARD_not_the_list_size():
    """Owner wording 2026-12-15: "while our node heard [M]".

    `seen` is what our node actually heard, and is the denominator the bar
    above prints ("needs {needed_heard} of {seen}"). `unl_size` is the
    published list size, used by the attendance line. Printing unl_size
    under the word "heard" would be wrong on any round below full
    attendance -- at 34 heard of 35 it would claim we heard 35. Gate and
    value must use the same field.
    """
    src = _src()
    k = src.find("data-bar-reconcile")
    line_end = src.find("</span>", k)
    span = src[max(0, k - 400):line_end]
    assert "roll_call.unl_size" not in span, (
        "the reconciliation line must not print the published list size under "
        "the word 'heard'"
    )
    assert "roll_call.seen" in span


def test_reconciliation_line_drops_the_neither_is_wrong_sentence():
    """Owner cut it 2026-12-15; it must not creep back by habit."""
    src = _src()
    assert "Neither is wrong" not in src
    assert "separate measurements taken at different moments" not in src


def test_obsolete_section_renders_from_state_not_a_name_list():
    src = _src()
    assert "data-upstream-obsolete-section" in src
    assert "{% if state.upstream_obsolete %}" in src, (
        "the section must be driven by state, so an un-retired amendment "
        "returns to in-flight with no copy change"
    )
    for name in ("XChainBridge", "fixXChainRewardRounding"):
        seg = src[src.find("data-upstream-obsolete-section"):]
        assert name not in seg, (
            f"{name} is hardcoded into the obsolete section; it must come from data"
        )


def test_vote_line_guards_against_a_marker_entry():
    """A marker has no .count; the vote strip must not try to render one."""
    assert "amend.network_vote.count is defined" in _src()
