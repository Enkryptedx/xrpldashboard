"""LP tokens are EXEMPT from the identity tier ladder (Charlie, 2026-12-02).

An AMM pool account cannot publish an XRPL TOML or attest to anything, so
"self-described" -- which asserts the issuer described ITSELF -- was false for
all 43 lp_token rows in token_category_current. #229 hid the badge at the
template; this moves the fix to the source, so /tokens, /check, /whales and
the token detail page all stop making the claim.

Design the tests pin:
  * TIER_LP_EXEMPT is NOT a sixth rung -- it must stay out of KNOWN_TIERS, or
    live_tier_counts() would count it as an identity tier and
    signed_verified_tokens could rank it as a ticker's "strongest".
  * Consumers render it via title_case_tier() -> the LP_NEUTRAL_LABEL that
    #229 already established, so no caller needs its own LP branch.
  * An exempt row must never reach _try_elevate (no TOML fetch for a pool).
"""

import pytest

import db
import shared_tier_verifier as stv
from token_label import LP_CATEGORY, LP_NEUTRAL_LABEL


class _Cur:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink

    def execute(self, sql, params=None):
        self._sink.append((" ".join(str(sql).split()), list(params or [])))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *x):
        return False


class _Conn:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink

    def cursor(self):
        return _Cur(self._rows, self._sink)

    def __enter__(self):
        return self

    def __exit__(self, *x):
        return False


@pytest.fixture
def pg(monkeypatch):
    """Stub the DB; returns the statement sink so a test can read the SQL."""
    sink = []

    def _mk(rows):
        monkeypatch.setattr(db, "pg_available", lambda: True, raising=True)
        monkeypatch.setattr(db, "pg_connect",
                            lambda *a, **k: _Conn(rows, sink), raising=True)
        return sink

    return _mk


# -- the sentinel is not a tier ---------------------------------------

def test_lp_exempt_is_not_in_known_tiers():
    """THE load-bearing assertion. In KNOWN_TIERS it would be counted as an
    identity tier by live_tier_counts and become a real rung."""
    assert stv.TIER_LP_EXEMPT not in stv.KNOWN_TIERS
    assert stv.KNOWN_TIERS == (
        stv.TIER_VERIFIED, stv.TIER_SELF_DESCRIBED, stv.TIER_LABELED,
        stv.TIER_BARE, stv.TIER_UNKNOWN,
    )


def test_lp_exempt_renders_as_the_229_label():
    assert stv.title_case_tier(stv.TIER_LP_EXEMPT) == LP_NEUTRAL_LABEL
    assert stv.title_case_tier(stv.TIER_LP_EXEMPT) == "LP token \u00b7 pool share"


def test_lp_exempt_can_never_be_a_tickers_strongest_tier():
    """signed_verified_tokens ranks tiers by _SITE_TIER_STRENGTH.get(t, 0);
    an unranked sentinel scores 0 and loses to every real tier."""
    import signed_verified_tokens as svt
    assert svt._SITE_TIER_STRENGTH.get(stv.TIER_LP_EXEMPT, 0) == 0


# -- resolve_tier -----------------------------------------------------

def test_resolve_tier_exempts_an_lp_token(pg):
    pg([("self-described", LP_CATEGORY, "db-registry:curator", "lp_derived",
         None)])
    rec = stv.resolve_tier("030031C4", "rPool", elevate=False)
    assert rec.tier == stv.TIER_LP_EXEMPT
    assert rec.category == LP_CATEGORY
    assert stv.title_case_tier(rec.tier) == LP_NEUTRAL_LABEL


def test_resolve_tier_leaves_non_lp_tiers_alone(pg):
    pg([("self-described", "wrapped_bridge", "db-registry:curator",
         "https://example.com/.well-known/xrp-ledger.toml", None)])
    rec = stv.resolve_tier("USDC", "rIssuer", elevate=False)
    assert rec.tier == stv.TIER_SELF_DESCRIBED
    assert stv.title_case_tier(rec.tier) == "Self-Described"


def test_an_lp_token_never_reaches_elevation(pg, monkeypatch):
    """elevate=True must not attempt a TOML fetch for a pool account."""
    def _boom(rec):
        raise AssertionError("_try_elevate called for an LP token")

    monkeypatch.setattr(stv, "_try_elevate", _boom, raising=True)
    pg([("self-described", LP_CATEGORY, "db-registry:curator", "lp_derived",
         None)])
    assert stv.resolve_tier("030031C4", "rPool", elevate=True).tier == (
        stv.TIER_LP_EXEMPT)


# -- resolve_all_map (the /tokens badge) ------------------------------

def test_resolve_all_map_exempts_lp_on_the_db_layer(pg, monkeypatch):
    monkeypatch.setattr(stv, "_load_hero_snapshot", lambda: {}, raising=True)
    pg([("030031C4", "rPool", "self-described", LP_CATEGORY),
        ("USDC0000", "rReal", "verified", "wrapped_bridge")])
    out, src = stv.resolve_all_map()
    assert out["030031C4|rPool"] == stv.TIER_LP_EXEMPT
    assert out["USDC0000|rReal"] == stv.TIER_VERIFIED


def test_resolve_all_map_exempts_lp_on_the_snapshot_layer(monkeypatch):
    """DB-out fallback must not resurrect the false claim."""
    monkeypatch.setattr(db, "pg_available", lambda: False, raising=True)
    monkeypatch.setattr(stv, "_load_hero_snapshot", lambda: {"tiers": {
        "lookup": {"030031C4|rPool": {"tier": "SELF_DESCRIBED",
                                      "category": LP_CATEGORY}}}},
        raising=True)
    out, src = stv.resolve_all_map()
    # NOTE pre-existing, not introduced here: the snapshot layer stores
    # out[k.upper()], which uppercases the WHOLE key including the issuer,
    # while the DB layer uppercases only currency_hex. Asserting the real
    # shape rather than the one the DB layer uses.
    assert out["030031C4|RPOOL"] == stv.TIER_LP_EXEMPT
    assert src == "hero-snapshot-only"


# -- live_tier_counts (the hero strip) -------------------------------

def test_live_tier_counts_excludes_lp_rows(pg, monkeypatch):
    monkeypatch.setattr(stv, "_load_hero_snapshot", lambda: {}, raising=True)
    sink = pg([("self-described", 14), ("verified", 51)])
    counts, src = stv.live_tier_counts()
    assert src == "db-registry"
    sql, params = sink[-1]
    assert "category IS DISTINCT FROM %s" in sql, sql
    assert params == [LP_CATEGORY], params
    assert counts[stv.TIER_SELF_DESCRIBED] == 14
    assert stv.TIER_LP_EXEMPT not in counts
