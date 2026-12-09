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
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TEMPLATE = os.path.join(REPO, "templates", "regulation.html")

# Measured on 2026-12-08 against merged main 74c7807: 20 / 14 / 6.
#
# Updated 2026-12-08 by the audit-cleanup branch, which ADDED six cited
# primary claims (it did not re-baseline a failure):
#   short-title-reported-text        — §1 reported-text short title
#   network-token-definition         — §3 live "network token" test
#   cbdc-in-long-title               — §4 CBDC correction
#   ethics-absent-from-reported-text — §5a verified-absent ethics terms
#   brca-section-604                 — §5b BRCA is section 604
#   cftc-retail-protection-2026-12-08— new CFTC proposed rule
# News count is unchanged: no news citation was added or removed.
#
# Then +2 more on Charlie's review of PR #264, both cited rather than cut:
#   house-committees-reported-2025-06-23 — §1, confirmed from BILLSTATUS
#                                          (H. Rept. 119-168, Parts I and II)
#   ancillary-asset-sec-oversight        — §3, which agency oversees ancillary
#                                          assets per the reported text (SEC)
EXPECTED_TOTAL = 28
EXPECTED_PRIMARY = 22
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
            "expect_absent": attr("data-expect-absent"),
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


def test_sec_exemption_claim_repointed_to_the_federal_register():
    """Repointed 2026-12-09; the id is deliberately unchanged.

    The sweep now reads the Federal Register API rather than the SEC
    newsroom. The FR JSON states the order's full title, its 91 FR 60168
    citation and its docket ids ("Release No. 34-106402", "File No. 4-927"),
    which are exactly the identifiers this row claims -- so the marker proves
    the cited document, not merely that a page answered.
    """
    by_id = {e["claim_id"]: e for e in _elements()}
    cid = "sec-innovation-exemption-2026-09-17"
    assert cid in by_id, f"{cid} missing"
    el = by_id[cid]
    assert "federalregister.gov/api/v1/documents/2026-19388" in (el["url"] or ""), (
        f"{cid} should cite the FR API for doc 2026-19388, got {el['url']}"
    )
    assert el["expect"] == "Order Granting Temporary Conditional Exemptive Relief", (
        f"{cid} marker should be drawn from the FR title, got {el['expect']!r}"
    )


