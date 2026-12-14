"""Reader-facing copy calls the brand list "curated", not "verified".

WHY. /methodology and /rwa both described the brand-spoof gate as the
"verified-brand allowlist". Read-only verification on 2026-12-14 found that
"verified" named nothing that is verified:

  * The gate in rank_amms.load_verified_brands() is `brand_protected: true`
    in token_names.json plus an explicit `brand_allowlist` -- a curator
    DECLARATION. Nothing is checked at membership time.
  * It does NOT gate on `verified_via`. That was the pre-2026-11-22
    behaviour, removed because writing a citation onto an entry silently
    enrolled its currency_hex as a protected brand (70 of 73 families were
    enrolled as a side effect of describing provenance). The EXPLICIT
    ENROLMENT comment in that function records it.
  * `verified_via` is in any case a one-way citation URL, and across
    token_names.json it also carries values that are not attestations at all
    (`lp_derived`, `TODO_curation_pass`, `curator_inferred_from_activity`).
  * The real two-way proof -- on-ledger Domain -> TOML at that domain -> the
    same address back in [[ISSUERS]] -- lives in the issuer-facts layer as
    `domain_two_way_proof` ('pass' | 'fail' | 'unchecked'), maintained by
    two_way_toml_verifier_walker. load_verified_brands() never reads it.

So the word implied a cryptographic check that does not happen on this path.
Charlie approved "curated brand-protection list": accurate about who decides,
and "brand-protection" matches the `brand_protected` field a reader finds in
the code.

SCOPE. Copy only, plus the function's own stale docstring. The gate's
behaviour is unchanged -- the docstring edit was asserted to leave the
executable body byte-identical.

KNOWN, DELIBERATELY NOT CHANGED: app.py's `rwa()` route docstring also says
"verified-brand allowlist" (app.py:6125). It is a Python docstring, not served
copy, and was outside the approved scope. It is NOT pinned as present here --
pinning a deferred item as "still present" is what made #297's guard red
#298's chain -- so fixing it later needs no coordination with this file.

CATALOG INVARIANT. Both sentences sit inside {% trans %} blocks, so each is a
gettext msgid carried by all nine catalogs. Per #291, if the template changes
and the catalogs do not, the next `pybabel update` marks the old entry
obsolete and adds the new string as a separate untranslated one. Both msgids
are asserted to equal their template body character for character.

Hermetic: reads templates, catalogs and rank_amms.py off disk. No DB, no
network.
"""
from __future__ import annotations

import glob
import io
import os

import pytest
from babel.messages.pofile import read_po

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOGS = sorted(glob.glob(os.path.join(REPO, "translations", "*", "LC_MESSAGES", "messages.po")))

NEW_PHRASE = "curated brand-protection list"
OLD_PHRASE = "verified-brand allowlist"

# (template, anchor that opens the {% trans %} body)
BLOCKS = {
    "methodology": (
        os.path.join(REPO, "templates", "methodology.html"),
        "This same wallet also issues a fabricated ONDO token",
    ),
    "rwa": (
        os.path.join(REPO, "templates", "rwa.html"),
        "Institutional families curated from on-chain issuer attribution",
    ),
}


def _trans_body(path: str, anchor: str) -> str:
    src = io.open(path, encoding="utf-8").read()
    i = src.find(anchor)
    assert i >= 0, f"{anchor!r} is gone from {os.path.basename(path)}; re-point this test"
    j = src.find("{%- endtrans %}", i)
    assert j > i, f"the trans block in {os.path.basename(path)} lost its endtrans"
    return src[i:j].rstrip()


def test_there_are_nine_catalogs():
    """Guard the guard: a glob matching nothing would pass every loop."""
    assert len(CATALOGS) == 9, [os.path.relpath(p, REPO) for p in CATALOGS]


@pytest.mark.parametrize("name", sorted(BLOCKS))
def test_template_uses_the_curated_wording(name):
    body = _trans_body(*BLOCKS[name])
    assert NEW_PHRASE in body, body


@pytest.mark.parametrize("name", sorted(BLOCKS))
def test_template_no_longer_calls_it_verified(name):
    """The word implied a check that does not happen on this path."""
    path, _ = BLOCKS[name]
    src = io.open(path, encoding="utf-8").read()
    assert OLD_PHRASE not in src, (
        f"{os.path.basename(path)} calls it {OLD_PHRASE!r} again. Membership is "
        "`brand_protected: true` + `brand_allowlist`, a curator declaration; "
        "the two-way proof is a separate mechanism this code never reads."
    )


@pytest.mark.parametrize("po", CATALOGS, ids=lambda p: p.split(os.sep)[-3])
def test_both_msgids_are_synced_with_msgstrs_untouched(po):
    cat = read_po(io.open(po, encoding="utf-8"))
    rel = os.path.relpath(po, REPO)
    for name in sorted(BLOCKS):
        body = _trans_body(*BLOCKS[name])
        msg = cat.get(body)
        assert msg is not None, (
            f"{rel} has no msgid matching the {name} template body. Without the "
            "sync, the next `pybabel update` orphans the old entry and adds "
            "this as a separate untranslated string (see #291)."
        )
        assert msg.string == "", (
            f"{rel} {name}: these paragraphs are untranslated in every catalog; "
            "a msgstr here means a translation was invented"
        )


@pytest.mark.parametrize("po", CATALOGS, ids=lambda p: p.split(os.sep)[-3])
def test_no_catalog_still_carries_the_old_phrase(po):
    cat = read_po(io.open(po, encoding="utf-8"))
    stale = [m.id for m in cat if isinstance(m.id, str) and OLD_PHRASE in m.id]
    assert not stale, f"{os.path.relpath(po, REPO)} still carries {len(stale)} stale msgid(s)"


def test_docstring_no_longer_claims_the_gate_is_toml_attestation():
    """The stale docstring was the thing most likely to mislead a maintainer.

    It described the pre-2026-11-22 `verified_via` substring test, directly
    above the comment explaining that test was removed.
    """
    src = io.open(os.path.join(REPO, "rank_amms.py"), encoding="utf-8").read()
    i = src.find("def load_verified_brands():")
    assert i >= 0, "load_verified_brands() is gone; re-point this test"
    doc = src[i:src.find('"""', src.find('"""', i) + 3) + 3]
    assert "TOML-attested issuers" not in doc, (
        "the docstring again claims the function returns TOML-attested "
        "issuers; membership is a curator declaration"
    )
    assert "curator-declared" in doc or "DECLARATION" in doc
    assert "brand_protected" in doc, "the docstring must name the real gate"
    assert "domain_two_way_proof" in doc, (
        "the docstring must say the two-way proof is a separate mechanism "
        "this function does not read"
    )


def test_docstring_change_did_not_touch_the_gate():
    """Copy/docs PR: the enrolment rule itself must be untouched."""
    src = io.open(os.path.join(REPO, "rank_amms.py"), encoding="utf-8").read()
    assert 'if not entry.get("brand_protected"):' in src
    assert 'allow = entry.get("brand_allowlist")' in src
