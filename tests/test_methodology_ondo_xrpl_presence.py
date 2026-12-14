"""/methodology does not claim Ondo has no XRPL presence.

WHY. The served copy read:

    This same wallet also issues a fabricated ONDO token (Ondo's governance
    token is Ethereum-only -- no XRPL presence) and pairs with the BlackRock
    and Franklin Templeton vanity wallets in self-referential spoof pools.

Two defects in one parenthetical, both verified read-only on 2026-12-14:

1. "no XRPL presence" is refuted by three independent primary sources, and the
   page itself cites the first one three lines higher up:
     * Ondo's own https://ondo.finance/.well-known/xrp-ledger.toml (HTTP 200)
       declares [[TOKENS]] currency = "OUSG" with
       issuer = "rHuiXXjHLpMP8ZE9sSQU5aADQVWDwv6h5p", plus a matching
       [[ISSUERS]] block.
     * Ondo's own https://docs.ondo.finance/addresses.md carries a section
       headed "### XRP Ledger" under OUSG naming that same issuer, an OUSG
       redemption recipient and an RLUSD subscription recipient.
     * The validated ledger: that issuer has OUSG 1,568,403.073631341
       outstanding and its Domain field decodes to ondo.finance, so the
       two-way chain is intact.
   The parenthetical technically scoped to the GOVERNANCE token, but it
   rendered immediately below the page's own statement that Ondo's TOML names
   a canonical OUSG issuer on XRPL, so it read as "Ondo has no XRPL presence".

2. "Ethereum-only" is unverifiable from Ondo's own documentation. There is no
   ONDO governance-token section anywhere in their contract-address docs
   (OUSG, USDY, Ondo Stocks, Intelligent Portfolios, Private Markets, Bridge,
   Legacy); llms.txt (140 lines) has no ondo-token/governance/tokenomics page;
   their documented search API returns nothing for it; and
   /general-access-products/ondo-token/contract-addresses 404s. Same dead end
   as "BUIDL is Ethereum-only via Securitize", removed from /rwa in #297.

The verified half is kept: no ONDO token exists on XRPL -- the canonical Ondo
issuer's only obligation is OUSG -- which is STRONGER evidence that the vanity
wallet's ONDO is fabricated, which is the point the paragraph is making.

THE CATALOG INVARIANT THIS FILE EXISTS FOR. The sentence lives inside a
{% trans %} block, so it is a gettext msgid carried by all nine catalogs.
Per #291: if the template changes and the catalogs do not, the next
`pybabel update` marks the old entry obsolete and adds the new string as a
separate untranslated one. So the test asserts the template body and every
catalog msgid are the SAME string, not merely that each looks right alone.

Each msgstr is left exactly as found -- empty in all nine, because this
paragraph sits in the untranslated remainder of every catalog.

Hermetic: reads the template and the .po files off disk. No DB, no network.
"""
from __future__ import annotations

import glob
import io
import os

import pytest
from babel.messages.pofile import read_po

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(REPO, "templates", "methodology.html")
CATALOGS = sorted(glob.glob(os.path.join(REPO, "translations", "*", "LC_MESSAGES", "messages.po")))

ANCHOR = "This same wallet also issues a fabricated ONDO token"

# The exact served paragraph after 2026-12-14, including the two-space
# continuation indent the Jinja {% trans %} block carries into the msgid.
EXPECTED = (
    "This same wallet also issues a fabricated ONDO token (no ONDO token exists on\n"
    "  XRPL; Ondo's own XRPL token is OUSG) and pairs with the BlackRock and Franklin\n"
    "  Templeton vanity wallets in self-referential spoof pools. After adding OUSG\n"
    "  and ONDO to the curated brand-protection list, all 12 spoof pool sides auto-flag\n"
    '  with \u26a0 on <a href="/pools">/pools</a>.'
)

# Claims the primary sources refute or cannot support.
RETIRED = (
    "is Ethereum-only \u2014 no XRPL presence",
    "Ondo's governance token",
    "no XRPL presence",
)


def _template_body() -> str:
    src = io.open(TEMPLATE, encoding="utf-8").read()
    i = src.find(ANCHOR)
    assert i >= 0, f"{ANCHOR!r} is gone from methodology.html; re-point this test"
    j = src.find("{%- endtrans %}", i)
    assert j > i, "the {% trans %} block around this paragraph lost its endtrans"
    return src[i:j].rstrip()


def test_there_are_nine_catalogs():
    """Guard the guard: a glob that matched nothing would pass every loop."""
    assert len(CATALOGS) == 9, [os.path.relpath(p, REPO) for p in CATALOGS]


def test_template_paragraph_is_the_exact_served_copy():
    assert _template_body() == EXPECTED


@pytest.mark.parametrize("phrase", RETIRED)
def test_retired_claims_are_gone_from_the_template(phrase):
    src = io.open(TEMPLATE, encoding="utf-8").read()
    assert phrase not in src, (
        f"{phrase!r} is back on /methodology. Ondo's own TOML, their own docs "
        "and the validated ledger all show a live OUSG issuer on XRPL "
        "(1,568,403.07 outstanding, Domain=ondo.finance)."
    )


@pytest.mark.parametrize("po", CATALOGS, ids=lambda p: p.split(os.sep)[-3])
def test_each_catalog_carries_the_new_msgid_with_its_msgstr_untouched(po):
    cat = read_po(io.open(po, encoding="utf-8"))
    msg = cat.get(EXPECTED)
    assert msg is not None, (
        f"{os.path.relpath(po, REPO)} has no msgid matching the template. "
        "Without the sync, the next `pybabel update` orphans the old entry "
        "and adds this as a separate untranslated string (see #291)."
    )
    assert msg.string == "", (
        "this paragraph is untranslated in every catalog; a msgstr appearing "
        "here means a translation was invented rather than carried over"
    )


@pytest.mark.parametrize("po", CATALOGS, ids=lambda p: p.split(os.sep)[-3])
def test_no_catalog_still_carries_the_retired_claim(po):
    cat = read_po(io.open(po, encoding="utf-8"))
    stale = [
        m.id for m in cat
        if isinstance(m.id, str) and "is Ethereum-only \u2014 no XRPL presence" in m.id
    ]
    assert not stale, f"{os.path.relpath(po, REPO)} still carries the old msgid"


def test_template_and_every_catalog_agree_character_for_character():
    """THE invariant: one string, nine catalogs, zero drift.

    Asserted across template and catalogs together rather than against the
    EXPECTED constant alone, so that editing the copy without re-syncing the
    catalogs fails here even if someone also updates EXPECTED.
    """
    body = _template_body()
    mismatched = []
    for po in CATALOGS:
        cat = read_po(io.open(po, encoding="utf-8"))
        if cat.get(body) is None:
            mismatched.append(os.path.relpath(po, REPO))
    assert not mismatched, (
        "template body does not appear as a msgid in: "
        f"{mismatched}. Template and catalogs have drifted apart."
    )


def test_the_verified_half_is_still_stated():
    """Keep the claim that is actually sourced.

    The canonical Ondo issuer's only on-ledger obligation is OUSG, so no ONDO
    exists on XRPL. That is the sentence's real evidence that the vanity
    wallet's ONDO is fabricated, and it must survive future rewording.
    """
    body = _template_body()
    assert "no ONDO token exists on" in body
    assert "OUSG" in body
    assert "Ethereum-only" not in body
