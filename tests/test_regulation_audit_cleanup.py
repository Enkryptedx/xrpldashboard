"""Locks the /regulation audit cleanup (Charlie approved 2026-12-08).

Three groups of invariants, all of which shipped as defects on the live page
and would be restored by habit without a tripwire:

1. **Surfaces removed.** The green "Human-reviewed / Sources auto-checked"
   pill and the "This page will update when the Senate schedules..." promise.
   The pill is gone because a machine-checked date beside a human date reads
   as review when only URLs were fetched; the daily sweep keeps running and
   now reports a walker_health finding instead (group 3).

2. **Audit fixes.** Statements the 2026-12-08 audit found unsupported against
   the Senate-reported bill text (BILLS-119hr3633rs). The decisive fact is
   that the reported text contains BOTH the struck House text (literal
   `<DELETED>` markers) and the live Senate substitute, so a phrase present
   in the file can still be absent from the operative bill. Each assertion
   below names which side it belongs to.

3. **Operator finding.** `regulation_sweep_finding` must name the unmatched
   claim ids, because "3 sources failed" is not actionable.

Pure text plus AST extraction. No DB, no network, no `import app` (which
makes live RPC calls at import time).
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib.util as iu
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TEMPLATE = os.path.join(REPO, "templates", "regulation.html")
FRESHNESS = os.path.join(REPO, "templates", "_regulation_freshness.html")
APP = os.path.join(REPO, "app.py")
WALKER = os.path.join(REPO, "scripts", "claim_verify_sampler_walker.py")


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# Jinja comments and HTML comments document WHY a phrase was removed, so they
# necessarily quote the removed phrase. Scanning raw source therefore fails on
# correct templates -- the first run of this file went red on exactly that,
# matching "Human-reviewed" inside the comment in _regulation_freshness.html
# that explains its removal. Strip commentary and scan only what renders.
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _rendered_text(*paths):
    """Template source minus comments: what a reader can actually see."""
    out = []
    for p in paths:
        body = _JINJA_COMMENT.sub(" ", _read(p))
        out.append(_HTML_COMMENT.sub(" ", body))
    return "\n".join(out)


# ───────────────────────────── guard the guard ─────────────────────────────

def test_fixtures_are_non_empty():
    """An empty read would make every absence assertion below vacuous."""
    for p in (TEMPLATE, FRESHNESS, APP, WALKER):
        assert len(_read(p)) > 500, f"{p} is suspiciously small"
    assert "CLARITY" in _read(TEMPLATE)


def test_comment_stripper_keeps_the_markup_it_is_meant_to_scan():
    """Guard the guard: an over-greedy stripper would delete the page and
    make every absence assertion below pass on nothing."""
    text = _rendered_text(TEMPLATE, FRESHNESS)
    assert len(text) > 20000, (
        f"stripped body is only {len(text)} chars -- the comment regex ate "
        "the markup, so the absence checks would be vacuous"
    )
    # Real rendered anchors must survive stripping.
    for anchor in ("reg-status", "rejected 49", "reg-stale",
                   "What has NOT happened"):
        assert anchor in text, f"{anchor!r} lost to comment stripping"
    # And the stripper must actually remove commentary.
    assert "Charlie ruling 2026-12-08" in _read(FRESHNESS)
    assert "Charlie ruling 2026-12-08" not in _rendered_text(FRESHNESS), (
        "the Jinja comment survived stripping, so documentation prose is "
        "still being scanned as if it were page copy"
    )


# ─────────────────────── 1. removed public surfaces ────────────────────────

def test_green_human_reviewed_block_is_gone():
    body = _rendered_text(TEMPLATE, FRESHNESS)
    for phrase in ("Human-reviewed", "Sources auto-checked",
                   "sources auto-checked", "Last reviewed:"):
        assert phrase not in body, (
            f"{phrase!r} is back on /regulation. The green two-date pill was "
            "removed 2026-12-08: a machine-checked date next to a human date "
            "reads as review when only URLs were fetched. Sweep failures now "
            "go to walker_health, not to the reader."
        )


def test_freshness_partial_keeps_only_the_amber_staleness_alarm():
    """Removing the pill must not remove the staleness warning with it."""
    fresh = _rendered_text(FRESHNESS)
    assert "reg-stale" in fresh, "the amber staleness banner was removed too"
    assert "hasn't been re-verified in" in fresh
    assert "reg-fresh" not in fresh, "the green pill CSS/markup is still here"


def test_the_senate_scheduling_promise_is_gone():
    assert ("This page will update when the Senate schedules"
            not in _rendered_text(TEMPLATE))


def test_no_uncited_quotes_remain():
    """Charlie 2026-12-08: cut every claim carrying no citation."""
    body = _rendered_text(TEMPLATE)
    for fragment in (
        "Alsobrooks",                       # quote had no source link
        "unserious offer",
        "Gillibrand",                       # sentence had no source link
        "Chuck Bell",                       # Consumer Reports quote, uncited
        "prioritizes regulatory certainty",
        "Position for:",                    # unattributed position pairs
        "Position against:",
        "Position for the bill:",
    ):
        assert fragment not in body, (
            f"{fragment!r} is back; it carried no citation and was cut"
        )


def test_cftc_docket_number_is_gone():
    """The FR API returns docket_ids: [] for 2026-20888, so the page must
    not assert a docket number the cited source does not support."""
    assert "CFTC-2026-2179-0001" not in _rendered_text(TEMPLATE)


# ───────────────────────────── 2. audit fixes ──────────────────────────────

def test_cbdc_bullet_states_the_bill_restricts_rather_than_ignores():
    """LIVE text. The reported bill's own long title carries the CBDC
    prohibitions, so the old 'those are separate bills' was wrong."""
    body = _rendered_text(TEMPLATE)
    assert "prohibit the use of central bank digital currency for monetary policy" in body
    assert "Anti-CBDC Surveillance State Act" in body
    assert "and it does not ban one.</strong> Those are separate bills." not in body, (
        "the superseded CBDC bullet is back"
    )
    # Charlie's review of PR #264: the bullet ends at the plain statement; the
    # self-referential tail about what the page used to say was cut.
    assert "restricts a CBDC rather than creating one." in body
    assert "it is not a separate bill, as this page previously said" not in body, (
        "the self-referential CBDC tail is back"
    )


def test_house_only_section3_items_are_not_presented_as_current():
    """STRUCK text only: 'mature blockchain' (0 live / 49 struck),
    'provisional registration' (0 live / 11 struck), 'mixed digital asset
    transaction' (0 live / 10 struck), 'conflicts of interest' (0 live /
    15 struck). None may be stated as a current requirement."""
    body = _rendered_text(TEMPLATE)
    assert "270 days</strong> after enactment to write rules for blockchains that fail to mature" not in body
    assert "Provisional registration lets platforms operate" not in body
    assert "Joint SEC-CFTC rules on mixed transactions, portfolio margining, and conflicts of interest are separately required" not in body
    # The surviving 270-day claim must be the LIVE insolvency-disclosure one.
    assert "customer assets are treated in an insolvency" in body
    # portfolio margining is live (8 occurrences) and stays.
    assert "portfolio margining" in body
    # Charlie's review of PR #264: the explanatory "Two items this page
    # previously listed here..." paragraph was cut. The page states what the
    # bill says; it does not narrate its own edit history.
    assert "Two items this page previously listed here" not in body


def test_section3_promotes_ancillary_assets_and_cites_network_token():
    body = _rendered_text(TEMPLATE)
    assert "ancillary asset" in body
    assert "intrinsically linked to a distributed ledger system" in body
    assert 'data-claim-id="network-token-definition"' in body


def test_short_title_distinguishes_house_and_reported_text():
    body = _rendered_text(TEMPLATE)
    assert "The Senate-reported text short-titles it simply the" in body
    assert 'data-claim-id="short-title-reported-text"' in body


def test_house_committee_reporting_is_cited_to_billstatus():
    """Charlie's review of PR #264 item 3: confirm from BILLSTATUS or cut.

    Confirmed -- BILLSTATUS carries two 2025-06-23 actions, 'Reported
    (Amended) by the Committee on Financial Services. H. Rept. 119-168,
    Part II.' and the same for the Committee on Agriculture, Part I. So the
    sentence stays WITH a citation rather than being softened away.
    """
    body = _rendered_text(TEMPLATE)
    assert "H. Rept. 119-168" in body
    assert 'data-claim-id="house-committees-reported-2025-06-23"' in body
    m = re.search(
        r'data-claim-id="house-committees-reported-2025-06-23"[^>]*?'
        r'data-primary-source="([^"]*)"', body, re.DOTALL) or re.search(
        r'data-primary-source="([^"]*)"[^>]*?'
        r'data-claim-id="house-committees-reported-2025-06-23"', body, re.DOTALL)
    assert m and "BILLSTATUS" in m.group(1), (
        "the committee-reporting claim must cite BILLSTATUS, which is what "
        "was actually checked"
    )
    # The old uncited phrasing must not survive.
    assert "It was reported out of the House by the Financial Services" not in body


def test_ancillary_assets_name_their_overseeing_agency():
    """Charlie's review of PR #264 item 4.

    LIVE text: section 102 inserts a new section 4B into the Securities Act
    of 1933, inside a title called 'Responsible Securities Innovation', and
    the bill provides that except where expressly provided otherwise "the
    term `Commission' means the Securities and Exchange Commission". So
    ancillary assets are SEC-side, and the page must say so.
    """
    body = _rendered_text(TEMPLATE)
    assert 'data-claim-id="ancillary-asset-sec-oversight"' in body
    assert "Ancillary assets sit on the SEC side" in body
    assert "Securities Act of 1933" in body
    assert "means the Securities and Exchange Commission" in body


def test_senate_amendment_submitted_action_is_listed():
    """BILLSTATUS records THREE actions on 2026-09-15; the page listed two."""
    assert "Senate amendment was submitted" in _rendered_text(TEMPLATE)


def test_ethics_terms_are_declared_absent_with_a_guard():
    """The $250k/day, blind-trust and divestment terms appear nowhere in the
    reported text (live OR struck). The claim needs a completeness anchor
    plus a forbidden-phrase list, same shape as the state-AG negatives."""
    body = _rendered_text(TEMPLATE)
    assert 'data-claim-id="ethics-absent-from-reported-text"' in body
    m = re.search(
        r'data-claim-id="ethics-absent-from-reported-text"[^>]*?'
        r'data-expect="([^"]*)"[^>]*?data-expect-absent="([^"]*)"',
        body, re.DOTALL)
    assert m, "the ethics-absent claim lost its anchor or absent list"
    anchor, absent = m.group(1), [p.strip().lower() for p in m.group(2).split("|")]
    assert anchor == "Reported with an amendment", (
        "anchor must be the tail-only completeness marker, so a truncated "
        "read cannot pass as absence"
    )
    for phrase in ("250,000", "blind trust", "divest"):
        assert phrase in absent, f"absent-list missing {phrase!r}"


def test_the_2029_ethics_sunset_claim_is_gone():
    """Unsupported: the only live sunset clauses are a 5-year illicit-finance
    pilot and a 4-year Working Group. 2029-01-20 appears nowhere."""
    body = _rendered_text(TEMPLATE)
    assert "2029-01-20" not in body
    assert "reported to sunset on" not in body


def test_section5b_uses_the_bills_own_control_term_and_the_aml_carveout():
    """'non-custodial' and 'node operator' are 0 live. The operative term is
    'non-controlling developer or provider', keyed to control."""
    body = _rendered_text(TEMPLATE)
    assert "non-controlling developer or provider" in body
    assert 'data-claim-id="brca-section-604"' in body
    assert "section 604" in body
    # The rules of construction preserve AML/CFT classification.
    assert "anti-money-laundering" in body
    assert "non-custodial developers, node operators, and validators" not in body, (
        "the three absent terms are back in 5b"
    )


# ──────────────────────── single date + corrections ────────────────────────

def test_last_verified_regulation_is_the_audit_date():
    m = re.search(r'LAST_VERIFIED_REGULATION\s*=\s*"(\d{4}-\d\d-\d\d)"', _read(APP))
    assert m, "LAST_VERIFIED_REGULATION not found"
    assert m.group(1) == "2026-12-08", (
        f"expected the audit date, got {m.group(1)}"
    )


def test_page_renders_one_date_not_three():
    """The status header previously hard-coded its own literal date while the
    banner and footer rendered the constant, so the page showed three."""
    body = _rendered_text(TEMPLATE)
    assert "Status &mdash; last verified {{ last_verified_iso }}" in body
    assert "as of 2026-12-07" not in body, "a hard-coded status date is back"
    # Footer points at the status date rather than naming a second one.
    assert "since the status date at the top" in body
    assert "Last verified <strong>{{ last_verified_iso }}</strong>" in body


def test_corrections_heading_is_inside_the_emptiness_guard():
    """An empty list must render nothing, not a bare 'Corrections' header."""
    body = _rendered_text(TEMPLATE)
    i_guard = body.find("{%- if corrections %}")
    i_head = body.find("<h2>Corrections</h2>")
    assert i_guard != -1 and i_head != -1
    assert i_guard < i_head, (
        "the Corrections heading sits outside the `if corrections` guard, so "
        "it would render with nothing under it"
    )


def _corrections_namespace():
    """Exec ONLY the corrections constants + helper out of app.py.

    AST surgery rather than `import app`, because importing app makes live
    RPC calls. This still executes the real source of the real function, so
    the test cannot drift from the call site.
    """
    tree = ast.parse(_read(APP))
    wanted = {"REGULATION_CORRECTION_WINDOW_DAYS", "REGULATION_CORRECTIONS"}
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & wanted:
                nodes.append(node)
        elif (isinstance(node, ast.FunctionDef)
              and node.name == "_visible_regulation_corrections"):
            nodes.append(node)
    assert len(nodes) == 3, (
        f"expected 2 constants + 1 helper in app.py, found {len(nodes)} -- "
        "the corrections mechanism moved and this test is stale"
    )
    ns = {"date": dt.date, "datetime": dt.datetime}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<app-subset>", "exec"), ns)
    return ns


def test_correction_window_is_seven_days():
    assert _corrections_namespace()["REGULATION_CORRECTION_WINDOW_DAYS"] == 7


def test_a_correction_shows_for_seven_days_then_drops_off():
    ns = _corrections_namespace()
    fn = ns["_visible_regulation_corrections"]
    entry = ns["REGULATION_CORRECTIONS"][0]
    on = dt.datetime.strptime(entry["date"], "%Y-%m-%d").date()
    assert fn(today=on), "a correction must show on its own date"
    assert fn(today=on + dt.timedelta(days=7)), "must still show on day 7"
    assert not fn(today=on + dt.timedelta(days=8)), (
        "a correction must drop off after the 7-day window -- the previous "
        "hard-coded block was 113 days old and still displayed"
    )


def test_future_dated_corrections_are_withheld():
    """Otherwise a typo pins a correction on the page indefinitely."""
    ns = _corrections_namespace()
    fn = ns["_visible_regulation_corrections"]
    entry = ns["REGULATION_CORRECTIONS"][0]
    on = dt.datetime.strptime(entry["date"], "%Y-%m-%d").date()
    assert not fn(today=on - dt.timedelta(days=1))


def test_a_malformed_correction_date_does_not_take_the_route_down():
    ns = _corrections_namespace()
    fn = ns["_visible_regulation_corrections"]
    ns["REGULATION_CORRECTIONS"].append({"date": "not-a-date", "text": "x"})
    fn(today=dt.date(2026, 12, 8))   # must not raise


# ───────────────────── 3. walker_health operator finding ───────────────────

def _walker():
    spec = iu.spec_from_file_location("cvs_cleanup", WALKER)
    mod = iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_clean_sweep_reports_no_finding_token():
    w = _walker()
    out = w.regulation_sweep_finding([], 20)
    assert w.REGULATION_UNMATCHED_TOKEN not in out
    assert out == "regulation_sources_ok=20"


def test_unmatched_sources_are_named_in_the_finding():
    """The count alone is not actionable -- the ids must travel with it."""
    w = _walker()
    out = w.regulation_sweep_finding(["cbdc-in-long-title", "brca-section-604"], 20)
    assert w.REGULATION_UNMATCHED_TOKEN in out
    assert "2/20" in out
    assert "brca-section-604" in out and "cbdc-in-long-title" in out


def test_finding_is_deterministic_and_skips_blanks():
    w = _walker()
    a = w.regulation_sweep_finding(["b-claim", "a-claim", None, ""], 3)
    b = w.regulation_sweep_finding(["a-claim", "b-claim"], 3)
    assert a == b, "finding must be order-independent for stable alerting"
    assert "2/3" in a
