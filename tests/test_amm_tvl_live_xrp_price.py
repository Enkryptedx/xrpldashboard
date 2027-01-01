"""TVL must be priced with the LIVE XRP price, never a committed literal.

Regression cover for the 2027-01-01 finding: rank_amms.py carried
`XRP_USD_PRICE = 1.44` from commit 676c60a (2026-05-06, "Launch state") and
never updated it. Every tvl_usd row the ranker ever wrote priced XRP at
$1.44. On 2027-01-01 the live price was $0.7495, so the published /pools
total read $36.84M against a real ~$19.2M -- 1.92x too high, uniform to four
decimal places across all 22,297 priced pools.

The bug was not a wrong number, it was a number with NO source. These tests
pin the two properties that make that unrepresentable:

  1. There is no fallback price constant. The module default is None, so a
     pass that fails to resolve a live price cannot quietly price anything.
  2. The XRP leg's peg_usd is whatever resolve_xrp_price() published --
     not a literal, not a default argument.
"""

import ast
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import rank_amms  # noqa: E402


REPO = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _restore_price():
    """Never let one test's published price leak into another."""
    before = rank_amms.XRP_USD_PRICE
    yield
    rank_amms.XRP_USD_PRICE = before


def _fetcher(payload):
    return lambda: payload


# --------------------------------------------------------------------------
# 1. No fallback constant
# --------------------------------------------------------------------------

def test_module_default_price_is_none_not_a_literal():
    """Import-time default must be None so nothing can price without a fetch.

    If this ever goes back to a float, a failed price fetch silently prices
    the whole index off a stale guess -- the exact 2026-05-06 regression.
    """
    src = (REPO / "rank_amms.py").read_text()
    tree = ast.parse(src)
    assigned = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "XRP_USD_PRICE"
            for t in node.targets
        )
    ]
    assert len(assigned) == 1, "XRP_USD_PRICE should be assigned once at module level"
    value = assigned[0].value
    assert isinstance(value, ast.Constant) and value.value is None, (
        "XRP_USD_PRICE must default to None; a numeric default is a silent "
        "fallback price and reintroduces the $1.44 bug"
    )


def test_no_hardcoded_144_price_literal_remains():
    """The specific literal that shipped wrong for ~240 days."""
    tree = ast.parse((REPO / "rank_amms.py").read_text())
    floats = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, float)
    ]
    assert 1.44 not in floats, "the $1.44 price literal must not come back"


# --------------------------------------------------------------------------
# 2. resolve_xrp_price contract
# --------------------------------------------------------------------------

def test_resolve_publishes_live_price():
    got = rank_amms.resolve_xrp_price(_fetcher({"price": 0.749465, "error": None}))
    assert got == pytest.approx(0.749465)
    assert rank_amms.XRP_USD_PRICE == pytest.approx(0.749465)


def test_resolve_raises_on_fetch_error_and_leaves_price_unset():
    rank_amms.XRP_USD_PRICE = None
    with pytest.raises(RuntimeError, match="unavailable"):
        rank_amms.resolve_xrp_price(_fetcher({"error": "amm_info failed"}))
    assert rank_amms.XRP_USD_PRICE is None, (
        "a failed fetch must not leave a usable price behind"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"price": None, "error": None},
        {"price": "not-a-number", "error": None},
        {"error": None},
        {},
    ],
    ids=["none", "garbage-string", "missing-key", "empty"],
)
def test_resolve_raises_on_malformed_price(payload):
    with pytest.raises(RuntimeError):
        rank_amms.resolve_xrp_price(_fetcher(payload))


@pytest.mark.parametrize(
    "price",
    [0, 0.0, -1.0, 1000.0, 50000.0],
    ids=["zero-int", "zero-float", "negative", "at-ceiling", "absurd"],
)
def test_resolve_refuses_insane_prices(price):
    """Zero would zero out the index; a huge value means misread reserves."""
    with pytest.raises(RuntimeError, match="sane range|malformed"):
        rank_amms.resolve_xrp_price(_fetcher({"price": price, "error": None}))


def test_resolve_handles_fetcher_returning_none():
    with pytest.raises(RuntimeError):
        rank_amms.resolve_xrp_price(lambda: None)


# --------------------------------------------------------------------------
# 3. The resolved price is what actually prices the XRP leg
# --------------------------------------------------------------------------

