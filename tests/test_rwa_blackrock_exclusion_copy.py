"""The /rwa BlackRock exclusion reason states what the ledger actually shows.

WHY. The 2026-12-14 06:05 ET triage checked the excluded wallet against the
validated ledger instead of only reading the prose. `gateway_balances` for
rBLACKCFCKDHE6ZKTiSpMrx3VYhzzHvuxG returns obligations -- tokens it has ISSUED
and others hold:

    BUIDL        998,999,979,000.03
    BlackRock  5,999,999,018,597.41
    Wormhole     1,300,000,000.00

and `account_lines` returns 200 rows (limit hit) carrying negative balances on
the `BlackRock` currency, which is the issuer side of a trust line.

The served copy said "BlackRock issues no trust-line tokens on XRPL". That is
contradicted by the very wallet the sentence names. The exclusion DECISION was
always right -- BlackRock the asset manager has no first-party issuance here --
but the stated reason was factually wrong on a page whose entire job is
explaining exclusions, and the honest version ("those tokens exist and are not
BlackRock's") is the stronger argument for excluding the row, not a weaker one.

A second clause, "BUIDL is Ethereum-only via Securitize", was REMOVED rather
than rewritten because it could not be verified: Securitize's pages are
JS-rendered and returned 10 bytes of raw HTML on two URLs, so there was no
primary source either way, and BUIDL is believed to have expanded beyond
Ethereum during 2025. Copy we cannot source does not belong in an exclusion
rationale.

SCOPE. Charlie's instruction was to change the one sentence and nothing else.
A near-identical unsourced claim still renders on /methodology
("Ondo's governance token is Ethereum-only -- no XRPL presence ... pairs with
the BlackRock and Franklin Templeton vanity wallets"), inside a {% trans %}
block, so it IS a gettext msgid in all nine catalogs. It is deliberately left
alone here and is pinned below only as a known-present sibling, so that a
future edit to it is a conscious act rather than a surprise.

Hermetic: parses app.py with `ast` and reads the real `exclude_list` literal at
its only call site. No DB, no network, no Flask app import -- the string lives
inside a route function that would otherwise need live fetchers stubbed, and
extracting it into a helper was out of scope for this change.
"""
from __future__ import annotations

import ast
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "app.py")

# The exact served sentence after 2026-12-14. The address and the words
# "Vanity wallet" are preserved verbatim from the pre-change copy.
EXPECTED = (
    "Vanity wallet rBLACK\u2026 exists on-ledger and issues tokens named "
    "BUIDL and BlackRock, but has no first-party relationship with BlackRock."
)

# Phrases the ledger contradicts, or that no primary source supports.
RETIRED = (
    "issues no trust-line tokens",
    "Ethereum-only via Securitize",
    "BUIDL is Ethereum-only",
)


def _exclude_list_entries():
    """Every dict literal in app.py's `exclude_list` assignment."""
    tree = ast.parse(open(APP, encoding="utf-8").read(), filename="app.py")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "exclude_list" not in targets:
            continue
        if not isinstance(node.value, ast.List):
            continue
        out = []
        for elt in node.value.elts:
            if not isinstance(elt, ast.Dict):
                continue
            d = {}
            for k, v in zip(elt.keys, elt.values):
                if isinstance(k, ast.Constant) and isinstance(v, ast.Constant):
                    d[k.value] = v.value
            if d:
                out.append(d)
        if out:
            return out
    raise AssertionError(
        "no `exclude_list = [...]` literal found in app.py -- the route was "
        "restructured; re-point this test at the new call site rather than "
        "deleting it"
    )


def _blackrock():
    entries = _exclude_list_entries()
    for e in entries:
        if e.get("name") == "BlackRock":
            return e
    raise AssertionError(
        f"no BlackRock row in exclude_list; found {[e.get('name') for e in entries]}"
    )


def test_blackrock_reason_is_the_exact_served_sentence():
    """THE assertion: the reason reads exactly as shipped, character for char."""
    assert _blackrock()["reason"] == EXPECTED


def test_blackrock_row_is_still_excluded():
    """The copy changed; the exclusion verdict did not."""
    assert _blackrock()["status"] == "excluded"


