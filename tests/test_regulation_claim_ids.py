"""Every `data-primary-source` element on /regulation must carry a unique
`data-claim-id` and an explicit `data-source-kind`.

Why (2026-12-08, Charlie ruling):

* The sampler used to parse `<tr data-primary-source=...>` only, so the 7
  claims living on `<p>` and `<li>` were invisible. A "sources checked" stamp
  built on that would have certified 13 rows while ignoring half the page's
  citations.
* Identity cannot be derived from the URL. Three separate claims cite Senate
  roll call 234 and two cite the same govinfo bill text, so `element+slug(url)`
  collides -- and two of the three roll-call claims share an element type, so
  even `element+slug` would not disambiguate them. Hence an explicit id.
* Scope cannot be guessed from the hostname. `data-source-kind` states it:
  "primary" counts toward the sweep denominator, "news" does not.

The sweep writes its date only when every primary claim was actually read, so
an untagged element is a correctness bug: it would silently leave the
denominator. These tests are the tripwire.

Pure text. No DB, no network.
"""

from __future__ import annotations

import os
import re
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TEMPLATE = os.path.join(REPO, "templates", "regulation.html")

# Measured on 2026-12-08 against merged main 74c7807.
EXPECTED_TOTAL = 20
EXPECTED_PRIMARY = 14
EXPECTED_NEWS = 6
VALID_KINDS = ("primary", "news")

ELEMENT_RE = re.compile(r"<(\w+)\s+([^>]*?data-primary-source=[^>]*?)>", re.DOTALL)


def _elements():
    with open(TEMPLATE, encoding="utf-8") as fh:
        body = fh.read()
    out = []
    for m in ELEMENT_RE.finditer(body):
        blob = m.group(2)
        def attr(name):
            a = re.search(name + r'="([^"]*)"', blob)
            return a.group(1) if a else None
        out.append({
            "element": m.group(1),
            "url": attr("data-primary-source"),
            "claim_id": attr("data-claim-id"),
            "kind": attr("data-source-kind"),
            "expect": attr("data-expect"),
        })
    return out


# ------------------------------------------------- guard the guard

def test_parser_finds_the_expected_population():
    """A rotted regex would make every assertion below vacuous."""
    els = _elements()
    assert len(els) == EXPECTED_TOTAL, (
        f"found {len(els)} data-primary-source elements, expected "
        f"{EXPECTED_TOTAL} -- the template or the regex changed, so these "
        "checks are not trustworthy"
    )


def test_every_element_has_a_source_url():
    for e in _elements():
        assert e["url"], f"{e} has data-primary-source but no value"


# ------------------------------------------------- ids

def test_every_element_has_a_claim_id():
    missing = [e for e in _elements() if not e["claim_id"]]
    assert not missing, (
        "these data-primary-source elements have no data-claim-id, so the "
        f"sweep cannot name them and they would drop out of the denominator: "
        f"{[(e['element'], e['url']) for e in missing]}"
    )


def test_claim_ids_are_unique():
    ids = [e["claim_id"] for e in _elements() if e["claim_id"]]
    dupes = [i for i, n in Counter(ids).items() if n > 1]
    assert not dupes, (
        f"duplicate data-claim-id values: {dupes}. Each claim needs its own "
        "id even when several claims cite the same URL -- three claims cite "
        "Senate roll call 234."
    )


def test_claim_ids_are_readable_slugs():
    """Short, stable, readable -- not a hash and not a URL."""
    for e in _elements():
        cid = e["claim_id"]
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{2,60}", cid), (
            f"claim id {cid!r} is not a short readable slug"
        )
        assert "://" not in cid and "." not in cid, (
            f"claim id {cid!r} looks URL-derived; ids must be stable even if "
            "the source URL is repointed"
        )


def test_repointed_claims_kept_their_ids():
    """The two congress.gov rows were repointed to govinfo BILLSTATUS. Their
    ids must be unchanged, which is the point of not deriving ids from URLs."""
    by_id = {e["claim_id"]: e for e in _elements()}
    for cid in ("received-in-senate-2025-09-18", "calendar-423-2026-06-01"):
        assert cid in by_id, f"{cid} missing"
        assert "govinfo.gov" in by_id[cid]["url"], (
            f"{cid} should now cite govinfo BILLSTATUS, got {by_id[cid]['url']}"
        )


# ------------------------------------------------- kinds

def test_every_element_has_a_valid_kind():
    bad = [e for e in _elements() if e["kind"] not in VALID_KINDS]
    assert not bad, (
        "these elements have no usable data-source-kind, so the sweep would "
        f"have to guess from the hostname: {[(e['claim_id'], e['kind']) for e in bad]}"
    )


def test_kind_counts_match_the_sweep_denominator():
    kinds = Counter(e["kind"] for e in _elements())
    assert kinds["primary"] == EXPECTED_PRIMARY, (
        f"primary count is {kinds['primary']}, expected {EXPECTED_PRIMARY}. "
        "The template wording states this number, so it must not drift "
        "silently."
    )
    assert kinds["news"] == EXPECTED_NEWS, (
        f"news count is {kinds['news']}, expected {EXPECTED_NEWS}"
    )


def test_news_elements_are_excluded_deliberately():
    """News sources are paywalled or JS-only and would fail a fail-closed
    sweep forever. They stay tagged so the exclusion is explicit."""
    news = [e for e in _elements() if e["kind"] == "news"]
    assert len(news) == EXPECTED_NEWS
    for e in news:
        assert e["claim_id"], "news elements still need ids, for auditability"


def test_every_primary_claim_has_an_expect_marker():
    """The sweep passes only when the source still CONTAINS the fact, so a
    primary claim without data-expect cannot be verified at all."""
    missing = [e["claim_id"] for e in _elements()
               if e["kind"] == "primary" and not e.get("expect")]
    assert not missing, (
        f"primary claims with no data-expect marker: {missing}. Without one "
        "the sweep could only prove the URL resolves, which is reachability, "
        "not accuracy."
    )


def test_expect_markers_are_not_trivially_short():
    for e in _elements():
        mk = e.get("expect")
        if e["kind"] == "primary" and mk:
            assert len(mk) >= 6, (
                f"{e['claim_id']} marker {mk!r} is too short to be evidence"
            )


def test_no_primary_claim_points_at_a_known_blocked_host():
    """congress.gov serves this project 403. Under fail-closed that would
    pin the stamp at 'not yet' forever, so no primary claim may cite it."""
    offenders = [e["claim_id"] for e in _elements()
                 if e["kind"] == "primary" and "congress.gov" in (e["url"] or "")]
    assert not offenders, (
        f"primary claims citing congress.gov (403 to us): {offenders}. "
        "Repoint to govinfo BILLSTATUS, which serves us HTTP 200."
    )