def test_xrp_leg_peg_tracks_resolved_price():
    """normalize_pair must read the published price, not a literal."""
    rank_amms.resolve_xrp_price(_fetcher({"price": 0.80, "error": None}))
    _pair, meta_a, _meta_b, kind = rank_amms.normalize_pair(
        {"currency": "XRP"},
        {"currency": "ABC", "issuer": "rIssuer"},
        pegs={},
    )
    assert kind == "xrp_first"
    assert meta_a["currency"] == "XRP"
    assert meta_a["peg_usd"] == pytest.approx(0.80)


def test_changing_the_price_changes_the_leg():
    """Two different resolutions must not return the same peg."""
    rank_amms.resolve_xrp_price(_fetcher({"price": 0.50, "error": None}))
    _p, first, _b, _k = rank_amms.normalize_pair(
        {"currency": "XRP"}, {"currency": "ABC", "issuer": "r1"}, pegs={}
    )
    rank_amms.resolve_xrp_price(_fetcher({"price": 2.00, "error": None}))
    _p, second, _b, _k = rank_amms.normalize_pair(
        {"currency": "XRP"}, {"currency": "ABC", "issuer": "r1"}, pegs={}
    )
    assert first["peg_usd"] == pytest.approx(0.50)
    assert second["peg_usd"] == pytest.approx(2.00)


def test_estimated_tvl_matches_two_times_xrp_leg_at_live_price():
    """The arithmetic Charlie did by hand, pinned.

    An estimated pool is 2x the XRP side. At $0.7495 a 2,606,231 XRP leg is
    ~$3.91M, not the $7.51M that $1.44 produced.
    """
    price = 0.749465
    rank_amms.resolve_xrp_price(_fetcher({"price": price, "error": None}))
    xrp_leg = 2_606_231.0
    expected = xrp_leg * rank_amms.XRP_USD_PRICE * 2
    assert expected == pytest.approx(3_906_705.6, rel=1e-4)
    # and the old constant really was 1.92x this
    assert (xrp_leg * 1.44 * 2) / expected == pytest.approx(1.9214, rel=1e-3)


# --------------------------------------------------------------------------
# 4. USD pegs come from issuer identity, NOT a self-declared category
# --------------------------------------------------------------------------

RLUSD = (
    "524C555344000000000000000000000000000000",
    "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De",
)
USDC = (
    "5553444300000000000000000000000000000000",
    "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE",
)
# The MPT that imitates RLUSD. Carries category "stablecoin" and
# suppressed="impersonation_risk_pending_review" in token_names.json.
NRLUSD = (
    "0676F8A235751C19C05C8CF45F126678B7EC0043A18B7937",
    "rn1Cfabnm75yc9vnE9DQZWBK4waEdrmhaq",
)


def test_category_based_pegging_is_gone():
    """The unsafe mechanism must not exist in the module at all.

    `cat in {"stablecoin","fiat"}` pegged no real stablecoin and would have
    pegged an impersonator the moment someone widened the set.
    """
    src = (REPO / "rank_amms.py").read_text()
    assert "USD_PEGGED_CATEGORIES" not in src


def test_real_stablecoins_are_pegged_by_issuer():
    pegs = rank_amms.load_token_pegs()
    assert pegs[RLUSD]["peg_usd"] == 1.00
    assert pegs[USDC]["peg_usd"] == 1.00


def test_impersonator_is_not_pegged_despite_stablecoin_category():
    """THE load-bearing test. NRLUSD self-declares category 'stablecoin'.

    If this fails, a suppressed impersonation-risk token gets a $1.00 peg and
    its pool inflates into the public TVL rankings.
    """
    pegs = rank_amms.load_token_pegs()
    entry = pegs.get(NRLUSD)
    if entry is not None:
        assert entry["peg_usd"] is None, (
            "NRLUSD imitates RLUSD and must never receive a USD peg"
        )


def test_only_allowlisted_issuers_are_ever_pegged():
    """No token outside the allowlist may carry a peg, whatever it claims."""
    pegs = rank_amms.load_token_pegs()
    pegged = {k for k, v in pegs.items() if v["peg_usd"] is not None}
    assert pegged <= set(rank_amms.USD_PEG_ISSUERS), (
        f"unexpected pegged tokens outside the allowlist: "
        f"{pegged - set(rank_amms.USD_PEG_ISSUERS)}"
    )


def test_allowlisted_issuer_pegs_even_without_token_names_entry(monkeypatch):
    """The peg is ours, not token_names.json's."""
    monkeypatch.setattr(rank_amms, "load_json", lambda *a, **k: {})
    pegs = rank_amms.load_token_pegs()
    assert pegs[RLUSD]["peg_usd"] == 1.00
    assert pegs[USDC]["peg_usd"] == 1.00