@pytest.mark.parametrize("phrase", RETIRED)
def test_retired_phrases_are_gone_from_the_whole_file(phrase):
    """No corner of app.py may reassert a claim the ledger contradicts.

    Scoped to app.py because that is this change's surface. `Ethereum-only`
    appears legitimately elsewhere in the repo about ONDO, which is a
    different token and a different, sourced claim.
    """
    src = open(APP, encoding="utf-8").read()
    assert phrase not in src, (
        f"{phrase!r} is back in app.py. The validated ledger shows the named "
        "wallet issuing BUIDL and BlackRock obligations, so this phrasing is "
        "false, not merely unsourced."
    )


def test_the_address_and_vanity_wallet_wording_were_preserved():
    """Charlie's constraint: keep 'Vanity wallet' and the address as rendered.

    Pinned separately from the full-string check so that a future rewording
    of the clause cannot quietly drop the identifier a reader needs to look
    the wallet up.
    """
    reason = _blackrock()["reason"]
    assert reason.startswith("Vanity wallet rBLACK\u2026 exists on-ledger"), reason
    assert "\u2026" in reason, "the U+2026 ellipsis in rBLACK… was lost"


def test_the_sentence_does_not_claim_an_absence_of_tokens():
    """Guard the specific error class, not just the one retired string.

    The defect was asserting a negative the ledger refutes. Any future edit
    that says the wallet issues nothing should red here even if it words it
    differently.
    """
    reason = _blackrock()["reason"].lower()
    assert "issues tokens named buidl and blackrock" in reason
    for bad in ("issues no ", "no trust-line", "no tokens"):
        assert bad not in reason, (
            f"{bad!r} reads as an absence claim; the wallet demonstrably "
            "issues BUIDL, BlackRock and Wormhole obligations"
        )


def test_no_gettext_sync_was_required_for_this_string():
    """Why this PR touches no catalogs, unlike #291.

    #291 changed copy inside a {% trans %} block in templates/network.html, so
    it had to update the msgid in all nine catalogs. This string is a plain
    Python value in `exclude_list`, rendered by templates/rwa.html as a bare
    `{{ item.reason }}` with no `_()`, so it is not an extractable msgid and
    no catalog carries it. If someone later wraps it for translation, this
    test fails and the catalog sync becomes a conscious step.
    """
    rwa = os.path.join(REPO, "templates", "rwa.html")
    html = open(rwa, encoding="utf-8").read()
    assert "{{ item.reason }}" in html, (
        "templates/rwa.html no longer renders item.reason bare -- if it is now "
        "gettext-wrapped, the nine catalogs need a #291-style msgid sync"
    )
    assert "_(item.reason)" not in html.replace(" ", "")


def test_methodology_sibling_claim_has_now_been_fixed_too():
    """SUPERSEDED EXPECTATION, retired deliberately. See the history.

    As shipped in #297 this test asserted the opposite -- that
    templates/methodology.html STILL carried its own unsourced 'Ethereum-only'
    sentence -- because that PR was scoped to one sentence on /rwa and the
    sibling needed the nine-catalog {% trans %} sync before it could be
    touched. Its docstring said: "if this test fails, someone has already
    changed it and the catalogs must be checked."

    That is exactly what happened. The follow-up PR changed the parenthetical
    to "(no ONDO token exists on XRPL; Ondo's own XRPL token is OUSG)" and
    synced all nine catalogs, so the guard fired on precisely the change it
    was built to catch. The expectation is therefore retired rather than
    deleted: it now pins the POST-fix state, so the unsourced claim cannot
    come back via either page.

    tests/test_methodology_ondo_xrpl_presence.py owns the full pinning of that
    paragraph and of the nine-catalog msgid invariant.
    """
    meth = os.path.join(REPO, "templates", "methodology.html")
    html = open(meth, encoding="utf-8").read()
    assert "is Ethereum-only" not in html, (
        "the unsourced 'Ethereum-only' claim is back on /methodology; Ondo's "
        "own TOML, their own docs and the validated ledger all show a live "
        "OUSG issuer on XRPL"
    )
    # the spoof-pool pairing sentence itself is unchanged by either PR
    assert "BlackRock and Franklin" in html
