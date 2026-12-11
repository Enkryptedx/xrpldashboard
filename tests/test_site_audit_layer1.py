"""Layer 1 nightly site audit (Charlie approved 2026-12-10).

Pure: imports content_policy + page_corrections + the audit module. No DB, no
network, and no `import app` -- not because importing app would reach the
network (measured 2026-12-11: `import app` makes ZERO network calls on this
tree; the live RPC calls are ROUTE-time), but because this audit layer is
meant to stand on content_policy alone. Every check is exercised against
text fixtures.
"""

import importlib.util
import os
import re
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import content_policy as cp  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "site_audit_layer1", os.path.join(ROOT, "scripts", "site_audit_layer1.py"))
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)

TODAY = date(2026, 12, 10)


# ══ one source of truth (Charlie: reuse #247's allowlist) ════════════════
def test_leak_test_imports_the_shared_policy_not_its_own_copy():
    src = open(os.path.join(HERE, "test_no_owner_name_leak.py"),
               encoding="utf-8").read()
    assert "from content_policy import" in src
    assert "AUTHORSHIP_MARKERS = (" not in src, (
        "#247's test must not keep a second copy of the allowlist"
    )
    assert "PUBLIC_ROUTES = [" not in src


def test_the_authorship_markers_survived_the_move():
    """Guard-the-guard: the move must not quietly drop a marker."""
    for marker in ("person-charlie", '"name": "Charlie Bruce"',
                   "Charlie Bruce is the developer",
                   "operated by Charlie Bruce"):
        assert marker in cp.AUTHORSHIP_MARKERS
    assert len(cp.AUTHORSHIP_MARKERS) == 8
    assert len(cp.PUBLIC_ROUTES) == 24


# ══ owner-name ═══════════════════════════════════════════════════════════
def test_owner_name_inside_a_marker_is_allowed():
    assert cp.owner_name_leaks(
        '<span id="person-charlie">Charlie Bruce</span>') == []


def test_owner_name_outside_a_marker_is_a_leak():
    assert cp.owner_name_leaks("/* TODO: ask Charlie about this */")


def test_owner_ruling_phrase_is_a_leak():
    assert cp.owner_name_leaks("<p>per owner ruling we changed it</p>")


# ══ banned words ═════════════════════════════════════════════════════════
def test_scam_and_impostor_are_always_errors():
    for word in ("scam", "impostor"):
        hits = cp.banned_word_hits(f"This account is a {word} and we said so.")
        assert hits and hits[0]["severity"] == "error", word


def test_scam_matches_inflections():
    """"scams"/"scammer" are the same accusation."""
    assert cp.banned_word_hits("known scammer wallet")
    assert cp.banned_word_hits("these scams keep appearing")


def test_bare_verified_is_an_error():
    hits = cp.banned_word_hits("This issuer is verified and totally safe.")
    assert hits and hits[0]["word"] == "verified"
    assert hits[0]["severity"] == "error"


def test_verified_inside_a_two_way_proof_label_is_allowed():
    for ok in ("1 two-way verified family",
               "Verified issuers display a green badge",
               "see /methodology#attestation for how verified works",
               "domain_two_way_proof is verified against xrp-ledger.toml"):
        assert cp.banned_word_hits(ok) == [], ok


def test_ambiguous_verified_mechanisms_are_review_not_error():
    """/check's finding tier and the leaf verdict are NOT the two-way proof,
    so they are surfaced for a ruling rather than silently exempted."""
    hits = cp.banned_word_hits("<span>All findings verified</span>")
    assert hits and hits[0]["severity"] == "review"


# ══ visible text ═════════════════════════════════════════════════════════
def test_visible_text_strips_script_style_and_comments():
    html = ("<style>.x{} /* verified */</style>"
            "<script>var scam=1;</script>"
            "<!-- ask Charlie -->"
            "<p>Hello&nbsp;world</p>")
    out = audit.visible_text(html)
    assert "verified" not in out and "scam" not in out
    assert "Charlie" not in out
    assert "Hello" in out


def test_banned_word_check_runs_on_visible_text_only():
    """A CSS class named --verified must not be a reader-facing finding."""
    html = "<style>.status-pill--verified{color:green}</style><p>Fine.</p>"
    assert [f for f in audit.check_page("/x", html, TODAY)
            if f["check"] == "banned_word"] == []


def test_owner_check_still_sees_style_and_script_blocks():
    """#247's leaks were INSIDE <style>/<script>; stripping must not hide
    them from the owner-name check."""
    html = "<style>/* Charlie said make it amber */</style><p>ok</p>"
    found = [f for f in audit.check_page("/x", html, TODAY)
             if f["check"] == "owner_name_leak"]
    assert found, "owner check must run on the raw body"