def test_xrp_rlusd_pool_is_now_exact_not_estimated():
    """Both legs priced => tvl_status 'exact', which /pools claims in copy.

    Before this change zero pools were ever 'exact' while the page told
    readers USD-pegged pairs were.
    """
    rank_amms.resolve_xrp_price(_fetcher({"price": 0.749465, "error": None}))
    pegs = rank_amms.load_token_pegs()
    _pair, meta_a, meta_b, kind = rank_amms.normalize_pair(
        {"currency": "XRP"},
        {"currency": RLUSD[0], "issuer": RLUSD[1]},
        pegs=pegs,
    )
    assert kind == "xrp_first"
    assert meta_a["peg_usd"] == pytest.approx(0.749465)
    assert meta_b["peg_usd"] == 1.00, "RLUSD leg must price at $1.00"


def test_impersonator_pool_stays_estimated():
    """An NRLUSD pool must fall back to 2x-XRP, never anchor on a fake peg."""
    rank_amms.resolve_xrp_price(_fetcher({"price": 0.749465, "error": None}))
    pegs = rank_amms.load_token_pegs()
    _pair, _meta_a, meta_b, _kind = rank_amms.normalize_pair(
        {"currency": "XRP"},
        {"currency": NRLUSD[0], "issuer": NRLUSD[1]},
        pegs=pegs,
    )
    assert meta_b["peg_usd"] is None


# --------------------------------------------------------------------------
# 5. amm_scan_pools.py -- the twin literal, and one shared allowlist
# --------------------------------------------------------------------------

def test_scan_pools_has_no_price_literal():
    """The twin of rank_amms' $1.44, committed the same day in 676c60a."""
    tree = ast.parse((REPO / "amm_scan_pools.py").read_text())
    floats = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, float)
    ]
    assert 1.44 not in floats
    assigned = [
        t.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    ]
    assert "XRP_USD_PRICE" not in assigned, (
        "amm_scan_pools must not define its own price constant"
    )


def test_scan_pools_has_no_category_pegging():
    src = (REPO / "amm_scan_pools.py").read_text()
    assert "USD_PEGGED_CATEGORIES" not in src


def test_both_modules_share_one_allowlist():
    """Two divergent copies ({"stablecoin"} vs {"stablecoin","fiat"}) is how
    this drifted unnoticed for 240 days. One source, imported twice."""
    import amm_scan_pools
    import usd_pegs

    assert rank_amms.USD_PEG_ISSUERS is usd_pegs.USD_PEG_ISSUERS
    assert amm_scan_pools.peg_for is usd_pegs.peg_for


def test_scan_pools_known_tokens_peg_only_allowlisted_issuers():
    import amm_scan_pools

    pegged = {
        (t["currency"], t["issuer"])
        for t in amm_scan_pools.KNOWN_TOKENS
        if t["usd_peg"] is not None
    }
    assert pegged <= set(usd_pegs_keys()), (
        f"unexpected pegged tokens: {pegged - set(usd_pegs_keys())}"
    )


def usd_pegs_keys():
    import usd_pegs

    return usd_pegs.USD_PEG_ISSUERS.keys()


def test_scan_pools_does_not_peg_the_impersonator():
    import amm_scan_pools

    for t in amm_scan_pools.KNOWN_TOKENS:
        if t["currency"] == NRLUSD[0] and t["issuer"] == NRLUSD[1]:
            assert t["usd_peg"] is None, (
                "NRLUSD self-declares category 'stablecoin' and must stay unpegged"
            )


def test_peg_for_contract():
    import usd_pegs

    assert usd_pegs.peg_for(*RLUSD) == 1.00
    assert usd_pegs.peg_for(*USDC) == 1.00
    assert usd_pegs.peg_for(*NRLUSD) is None
    assert usd_pegs.peg_for("deadbeef", "rNobody") is None
    # A real RLUSD currency code under the WRONG issuer must not peg.
    assert usd_pegs.peg_for(RLUSD[0], "rImpostorIssuerAccount") is None


def test_usd_pegs_is_dependency_free():
    """app.py imports amm_scan_pools, which imports this -- keep it light."""
    tree = ast.parse((REPO / "usd_pegs.py").read_text())
    imports = [
        n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
    ]
    assert imports == [], "usd_pegs must import nothing"


def test_pools_legend_matches_issuer_based_reality():
    """The :771 legend must not claim a broader anchor than the code applies."""
    html = (REPO / "templates" / "pools.html").read_text()
    assert "matched by issuing account, not by name" in html
    assert "Pools with a USD-pegged token on one side are" not in html, (
        "legend still implies any USD-pegged token anchors; only allowlisted "
        "issuers do"
    )
