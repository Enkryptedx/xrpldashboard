"""/rlusd must name Ripple's real chain list, and say so from one source.

2027-01-01 audit. templates/rlusd.html said "RLUSD is a stablecoin that lives
on two networks at once -- Ethereum and the XRP Ledger", and the <h1> said
"live across two chains". Ripple's own docs list EIGHT chains, so both were
false claims about RLUSD rather than scope statements about us.

An outside audit flagged it and I first cleared it as "not a bug" by quoting a
DIFFERENT sentence on the page ("computed from both networks", which is a true
scope statement). Grepping the reporter's exact string is what settled it.

THE PROPERTY THAT MATTERS: the chain names are pinned once, in
scripts/rlusd_chain_list_canary.py EXPECTED_CHAINS, and the template is
asserted against that pin here. One source, two consumers -- editing the
template without updating the pin fails, rather than silently leaving the
canary comparing Ripple's page against stale copy. A typed list with no
producer behind it is the exact bug class this batch kept finding.

No DB, no network: the canary's fetch is not exercised here, only its pure
parse/compare functions.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (HERE, os.path.join(HERE, "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from rlusd_chain_list_canary import (  # noqa: E402
    EXPECTED_CHAINS, SOURCE_URL, compare, parse_chains,
)

RLUSD = ("templates", "rlusd.html")


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Jinja {# #} comments stripped -- a 'this text must be gone' assertion
    will otherwise match the comment documenting its removal."""
    return re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)


# --------------------------------------------------------------------------
# The approved copy, verbatim
# --------------------------------------------------------------------------

def test_lede_is_the_approved_wording():
    src = _read(*RLUSD)
    for fragment in (
        "RLUSD is on",
        "8 chains",
        "XRPL, Ethereum, Base, INK, Optimism, Robinhood Chain, Unichain, XRPL EVM",
        "This site tracks XRPL and Ethereum, the two chains RLUSD",
        "launched on. The other six share one contract address.",
    ):
        assert fragment in src, f"missing approved fragment: {fragment!r}"


def test_eight_chains_links_to_ripples_doc():
    src = _read(*RLUSD)
    m = re.search(r'<a href="([^"]+)">8 chains</a>', src)
    assert m, "'8 chains' is not a link"
    assert m.group(1) == SOURCE_URL, (
        f"link points at {m.group(1)}, expected the canary's SOURCE_URL"
    )


def test_h1_describes_our_coverage_not_rlusds_footprint():
    src = _read(*RLUSD)
    assert "<h1>RLUSD · tracked on XRPL and Ethereum</h1>" in src


# --------------------------------------------------------------------------
# The false claims are gone
# --------------------------------------------------------------------------

def test_the_two_networks_claim_is_gone():
    src = _read_no_comments(*RLUSD)
    assert "lives on two networks at once" not in src
    assert "live across two chains" not in src


# --------------------------------------------------------------------------
# One source, two consumers
# --------------------------------------------------------------------------

def test_template_names_exactly_the_pinned_chains_in_order():
    """The guard against the template and the canary drifting apart."""
    src = _read(*RLUSD)
    m = re.search(r"8 chains</a>:\s*(.*?)\.\s*This site tracks", src, re.S)
    assert m, "could not locate the chain list in the lede"
    listed = [c.strip() for c in re.sub(r"\s+", " ", m.group(1)).split(",")]
    assert listed == list(EXPECTED_CHAINS), (
        f"template lists {listed}\nbut EXPECTED_CHAINS pins "
        f"{list(EXPECTED_CHAINS)} -- update BOTH together"
    )


def test_pin_uses_ripples_own_spellings():
    """Ripple writes 'XRPL' not 'XRP Ledger', and 'INK' not 'Ink'."""
    assert "XRPL" in EXPECTED_CHAINS
    assert "XRP Ledger" not in EXPECTED_CHAINS
    assert "INK" in EXPECTED_CHAINS
    assert "Ink" not in EXPECTED_CHAINS


def test_pin_has_eight_chains():
    assert len(EXPECTED_CHAINS) == 8
    assert len(set(EXPECTED_CHAINS)) == 8, "duplicate chain in the pin"


def test_six_non_launch_chains_implied_by_the_copy():
    """'The other six' must equal 8 minus the two we track."""
    tracked = {"XRPL", "Ethereum"}
    assert len([c for c in EXPECTED_CHAINS if c not in tracked]) == 6


# --------------------------------------------------------------------------
# Canary parse + compare (pure)
# --------------------------------------------------------------------------

_SAMPLE = """
## Blockchain explorers

* [XRPL](https://livenet.xrpl.org/accounts/rMxC)
* [Ethereum](https://etherscan.io/token/0x8292)
* [Base](https://basescan.org/token/0x8d58)
* [INK](https://explorer.inkonchain.com/address/0x8d58)
* [Optimism](https://explorer.optimism.io/token/0x8d58)
* [Robinhood Chain](https://robinhoodchain.blockscout.com/token/0x8d58)
* [Unichain](https://unichain.blockscout.com/address/0x8d58)
* [XRPL EVM Sidechain](https://explorer.xrplevm.org/address/0x8d58)
"""


def test_parse_reads_the_explorer_list():
    assert parse_chains(_SAMPLE) == list(EXPECTED_CHAINS)


def test_compare_reports_no_drift_on_todays_page():
    r = compare(parse_chains(_SAMPLE))
    assert r["matches"] is True
    assert r["added"] == [] and r["removed"] == []
    assert r["count"] == 8


def test_compare_detects_an_added_chain():
    r = compare(list(EXPECTED_CHAINS) + ["Solana"])
    assert r["matches"] is False
    assert r["added"] == ["Solana"]
    assert r["removed"] == []


def test_compare_detects_a_removed_chain():
    r = compare([c for c in EXPECTED_CHAINS if c != "INK"])
    assert r["matches"] is False
    assert r["removed"] == ["INK"]


def test_compare_detects_reordering_without_membership_change():
    reordered = list(EXPECTED_CHAINS)
    reordered[0], reordered[1] = reordered[1], reordered[0]
    r = compare(reordered)
    assert r["matches"] is False
    assert r["added"] == [] and r["removed"] == []
    assert r["reordered"] is True


def test_parse_returns_empty_on_a_layout_change():
    """An empty parse must be distinguishable from 'list unchanged' -- the
    canary treats it as a finding about the parser, not a pass."""
    assert parse_chains("# RLUSD token addresses\n\nNo explorer list here.") == []