# ══ stale currency dates ═════════════════════════════════════════════════
def test_stale_date_next_to_a_currency_phrase_is_flagged():
    out = audit.find_stale_currency_dates("Last verified 2026-01-01.", TODAY)
    assert out and out[0]["check"] == "stale_currency_date"


def test_fresh_currency_date_is_not_flagged():
    assert audit.find_stale_currency_dates("as of 2026-12-05", TODAY) == []


def test_a_bare_historical_date_is_not_a_staleness_finding():
    """Phrase-anchored on purpose: /regulation and /methodology are full of
    legitimate old dates describing past events."""
    txt = "The CLARITY cloture vote was held 2026-09-15 in the Senate."
    assert audit.find_stale_currency_dates(txt, TODAY) == []


# ══ correction notes ═════════════════════════════════════════════════════
def test_expired_correction_note_is_an_error():
    txt = "Correction 2026-09-25: this page previously said 28 of 35."
    out = audit.find_expired_correction_notes(txt, TODAY)
    assert out and out[0]["check"] == "expired_correction_note"
    assert "76 days old" in out[0]["detail"]


def test_fresh_correction_note_is_silent():
    txt = "Correction 2026-12-09: the number above was off by one."
    assert audit.find_expired_correction_notes(txt, TODAY) == []


def test_boundary_day_seven_is_not_yet_expired():
    txt = "Correction 2026-12-03: fixed."
    assert audit.find_expired_correction_notes(txt, TODAY) == []


def test_undated_correction_note_is_flagged_because_it_cannot_expire():
    out = audit.find_expired_correction_notes("Corrected: we fixed it.", TODAY)
    assert out and out[0]["check"] == "undated_correction_note"


def test_the_word_correction_in_ordinary_prose_is_not_a_finding():
    """/terms and /contact carry "report a correction" links."""
    txt = "If a number looks wrong, use the data-correction link to tell us."
    assert audit.find_expired_correction_notes(txt, TODAY) == []


# ══ cross-page numbers ═══════════════════════════════════════════════════
def _page(n):
    return ("<p>A majority needs more than 80 percent of the validators "
            f"heard \u2014 {n - 7} of {n} today; {n - 8} is not enough.</p>")


def test_agreeing_pages_produce_no_finding():
    pages = {"/amendments": _page(35)}
    assert audit.extract_shared_numbers(pages) == []


def test_disagreeing_pages_are_an_error():
    spec = dict(audit.SHARED_NUMBERS[0])
    spec["routes"] = ("/amendments", "/network")
    saved = audit.SHARED_NUMBERS
    audit.SHARED_NUMBERS = (spec,)
    try:
        out = audit.extract_shared_numbers(
            {"/amendments": _page(35), "/network": _page(34)})
        assert out and out[0]["check"] == "cross_page_number_disagreement"
        assert "35" in out[0]["detail"] and "34" in out[0]["detail"]
    finally:
        audit.SHARED_NUMBERS = saved


# ══ links ════════════════════════════════════════════════════════════════
def test_known_refuser_403_is_not_a_broken_link():
    """congress.gov 403s our fetcher but is reachable by hand (2026-12-09).
    Without this the audit would cry wolf nightly and get ignored."""
    assert audit.link_finding("https://congress.gov/bill/1", 403, None) is None


def test_an_unlisted_host_403_is_still_a_finding():
    """sec.gov returns 200 for us, so a 403 there is real news."""
    f = audit.link_finding("https://sec.gov/rules/x", 403, None)
    assert f and f["check"] == "broken_link"


def test_404_is_a_broken_link_and_200_is_clean():
    assert audit.link_finding("https://x.test/a", 404, None)["severity"] == "error"
    assert audit.link_finding("https://x.test/a", 200, None) is None


def test_transport_error_is_a_warning_not_an_error():
    f = audit.link_finding("https://x.test/a", None, "TimeoutError: slow")
    assert f["severity"] == "warn"


# ══ it must never fix anything ═══════════════════════════════════════════
def test_the_audit_cannot_write_commit_or_open_a_pr():
    """Charlie's hard rule: reports only, no edits/PRs/merges, ever."""
    src = open(os.path.join(ROOT, "scripts", "site_audit_layer1.py"),
               encoding="utf-8").read()
    for forbidden in ("git commit", "git push", "gh pr", "git merge",
                      "INSERT INTO", "UPDATE ", "DELETE FROM",
                      "subprocess", "os.system"):
        assert forbidden not in src, f"audit must not contain {forbidden!r}"


def test_findings_are_reported_not_gated():
    """Exit 0 even with findings: a non-zero exit would make the scheduler
    treat a real finding as a broken job."""
    src = open(os.path.join(ROOT, "scripts", "site_audit_layer1.py"),
               encoding="utf-8").read()
    assert re.search(r"return 0\b", src)


def test_check_page_tags_every_finding_with_its_route():
    out = audit.check_page("/about", "<p>this is a scam</p>", TODAY)
    assert out and all(f["route"] == "/about" for f in out)