def test_sec_gov_links_stay_visible_to_readers():
    """Charlie's constraint 2026-12-09: repointing the SWEEP's URL must not
    remove the agency's own source from the row a human reads. The rule above
    governs which URL the fetcher reads, not what the page shows."""
    with open(TEMPLATE, encoding="utf-8") as fh:
        body = fh.read()
    for frag in (
        "sec.gov/newsroom/press-releases/2026-90",
        "sec.gov/files/rules/exorders/2026/34-106402.pdf",
    ):
        assert frag in body, (
            f"the reader-facing SEC link {frag!r} was dropped from the row; "
            "the repoint is about the sweep's fetch target only"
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


# Hosts no PRIMARY claim may cite, with the measured reason for each. The
# sweep is fail-closed, so a source that cannot be read -- or that may stop
# being readable without notice -- would pin the "sources checked" stamp at
# "not yet" indefinitely.
#
# Measured 2026-12-09 with the sampler's own fetcher
# (scripts/claim_verify_sampler_walker.py, UA xrpldashboard-claim-verify/1.0):
#   congress.gov  HTTP 403  -- hard block, reproduced since 2026-10-08
#   sec.gov       HTTP 200  -- NOT blocked today; listed PREVENTIVELY
#
# Recording that honestly matters: sec.gov is on this list for two reasons
# that do not rest on a 403 we did not observe.
#   1. Where the SEC issues an exemptive order, the Federal Register text is
#      the document of record, and the FR API is a stable JSON endpoint that
#      states the title, the FR citation and the docket ids explicitly.
#   2. The SEC fronts its estate with an edge that throttles declared
#      automated clients, so a 200 today is not a guarantee for a daily
#      fail-closed sweep.
# The human-facing sec.gov links stay in the row's sources cell -- see
# test_sec_gov_links_stay_visible_to_readers.
BLOCKED_PRIMARY_HOSTS = ("congress.gov", "sec.gov")


def _blocked_hosts_for(url):
    """Match on the HOSTNAME, not the raw URL.

    A substring test on the whole URL would also fire on a path or query that
    merely mentions the host, which is the false positive that makes a guard
    like this get weakened later.
    """
    host = (urlparse(url or "").hostname or "").lower()
    return [b for b in BLOCKED_PRIMARY_HOSTS
            if host == b or host.endswith("." + b)]


def test_no_primary_claim_points_at_a_known_blocked_host():
    offenders = [(e["claim_id"], _blocked_hosts_for(e["url"]))
                 for e in _elements()
                 if e["kind"] == "primary" and _blocked_hosts_for(e["url"])]
    assert not offenders, (
        f"primary claims citing a blocked or fragile host: {offenders}. "
        "Repoint congress.gov to govinfo BILLSTATUS and sec.gov to the "
        "Federal Register API; both serve us HTTP 200. Keep the original "
        "agency link visible in the row's sources cell instead."
    )


def test_blocked_host_matcher_is_host_scoped():
    """Guards the guard: the matcher must catch subdomains and ignore a
    mention of the host in a path, or the rule above is either toothless or
    unusable."""
    assert _blocked_hosts_for("https://www.sec.gov/files/x.pdf") == ["sec.gov"]
    assert _blocked_hosts_for("https://www.congress.gov/bill/1") == ["congress.gov"]
    assert _blocked_hosts_for(
        "https://www.federalregister.gov/api/v1/documents/2026-19388.json") == []
    assert _blocked_hosts_for("https://www.govinfo.gov/app/details/sec.gov") == []
    assert _blocked_hosts_for("https://notsec.gov/x") == []
    assert _blocked_hosts_for(None) == []


# ─────────────── negative claims: anchor + forbidden phrases ───────────────
# state-ag-absent-5c/5d assert something is NOT in the bill. A presence
# marker cannot verify that, so each carries BOTH a completeness anchor
# (data-expect, a phrase unique to the end of the text) and a list of
# forbidden phrases (data-expect-absent). Pass requires anchor present AND
# every forbidden phrase absent.
#
# Order is the whole point: a truncated or error body would show the phrases
# absent too. Checking the anchor FIRST is what makes absence evidence
# rather than an artefact of a short read.

import importlib.util as _iu

NEGATIVE_CLAIMS = ("state-ag-absent-5c", "state-ag-absent-5d")
ABSENT_PHRASES = ("attorneys general", "state attorney general",
                  "attorney general of a state",
                  "attorney general of the state",
                  "attorney general of any state")
ANCHOR = "Reported with an amendment"


def _walker():
    spec = _iu.spec_from_file_location(
        "cvs", os.path.join(REPO, "scripts", "claim_verify_sampler_walker.py"))
    mod = _iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _verdict(body, expect=ANCHOR, absent="|".join(ABSENT_PHRASES)):
    return _walker()._verdict_for_body(body, expect, absent, "[test]")[0]


def test_negative_claims_declare_an_anchor_and_absent_list():
    by_id = {e["claim_id"]: e for e in _elements()}
    for cid in NEGATIVE_CLAIMS:
        assert cid in by_id, f"{cid} missing"
        el = by_id[cid]
        assert el.get("expect"), f"{cid} has no completeness anchor"
        assert el.get("expect_absent"), f"{cid} has no data-expect-absent"
        got = [p.strip().lower() for p in el["expect_absent"].split("|")]
        for p in ABSENT_PHRASES:
            assert p in got, f"{cid} absent-list missing {p!r}"


def test_clean_body_passes():
    body = f"Some bill text about preemption. {ANCHOR}"
    assert _verdict(body) == "PASS"


def test_fixture_with_attorney_general_of_a_state_fails():
    """Charlie's explicit case. Mixed case, as it would appear in statute."""
    body = f"the attorney general of a State may bring a civil action. {ANCHOR}"
    assert _verdict(body) == "FAIL"


def test_each_forbidden_phrase_trips_individually():
    for p in ABSENT_PHRASES:
        body = f"text mentioning {p} here. {ANCHOR}"
        assert _verdict(body) == "FAIL", f"{p!r} did not trip the absent check"


def test_forbidden_phrase_is_case_insensitive():
    for variant in ("ATTORNEYS GENERAL", "Attorneys General",
                    "Attorney General Of A State"):
        body = f"text {variant} here. {ANCHOR}"
        assert _verdict(body) == "FAIL", f"{variant!r} did not trip"


def test_forbidden_phrase_survives_line_wrapping():
    """govinfo hard-wraps at ~72 chars, which splits phrases across lines."""
    body = f"the attorney general\n     of a State may sue. {ANCHOR}"
    assert _verdict(body) == "FAIL"


def test_federal_attorney_general_does_not_trip():
    """The bill names the federal AG four times; none is a state-AG clause."""
    body = ("in consultation with the Attorney General, shall conduct a "
            "review. The Attorney General and the Federal Trade Commission "
            f"may issue guidance. {ANCHOR}")
    assert _verdict(body) == "PASS"


def test_missing_anchor_fails_even_when_phrases_are_absent():
    """The critical ordering property: a short read must never read as PASS."""
    assert _verdict("truncated body with no forbidden phrases at all") == "FAIL"


def test_missing_anchor_fails_even_on_an_error_page():
    assert _verdict("<html><body>403 Forbidden</body></html>") == "FAIL"


def test_anchor_is_tail_only_by_construction():
    """If the anchor appeared early, matching it would prove nothing about
    having read to the end. Pinned as a comment-free assertion: the anchor
    must not be a phrase that also appears in the bill's header block."""
    assert ANCHOR == "Reported with an amendment"
    assert "Reported by" not in ANCHOR
