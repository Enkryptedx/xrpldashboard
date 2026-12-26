"""Tier labels for the tokens whose cited TOML was audited 2026-10-17.

LABELS ARE CAVEATS, NOT BADGES. This is the thing to understand before
touching any of it, and it is the opposite of the intuitive reading:

  tier             evidence                              renders
  ---------------  ------------------------------------  ----------------------
  toml             TOML names issuer AND code            bare, no qualifier
  domain_fallback  TOML names the issuer address only    "issuer verified via X"
  self_described   nothing the domain confirms           "self-described
                                                          (unverified)"

More evidence means FEWER words, not more. A fully verified token renders
clean; a qualifier is a warning that something is unproven. The precedent is
pinned in test_curation_walker_9.py: TestCert (self_described) asserts the
qualifier IS present, TestXaga (toml) asserts it is absent -- "a toml-tier
token needs no qualifier" -- and that suite's header states XAGa "earns the
full toml tier and renders bare like any other verified token".

So `domain_fallback`'s "issuer verified via X" is not a badge either. It is
a caveat meaning: we confirmed the address is theirs, but NOT that this
ticker is the one they meant.

WHAT THIS CHANGE DOES. Three entries held a tier below their evidence:

  token    cited TOML            ACCOUNTS  CURRENCIES  on-ledger    level
                                 addr hit  code+iss    Domain
  WST      pay.aiic.nz           0         1           matches      currency
  XRT      xrpturbo.com          1         1           matches      currency
  EVE      evecoin.org           1         1           matches      currency
  XAGa     silver.assetiko.com   1         1           matches      currency
  HVI3ESC  hvi3.com              1         0 (no table) matches     issuer

All three move to `toml`, matching the XAGa precedent, and so stop carrying
qualifiers they had not earned.

WST IS THE CAUTIONARY ONE. The first audit scanned [[ACCOUNTS]],
[[ISSUERS]] and [[TOKENS]] -- never [[CURRENCIES]], which is where the
xrp-ledger.toml spec actually pairs a code with an issuer. On that partial
read WST looked like an unreciprocated one-way claim and was briefly
labelled self_described. pay.aiic.nz names it outright:

  {"code": "WST", "issuer": "rBoZPmku6RKZPvZs1wBAWQgUGFALzw9WST",
   "network": "main", "display_decimals": 2}

Its address IS genuinely absent from ACCOUNTS; the proof lives entirely in
CURRENCIES. One table is never enough.

Hermetic: committed token_names.json only. No network, no DB.
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rank_amms  # noqa: E402
import token_label as tl  # noqa: E402

TOML_TIER = "toml"
ONDO_HEX = "4F4E444F00000000000000000000000000000000"
ONDO_KEY = ONDO_HEX + ":"
XAGA_HEX = "5841476100000000000000000000000000000000"
XAGA_KEY = XAGA_HEX + ":rQJ1EbtepKKzx4sBCUtPjvSk8CfiAx2H8e"

UPGRADED = ["WST", "XRT", "EVE"]


@pytest.fixture(scope="module")
def names():
    return json.loads((ROOT / "token_names.json").read_text(encoding="utf-8"))


def entry_for(names, display):
    found = [v for v in names.values()
             if isinstance(v, dict) and v.get("currency_display") == display]
    assert len(found) == 1, f"expected exactly one {display}, got {len(found)}"
    return found[0]


# ── the three upgraded entries ──────────────────────────────────────
class TestCurrencyLevelEarnsTheTomlTier:
    @pytest.mark.parametrize("display", UPGRADED)
    def test_tier_is_toml(self, names, display):
        assert entry_for(names, display)["tier"] == TOML_TIER

    @pytest.mark.parametrize("display", UPGRADED)
    def test_renders_bare_like_xaga(self, names, display):
        """Verified means NO qualifier. Same contract TestXaga pins."""
        should_render, label = tl.render_decision(entry_for(names, display))
        assert should_render is True
        assert label is None, "a toml-tier token needs no qualifier"

    @pytest.mark.parametrize("display", UPGRADED)
    def test_display_is_the_plain_name(self, names, display):
        assert tl.display_labelled(entry_for(names, display)) == display

    @pytest.mark.parametrize("display", UPGRADED)
    def test_no_longer_carries_an_unearned_caveat(self, names, display):
        """Each of these previously rendered either "self-described
        (unverified)" or "issuer verified via ...". Both understated a
        currency-level citation."""
        label = tl.label_for(entry_for(names, display))
        assert label is None


# ── WST: the corrected verdict ──────────────────────────────────────
class TestWstCurrencyLevel:
    """Replaces TestWstUnreciprocated, which pinned the wrong conclusion.

    pay.aiic.nz does NOT list this address in [[ACCOUNTS]] -- that is what
    made it look unreciprocated. Its [[CURRENCIES]] table names code WST
    against this exact issuer, so the domain confirms the pairing outright.
    """

    def test_tier_is_toml_not_self_described(self, names):
        e = entry_for(names, "WST")
        assert e["tier"] == TOML_TIER
        assert e["tier"] != tl.SELF_DESCRIBED

    def test_does_not_render_the_unverified_caveat(self, names):
        label = tl.label_for(entry_for(names, "WST"))
        assert label != tl.LABEL_SELF_DESCRIBED
        assert label is None

    def test_citation_still_points_at_the_reciprocating_domain(self, names):
        assert tl.cited_domain(entry_for(names, "WST")) == "pay.aiic.nz"


# ── XAGa: the precedent this follows ────────────────────────────────
class TestXagaPrecedentUnchanged:
    """Not re-litigated here (test_curation_walker_9.py owns XAGa); asserted
    only so the three upgrades provably match it."""

    def test_xaga_is_toml_and_bare(self, names):
        should_render, label = tl.render_decision(names[XAGA_KEY])
        assert names[XAGA_KEY]["tier"] == TOML_TIER
        assert should_render is True and label is None

    @pytest.mark.parametrize("display", UPGRADED)
    def test_upgraded_entries_render_identically_to_xaga(self, names, display):
        assert tl.label_for(entry_for(names, display)) == \
            tl.label_for(names[XAGA_KEY])


# ── HVI3ESC: issuer-level keeps its caveat ──────────────────────────
class TestIssuerLevelKeepsItsCaveat:
    """hvi3.com has no [[CURRENCIES]] table, so only the address is
    confirmed. The qualifier stays, because the ticker is still unproven."""

    def test_tier_is_domain_fallback(self, names):
        assert entry_for(names, "HVI3ESC")["tier"] == tl.DOMAIN_FALLBACK

    def test_still_renders_the_issuer_level_caveat(self, names):
        assert tl.display_labelled(entry_for(names, "HVI3ESC")) == \
            "HVI3ESC \u00b7 issuer verified via hvi3.com"

    def test_issuer_level_is_noisier_than_currency_level(self, names):
        """The ladder, stated as a test: weaker evidence renders MORE text."""
        issuer_level = tl.label_for(entry_for(names, "HVI3ESC"))
        currency_level = tl.label_for(entry_for(names, "XRT"))
        assert issuer_level is not None
        assert currency_level is None


# ── ONDO: still untouched ───────────────────────────────────────────
class TestOndoSentinelUntouched:
    """A null-canonical brand-protection sentinel from 21878e8, not a token.

    Its empty `issuer` is the MECHANISM: an entry keyed '<hex>:' registers
    the brand with an EMPTY allowlist, so every XRPL issuer of that code
    fails membership and flags as spoofing on /pools. A verification tier is
    meaningless without an issuer to verify.
    """

    def test_issuer_is_deliberately_empty(self, names):
        assert names[ONDO_KEY]["issuer"] == ""

    def test_has_no_tier(self, names):
        assert "tier" not in names[ONDO_KEY]

    def test_citation_still_registers_the_protected_brand(self, names):
        """load_verified_brands() gates on `verified_via` containing
        'xrp-ledger.toml'. Rewriting that citation silently disables ONDO
        brand protection."""
        assert "xrp-ledger.toml" in names[ONDO_KEY]["verified_via"]
        brands = rank_amms.load_verified_brands()
        assert ONDO_HEX in brands
        assert brands[ONDO_HEX] == set(), "allowlist must stay EMPTY"

    def test_every_ondo_issuer_fails_membership(self):
        allow = rank_amms.load_verified_brands().get(ONDO_HEX, set())
        for probe in ("rondoSPOOFvanity1111",
                      "rHuiXXjHLpMP8ZE9sSQU5aADQVWDwv6h5p"):
            assert probe not in allow


# ── blast radius ────────────────────────────────────────────────────
def test_tier_census_is_exact(names):
    """Guards against a bulk retag: 4 currency-level (XAGa + the three
    upgraded), 1 two-way issuer-level (HVI3ESC), 2 one-way (BOTC, DATEC).

    domain_fallback 1 -> 3 -> 1 on 2026-11-12. BOTC (060B0AE9) and DATEC
    (060B0AEA) were published at issuer level citing the operator's own
    www.xrptokenizer.app TOML, then SPLIT OUT the same day into the new
    `domain_listed` tier, because `domain_fallback` had been conflating
    two opposite evidence states under one word:

      HVI3ESC   TOML names the address AND the issuer's on-ledger Domain
                reads "hvi3.com" -- both legs present, only the currency
                level missing. Keeps "issuer verified via <host>".
      BOTC      TOML names the address and the AccountRoot carries NO
      DATEC     Domain field at all -- the ledger never confirms it.
                Moves to "listed by <host> ... not confirmed on-ledger".

    Both reads taken from our own node 2026-11-12. The owner caught the
    overstatement before merging the render PR: a one-way claim was
    borrowing the word "verified" from a two-way one.

    An MPT still can never reach `toml` -- a [[CURRENCIES]] block cannot
    describe one -- so issuer level remains the ceiling for both tiers.
    Per-entry evidence lives in test_curate_botc_datec_scpo.py.

    2026-11-20 (anchor #16 carve-out), toml 4 -> 5 and domain_fallback
    1 -> 3:

      YELLOW   classic 40-char currency 59454C4C4F5700...; yellow.org's
               TOML names the issuer in [[ACCOUNTS]] AND pairs that exact
               code with that exact issuer in [[CURRENCIES]], and the
               issuer's on-ledger Domain reads "yellow.org" -- both legs,
               currency level, so `toml`.
      LOOM     MPTs on r9avT7NURuqC.../r3kP6sdZcTjt..., both carrying
      HVI3     on-ledger Domain "hvi3.com", both named in that TOML's
               [[ACCOUNTS]] (5 blocks). It serves ZERO [[CURRENCIES]]
               blocks and one could not describe an MPT anyway, so they
               join HVI3ESC at `domain_fallback` -- issuer level only.

    domain_listed stays 2: nothing in this pass was a one-way claim.

    2026-11-22 (XLS-26 pass), toml 5 -> 54. The 49 added are the
    toml-cited entries that the repo's OWN two_way_toml_verifier scored
    currency-level AND reverse-leg-passing, run over all 53 against our own
    node. Evidence for every one is committed as
    tests/fixtures/two_way_verifier_53_2026-11-22.json, and each entry
    carries its own `tier_reason` + `tier_evidence`.

    45 of the 49 matched through the core spec's [[CURRENCIES]]; 4 matched
    through XLS-26's [[TOKENS]] (RLUSD @ ripple.com and OUSG @ ondo.finance
    among them), which is why the owner's XLS-26 ruling was needed before
    this retag could happen at all.

    domain_fallback deliberately stays 3 and domain_listed 2: NONE of the 49
    landed at issuer level. An earlier hand-rolled reader said 7 of them did,
    but it read a `currency` field that token_names.json does not have, so
    3-char codes produced no candidate to pair. The repo verifier was right.

    Four of the 53 are untouched on purpose: 3 could not be confirmed
    (aigent.run HTTP 404, www.reaper.financial x2 DNS failure) and 1 is the
    ONDO null-canonical brand-protection sentinel, which has an empty issuer
    and so fails a two-way check by design."""
    toml_tier = {k for k, v in names.items()
                 if isinstance(v, dict) and v.get("tier") == TOML_TIER}
    df = {k for k, v in names.items()
          if isinstance(v, dict) and v.get("tier") == tl.DOMAIN_FALLBACK}
    dl = {k for k, v in names.items()
          if isinstance(v, dict) and v.get("tier") == tl.DOMAIN_LISTED}
    # 2026-12-11 (second curation pass of the day): toml 69 -> 79, +10.
    # The 15 `toml-cited` SOURCE-LABEL entries were measured with a
    # four-table TOML parse ([[ACCOUNTS]]/[[CURRENCIES]] spec plus
    # [[ISSUERS]]/[[TOKENS]] non-spec), not a substring match: 14
    # currency-level, 0 issuer-level-only, 1 fetch-fail (aixrp, aigent.run
    # 404). The reverse leg was read from our own node and matched the cited
    # host 15 of 15, with Domain normalised.
    #
    # Ten of the 14 earned `toml` here per the Nov 22 rule that
    # currency-level evidence is what the tier requires: ASC, RPR, WLBN,
    # XA3, XTO, M2N, Beef, Water, Butter, Bread. domain_fallback is
    # deliberately unmoved at 10 -- none of these was issuer-level.
    #
    # The other four currency-level names (ADEF/AEMX/AENG/ASEM) were HIDDEN
    # instead, not tiered: currency-level attestation proves the operator's
    # domain names that exact token and proves nothing about an
    # index-tracking claim, same basis as ANDX/ASPX. aixrp stays untiered.
    #
    # Counted, not re-baselined: a control run of this file at origin/main
    # passed 30/30, so the only thing that moved is this total, by exactly
    # the ten tierings.
    #
    # 2026-12-25 (PR #319, ccf656b): toml 79 -> 80, +1 -- XRPL
    # (5852504C...:rXrpGJyb1hNETtPGghHwXRxb7uw3mYVU3), decided VISIBLE in the
    # anchor #21 gate-5 carve-out. A classic 40-hex currency whose citation is
    # reciprocated on BOTH legs and at CURRENCY level, which is what this tier
    # requires: xrpl.systems' TOML names the exact issuer in [[ISSUERS]] and
    # pairs code XRPL with that same issuer in [[CURRENCIES]] and [[TOKENS]],
    # while the issuer's on-ledger Domain reads back `xrpl.systems` exactly.
    # Fetched on the first attempt (HTTP 200), so no negative verdict is
    # resting on a blip.
    #
    # The "XRP" substring in its ticker is the project's own name, not an
    # imitation of the native asset -- and the lookalike rule is automatic for
    # MPTs only, so a classic currency could not have been held by it anyway;
    # holding this one would have required the explicit review marker.
    #
    # Counted, not re-baselined: a control run of this file at origin/main
    # (1748e18) passed 30/30 while the branch failed here, so the only thing
    # that moved is this total, by exactly the one tiering.
    #
    # 2026-12-25, LATER THE SAME DAY: toml 80 -> 79, -1 -- the SAME XRPL
    # entry, `tier` back to UNSET by owner decision. None of the citation
    # evidence above was disproved and none of it was removed: `source`,
    # `verified_via` and both legs still stand, and the entry still cites
    # xrpl.systems. What failed is the RENDER. The top tier renders BARE by
    # the caveat ladder, and the `display_suffix` meant to fill the emptied
    # qualifier slot with "XRPL.systems" reaches no reader -- /tokens and the
    # token page each assemble their own `display` string (token_data.py
    # fetch_token_data, and the /tokens row builder in app.py), and
    # _build_inferred_label_lookup behind /tokens/labels.json is a third
    # assembler keyed on the category-inferred map, so the
    # display_labelled() chokepoint the suffix was added to is bypassed.
    # Measured at ccf656b: 0 occurrences of "XRPL <dot> XRPL.systems" on
    # either surface and a bare ">XRPL<" heading on the token page. So the
    # tiering shipped the ticker with NO tag at all -- strictly worse than
    # untiered. With `tier` unset, source_label() fills the slot again and
    # the row reads "XRPL <dot> unconfirmed" ("source cited - could not
    # confirm" in full), which is fewer claims, not more.
    #
    # Deliberately NOT in this -1: the other 19 curation decisions from #319
    # (8 bulk_serial_mint_unreviewed, 6 owner_suppressed_unreviewed, 2
    # impersonation_risk_pending_review, 2 placeholder_unfinished_issuance,
    # 1 self_declared_test) all stand untouched, so the suppressed total in
    # tests/test_curation_walker_9.py stays 313 and domain_fallback stays 10.
    #
    # Counted, not re-baselined: a control run of this file at ccf656b passed
    # 30/30 while this branch failed here, so the only thing that moved is
    # this total, by exactly the one untiering.
    assert len(toml_tier) == 79, f"toml tier drifted: {sorted(toml_tier)}"
    # 2026-11-22 (brands made explicit): domain_fallback 3 -> 9. The six
    # issuer-level passes held that morning (Opulence, DEV, XPN, Xspence,
    # HVI Spike Te, THE Y PASS) are now tiered. They were held because
    # labelling them needed a verified_via citation, and the OLD
    # load_verified_brands() enrolled a protected brand on that substring
    # alone -- so the label dragged six new families with it (73 -> 79).
    # Enrolment is now declared (brand_protected / brand_allowlist), so a
    # citation carries no brand meaning and these land as a pure labelling
    # change. Families stay at 73.
    #
    # 2026-11-27 (anchor #17 carve-out): domain_fallback 9 -> 10. WRENCH
    # (05A02A1D...:rEPggA3ebaVf82Jj3NFnDXntYZGBaFWYp2) joins LOOM/HVI3/
    # HVI3ESC at issuer level on the same host: hvi3.com's TOML names that
    # issuer address AND the issuer's on-ledger Domain resolves back to
    # hvi3.com, both legs read from our own node, recorded in the entry's
    # own tier_reason + tier_evidence (match_level=issuer,
    # reverse_leg=True, verifier=two_way_toml_verifier_walker.
    # _find_toml_match). hvi3.com serves ZERO [[CURRENCIES]] blocks and one
    # could not describe an MPT anyway, so `toml` is unreachable and issuer
    # level is the ceiling -- which is why toml stays 69 and domain_listed
    # stays 2 (nothing in this pass was a one-way claim).
    assert len(df) == 10, f"domain_fallback drifted: {sorted(df)}"
    assert len(dl) == 2, f"domain_listed drifted: {sorted(dl)}"


def test_two_way_and_one_way_say_different_things(names):
    """The whole point of the split: the two tiers must never render the
    same sentence, and only the two-way one may say "verified"."""
    two_way = [v for v in names.values()
               if isinstance(v, dict) and v.get("tier") == tl.DOMAIN_FALLBACK]
    one_way = [v for v in names.values()
               if isinstance(v, dict) and v.get("tier") == tl.DOMAIN_LISTED]
    assert two_way and one_way, "both tiers must have a live example"

    for v in two_way:
        label = tl.label_for(v)
        assert label == f"issuer verified via {tl.cited_domain(v)}"

    for v in one_way:
        label = tl.label_for(v)
        assert label == (f"listed by {tl.cited_domain(v)} "
                         f"\u00b7 not confirmed on-ledger")
        # A one-way claim must not borrow the stronger tier's word.
        assert "verified" not in label
        assert "not confirmed on-ledger" in label


def test_self_described_entries_all_keep_their_caveat(names):
    """The inverse guard: upgrading three entries must not have loosened the
    rule that an unverified name always discloses."""
    for v in names.values():
        if not isinstance(v, dict) or v.get("tier") != tl.SELF_DESCRIBED:
            continue
        if v.get("suppressed"):
            continue
        assert tl.label_for(v) is not None


def test_no_verification_caveat_renders_without_a_host(names):
    """Both host-interpolating tiers must fall back to the self-described
    string when cited_domain() is empty -- never 'issuer verified via
    None' and never 'listed by None'."""
    for v in names.values():
        if not isinstance(v, dict) or v.get("tier") not in (
                tl.DOMAIN_FALLBACK, tl.DOMAIN_LISTED):
            continue
        label = tl.label_for(v)
        assert "None" not in label
        assert tl.cited_domain(v), f"domain_fallback without host: {v}"
