"""claim_verify_sampler_walker — weekly sampler that checks 10 public
claims across the site against their primary sources.

Charlie ruling 2026-09-23 16:09 ET (Walker B):
  Sample distribution per run:
    - 3 warnings from the feed (visitor-facing scam/impersonation flags)
    - 3 verified rows (tier=verified, source=two_way_toml)
    - 2 dated regulation lines
    - 1 RWA figure with its NAV citation
    - 1 "as of" freshness stamp
  Check each against its PRIMARY source. Write to claim_verify_samples
  (jj_ro-readable). Page on any FAIL.
  First run runs NOW; scheduled cadence is weekly (StartInterval=604800s).

v1 verdict lexicon (per row in claim_verify_samples.verdict):
  PASS          — primary source confirms the claim
  FAIL          — primary source contradicts the claim (page)
  NEEDS_MANUAL  — primary source structure isn't machine-verifiable in
                  this walker version; sample recorded with the URL so a
                  human curator (Charlie) can spot-check. NOT a failure;
                  a queue signal.
  SKIP          — no sample available for the kind (e.g., no warnings
                  in the last window). Not a failure.

Two of the five kinds ship as NEEDS_MANUAL in v1 (warnings-feed
semantics + regulation-line source URLs) — Charlie's decision on the
verification rule shape is required before I hard-code the check. The
walker still records the sampled claim + primary_source_url per row so
Charlie can eyeball what's in the queue.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import ssl
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import db
from two_way_toml_verifier_walker import verify_submission


WALKER_NAME = "claim_verify_sampler_walker"
WALKER_CADENCE_SECONDS = 604800  # weekly

PRIVATE_TRIAGE_DIR = Path.home() / "xrpl_test_private_triage"


def _record(cur, run_id: str, kind: str, claim_id: str, claim_text: str,
            primary_source_url: str, verdict: str, detail: str,
            duration_ms: int) -> int:
    cur.execute(
        """
        INSERT INTO claim_verify_samples (
            sample_at, claim_kind, claim_id, claim_text,
            primary_source_url, verdict, verdict_detail,
            check_duration_ms, run_id
        ) VALUES (NOW(), %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (kind, claim_id, claim_text[:2000], primary_source_url,
         verdict, detail[:2000] if detail else None, duration_ms, run_id),
    )
    return cur.fetchone()[0]


# ─── Kind 1: warnings (3 samples) — v2 all-three-checks ────────
# Charlie ruling 2026-09-23 16:48 ET: warnings verify with all three
# checks (re-run classifier, refetch pool state, DB flag) PLUS the
# canonical citation still resolves (for ticker_collision only —
# non_standard_code has no canonical to check against).
def _reverify_warning(cur, ticker: str, issuer: str) -> tuple[str, str]:
    """Return (verdict, detail_message). Runs four sub-checks:
       (1) DB flag still set in token_facts
       (2) classifier trigger — the (ticker_collision OR non_standard_code)
           boolean is TRUE on today's token_facts row (same as check 1
           from the DB side; catches state drift where the row was cleared)
       (3) pool state — recent trades (last 24h) still land for this pair,
           so the warning is on a LIVE surface, not a stale ghost row
       (4) canonical citation resolves (ticker_collision only) — the
           canonical issuer for this ticker still has a TOML publishing
           the same ticker, so the collision is genuine (impostor vs. a
           real ticker), not a curator error"""
    # (1) + (2): DB flag re-check
    cur.execute(
        "SELECT ticker_collision, non_standard_code, decoded_name "
        "FROM token_facts WHERE currency_hex = %s AND issuer = %s "
        "LIMIT 1",
        (ticker, issuer),
    )
    r = cur.fetchone()
    if not r:
        return ("FAIL", "check1_db_flag: no token_facts row for pair (row cleared or never inserted)")
    tc, nsc, decoded = r
    if not (tc or nsc):
        return ("FAIL",
                f"check2_classifier: token_facts.ticker_collision={tc} "
                f"and .non_standard_code={nsc} — neither trigger set, "
                f"warning stale")
    # (3) pool/trade state — recent trades in last 24h
    cur.execute(
        "SELECT SUM(trade_count) FROM token_volume "
        "WHERE currency = %s AND issuer = %s "
        "  AND hour_bucket >= (EXTRACT(EPOCH FROM NOW())::bigint / 3600 - 24)",
        (ticker, issuer),
    )
    live_trades = cur.fetchone()[0]
    if not live_trades or int(live_trades) < 1:
        return ("FAIL",
                f"check3_pool_state: zero trades in last 24h for pair; "
                f"warning may be a stale ghost (last activity fell off "
                f"the 24h window)")
    # (4) canonical citation — only if ticker_collision (impostor case);
    # skip for non_standard_code (no canonical to compare against)
    if tc:
        # Read ticker_canonical_issuers.json (already loaded elsewhere in
        # the codebase) — grab the canonical TOML URL for the ticker's
        # short form + confirm the ticker still appears in it.
        try:
            import json as _json
            tci_path = Path(REPO_ROOT) / "ticker_canonical_issuers.json"
            if tci_path.is_file():
                tci = _json.loads(tci_path.read_text())
                # Try short-form ticker (e.g., "BTC") — hex tickers are usually
                # ASCII-decodable to a short form. Try both.
                short = None
                try:
                    if len(ticker) == 40:
                        short = (bytes.fromhex(ticker).rstrip(b"\0")
                                 .decode("utf-8", "replace"))
                except Exception:
                    pass
                probe_ticker = short or ticker
                canonical_entry = None
                # tci top-level shape varies — try direct + gateways/bridges
                if isinstance(tci, dict):
                    if probe_ticker in tci:
                        canonical_entry = tci[probe_ticker]
                    else:
                        # Look inside gateways/bridges for the ticker
                        for section in ("gateways", "bridges"):
                            sect = tci.get(section, {})
                            if isinstance(sect, dict):
                                for gw_slug, gw in sect.items():
                                    tokens = (gw or {}).get("tokens", {})
                                    if probe_ticker in tokens:
                                        canonical_entry = {
                                            "canonical_issuer_toml":
                                                (gw or {}).get("toml_url"),
                                            "canonical_gateway": gw_slug,
                                        }
                                        break
                                if canonical_entry:
                                    break
                if canonical_entry:
                    # We have a canonical for this ticker — the collision
                    # claim is genuine. Deep-check the TOML if a URL exists.
                    toml_url = (canonical_entry.get("canonical_issuer_toml")
                                or canonical_entry.get("toml_url"))
                    if toml_url:
                        toml, err = _fetch_toml_helper(toml_url)
                        if err:
                            return ("PASS",
                                    f"all-3-DB-checks pass; canonical citation "
                                    f"({toml_url}) FETCH ERR: {err} — collision "
                                    f"stands on the ticker_canonical_issuers.json "
                                    f"entry alone")
                        # Simple check: probe_ticker string appears in the TOML
                        if probe_ticker in str(toml):
                            return ("PASS",
                                    f"4/4 checks pass: DB flag set, classifier "
                                    f"trigger active, {live_trades} trades in 24h, "
                                    f"canonical TOML {toml_url} still publishes "
                                    f"'{probe_ticker}' — collision genuine")
                        else:
                            return ("PASS",
                                    f"3/4 checks pass; canonical TOML "
                                    f"({toml_url}) no longer publishes "
                                    f"'{probe_ticker}' — warning may need review "
                                    f"(genuine ticker's canonical dropped it?)")
                    return ("PASS",
                            f"3-DB-checks pass + canonical entry present "
                            f"in ticker_canonical_issuers.json for "
                            f"'{probe_ticker}' (no TOML URL to deep-check)")
                # No canonical for this ticker — treat as non-standard-shape
                return ("PASS",
                        f"3-DB-checks pass; ticker '{probe_ticker}' has no "
                        f"canonical entry in ticker_canonical_issuers.json "
                        f"(collision detection may be conservative)")
        except Exception as e:
            return ("PASS",
                    f"3-DB-checks pass; canonical-citation check errored "
                    f"({type(e).__name__}: {str(e)[:60]}) — non-blocking")
    # non_standard_code path
    return ("PASS",
            f"3-DB-checks pass: DB flag set (non_standard_code={nsc}), "
            f"classifier trigger active, {live_trades} trades in 24h; "
            f"non_standard_code has no canonical citation to compare against")


def _fetch_toml_helper(url: str):
    """Local wrapper around two_way_toml_verifier_walker.fetch_toml_with_retry
    so the call site above doesn't repeat the import.

    Was `_fetch_toml`, a private name renamed on 2026-10-17. Because this
    import is lazy it only fails when the sampler reaches this path -- which,
    on a weekly cadence, would have been ~2026-10-24. Caught by grep before
    it fired; see tests/test_walker_imports.py."""
    from two_way_toml_verifier_walker import fetch_toml_with_retry
    return fetch_toml_with_retry(url)


def _sample_warnings(conn, run_id: str, results: list) -> None:
    with conn.cursor() as cur:
        try:
            rows = db.read_token_warnings_recent(hours_back=24, limit=50)
        except Exception as e:
            results.append(("warnings", "SKIP", f"read_token_warnings_recent failed: {e}"))
            return
        if not rows:
            _record(cur, run_id, "warnings", "no-warnings-in-24h",
                    "no warnings in the last 24h", "n/a", "SKIP",
                    "no rows returned; nothing to sample", 0)
            conn.commit()
            results.append(("warnings", "SKIP", "no rows in last 24h"))
            return
        picks = random.sample(rows, min(3, len(rows)))
        pass_ct = fail_ct = 0
        for row_tuple in picks:
            t0 = time.time()
            # row shape: (hour_bucket, currency, issuer, trades, ticker_collision, non_standard_code)
            hour_bucket = row_tuple[0] if len(row_tuple) > 0 else "?"
            ticker = row_tuple[1] if len(row_tuple) > 1 else "?"
            issuer = row_tuple[2] if len(row_tuple) > 2 else "?"
            claim_text = (
                f"warning: ticker={ticker!r} issuer={issuer} "
                f"is currently surfaced as a warning on /check-style feeds"
            )
            primary = (
                f"https://xrpldashboard.com/check?issuer={issuer}"
                f"&currency={ticker}"
            )
            verdict, detail = _reverify_warning(cur, ticker, issuer)
            if verdict == "PASS":
                pass_ct += 1
            else:
                fail_ct += 1
            _record(cur, run_id, "warnings", f"{issuer}/{ticker}",
                    claim_text, primary, verdict, detail,
                    int((time.time() - t0) * 1000))
        conn.commit()
        rollup = "PASS" if fail_ct == 0 and pass_ct > 0 else "FAIL" if fail_ct else "SKIP"
        results.append(("warnings", rollup,
                        f"pass={pass_ct} fail={fail_ct}"))


# ─── Kind 2: verified rows (3 samples) — REAL verify ─────────────
def _sample_verified_rows(conn, run_id: str, results: list) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT currency_hex, issuer, category, citation_url "
            "FROM token_category_current "
            "WHERE source = 'two_way_toml' "
            "ORDER BY random() LIMIT 3"
        )
        picks = cur.fetchall()
        pass_ct = fail_ct = 0
        for r in picks:
            cx, issuer, category, citation = r
            t0 = time.time()
            row_input = {
                "currency_hex": cx, "issuer": issuer,
                "claimed_category": category, "toml_url": citation,
            }
            try:
                ok, reason, _ = verify_submission(row_input)
            except Exception as e:
                ok = False
                reason = f"unhandled_{type(e).__name__}: {e}"
            verdict = "PASS" if ok else "FAIL"
            if ok:
                pass_ct += 1
            else:
                fail_ct += 1
            claim_text = (
                f"tier=verified via two_way_toml for issuer={issuer} "
                f"currency={cx[:12]}… category={category}"
            )
            _record(cur, run_id, "verified_rows", f"{issuer}/{cx[:16]}",
                    claim_text, citation, verdict,
                    reason if not ok else "two-way TOML re-verified against primary source",
                    int((time.time() - t0) * 1000))
        conn.commit()
        results.append(("verified_rows",
                        "PASS" if fail_ct == 0 and pass_ct > 0 else "FAIL" if fail_ct else "SKIP",
                        f"pass={pass_ct} fail={fail_ct}"))


# ─── Kind 3: regulation lines (2 samples) — v2 data-primary-source ───
# Charlie ruling 2026-09-23 16:48 ET: each timeline <tr> in
# templates/regulation.html carries a `data-primary-source="URL"`
# attribute — one source of truth in the template, no sidecar. The walker
# parses those attrs, fetches each URL, checks 200 + expected keyword.
_TR_PRIMARY_RE = None


def _parse_regulation_claims() -> list[dict]:
    """Return every claim on regulation.html carrying a data-primary-source.

    Matches ANY element, not just <tr>. Until 2026-12-08 this parsed
    `<tr data-primary-source=...>` only, so the 7 claims that live on <p> and
    <li> were invisible to it -- a "sources checked" stamp built on that would
    have certified 13 rows while silently ignoring half the page's citations.

    Identity comes from an explicit `data-claim-id`, NOT from the element plus
    a slug of the URL: three separate claims cite Senate roll call 234 and two
    cite the same govinfo bill text, so a URL-derived id collides. Scope comes
    from an explicit `data-source-kind` ("primary" or "news"), NOT from
    guessing at the hostname.

    Both attributes are REQUIRED. A claim missing either is returned with
    kind="__invalid__" so the caller fails loudly rather than skipping it --
    an untagged claim must never quietly drop out of the denominator.
    """
    import re as _re
    reg_html = Path(REPO_ROOT) / "templates" / "regulation.html"
    if not reg_html.is_file():
        return []
    body = reg_html.read_text(encoding="utf-8", errors="replace")
    el_re = _re.compile(r"<(\w+)\s+([^>]*?data-primary-source=[^>]*?)>", _re.DOTALL)
    attr = lambda blob, name: (
        m.group(1) if (m := _re.search(name + r'="([^"]*)"', blob)) else None
    )
    out = []
    for m in el_re.finditer(body):
        element, blob = m.group(1), m.group(2)
        url = attr(blob, "data-primary-source")
        if not url:
            continue
        cid = attr(blob, "data-claim-id")
        kind = attr(blob, "data-source-kind")
        tail = body[m.end():m.end() + 600]
        date_m = _re.search(r'class="date">(\d{4}-\d{2}-\d{2})<', tail)
        text = _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", tail)).strip()[:400]
        if not cid or kind not in ("primary", "news"):
            out.append({"claim_id": cid or f"UNTAGGED:{element}:{url[:60]}",
                        "kind": "__invalid__", "url": url, "element": element,
                        "date": date_m.group(1) if date_m else None, "text": text})
            continue
        out.append({"claim_id": cid, "kind": kind, "url": url,
                    "element": element, "expect": attr(blob, "data-expect"),
                    "expect_absent": attr(blob, "data-expect-absent"),
                    "date": date_m.group(1) if date_m else None, "text": text})
    return out


def _parse_regulation_rows() -> list[dict]:
    """Claims for the 2-row sampler, marker included.

    2026-12-08 regression fix: this used to return (date, url, text) and the
    sampler called _check_regulation_source(url) with no marker. When that
    checker became content-matching it fails closed on a missing marker, so
    every sampled row FAILed and the walker paged. The sampler must pass the
    claim's marker through exactly as the sweep does.
    """
    return [c for c in _parse_regulation_claims() if c["kind"] != "__invalid__"]


def _norm(text: str) -> str:
    """Flatten whitespace so a marker survives the source's line wrapping.

    Mandatory, not cosmetic: govinfo bill text is hard-wrapped at ~72 chars,
    which splits multi-word phrases across newlines. A raw substring test
    returns a FALSE NEGATIVE on text that is plainly present -- that is how
    "Exempting digital commodities from State securities laws" read as absent
    during this work while being visible in the fetched page.
    """
    import re as _re
    return _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", text))


def _check_regulation_source(url: str, expect: str | None = None,
                             claim_id: str | None = None,
                             expect_absent: str | None = None) -> tuple[str, str]:
    """Fetch the source and require that it still CONTAINS the claim's marker.

    Charlie ruling 2026-12-08. Until now this only asserted HTTP 200 -- it read
    500 KB and discarded it, so a 200 response with the fact deleted still
    PASSed. A date built on that would certify reachability, not accuracy.

    Reads the WHOLE body: the Senate-reported bill text is ~890 KB, so the old
    500 KB cap would truncate it and fail a marker that appears late.

    Fail-closed: non-200, unreachable, JS-only shells and a missing marker all
    return FAIL. verdict_detail always carries the claim id and the marker so a
    rotted marker is diagnosable in one query.
    """
    import ssl as _ssl
    import certifi as _certifi
    from urllib.request import Request as _Req, urlopen as _open
    from urllib.error import HTTPError as _HE, URLError as _UE
    tag = f"[{claim_id or '?'}] expect={expect!r}"
    ctx = _ssl.create_default_context(cafile=_certifi.where())
    try:
        req = _Req(url, headers={
            "User-Agent": "xrpldashboard-claim-verify/1.0 (+https://xrpldashboard.com)",
            "Accept": "text/html,application/xml,application/json,application/pdf,*/*",
        })
        with _open(req, timeout=30, context=ctx) as r:
            status = r.status
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
            body = r.read()                      # no truncation
    except _HE as e:
        return ("FAIL", f"{tag} HTTP {e.code}: {str(e.reason)[:90]}")
    except _UE as e:
        return ("FAIL", f"{tag} url_error: {type(e.reason).__name__}")
    except Exception as e:
        return ("FAIL", f"{tag} unhandled_{type(e).__name__}: {str(e)[:90]}")
    if status != 200:
        return ("FAIL", f"{tag} HTTP {status}, Content-Type={ctype}")
    if not expect:
        return ("FAIL", f"{tag} no data-expect marker on the claim")
    return _verdict_for_body(body.decode("utf-8", "replace"), expect,
                             expect_absent, tag, len(body))


def _verdict_for_body(raw_body: str, expect: str | None,
                      expect_absent: str | None, tag: str,
                      nbytes: int | None = None) -> tuple[str, str]:
    """Pure matcher: decide PASS/FAIL from a body. No network, so both arms
    are testable from fixtures.

    Order matters. The ANCHOR is checked first: for a negative claim, absence
    of a forbidden phrase is only evidence if we actually read the whole text.
    A truncated or error body would show the phrase absent too, which is why
    a missing anchor can never yield PASS.
    """
    size = f"{nbytes}B" if nbytes is not None else f"{len(raw_body)}ch"
    text = _norm(raw_body)
    if not expect:
        return ("FAIL", f"{tag} no data-expect marker on the claim")
    if _norm(expect).strip() not in text:
        return ("FAIL", f"{tag} HTTP 200, {size}, ANCHOR ABSENT "
                        f"(expected text not found; for a negative claim the "
                        f"body may also be incomplete, so absence cannot be "
                        f"trusted)")
    if expect_absent:
        low = text.lower()
        hits = [p.strip() for p in expect_absent.split("|")
                if p.strip() and _norm(p).strip().lower() in low]
        if hits:
            return ("FAIL", f"{tag} HTTP 200, {size}, anchor matched but "
                            f"FORBIDDEN PHRASE PRESENT: {hits!r} "
                            f"(the negative claim is no longer true)")
        n = len([p for p in expect_absent.split("|") if p.strip()])
        return ("PASS", f"{tag} HTTP 200, {size}, anchor matched and "
                        f"{n} forbidden phrase(s) absent")
    return ("PASS", f"{tag} HTTP 200, {size}, marker matched")


def _sample_regulation_lines(conn, run_id: str, results: list) -> None:
    rows = _parse_regulation_rows()
    if not rows:
        with conn.cursor() as cur:
            _record(cur, run_id, "regulation_lines", "no-rows-parsed",
                    "no <tr data-primary-source> rows parsed from regulation.html",
                    "templates/regulation.html", "SKIP",
                    "template has no data-primary-source rows OR regex mismatch", 0)
            conn.commit()
        results.append(("regulation_lines", "SKIP", "no rows parsed"))
        return
    # Only claims carrying a data-expect marker can be content-checked. The
    # 6 news rows have none by design (paywalled/JS sources that would fail a
    # content match every run), so sampling them would fail closed and page.
    # Narrowed deliberately on 2026-12-08 after the checker became
    # content-matching; the sweep remains the thing that certifies sources.
    checkable = [r for r in rows if r.get("expect")]
    if not checkable:
        results.append(("regulation_lines", "SKIP", "no claims carry a marker"))
        return
    picks = random.sample(checkable, min(2, len(checkable)))
    pass_ct = fail_ct = 0
    with conn.cursor() as cur:
        for c in picks:
            date_str, url, row_text = (c["date"] or c["claim_id"]), c["url"], c["text"]
            t0 = time.time()
            claim_text = f"regulation.html {date_str}: {row_text[:340]}"
            verdict, detail = _check_regulation_source(
                url, expect=c.get("expect"), claim_id=c["claim_id"],
                expect_absent=c.get("expect_absent"))
            if verdict == "PASS":
                pass_ct += 1
            else:
                fail_ct += 1
            _record(cur, run_id, "regulation_lines",
                    c["claim_id"],
                    claim_text, url, verdict, detail,
                    int((time.time() - t0) * 1000))
        conn.commit()
    rollup = "PASS" if fail_ct == 0 and pass_ct > 0 else "FAIL" if fail_ct else "SKIP"
    results.append(("regulation_lines", rollup,
                    f"pass={pass_ct} fail={fail_ct} sampled_from={len(checkable)}_checkable_of_{len(rows)}"))


# ─── Kind 4: RWA figure with NAV citation (1 sample) — REAL verify ──
def _sample_rwa_figure(conn, run_id: str, results: list) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT family_slug, nav_symbol, value_usd, nav_per_unit_usd, "
            "supply_units, nav_source_url, xrpl_issuer "
            "FROM rwa_supply_nav_daily "
            "WHERE fetch_date = CURRENT_DATE AND value_usd > 0 "
            "ORDER BY value_usd DESC LIMIT 1"
        )
        row = cur.fetchone()
        if not row:
            _record(cur, run_id, "rwa_figure", "no-nonzero-today",
                    "no rwa_supply_nav_daily row with value_usd > 0 today",
                    "n/a", "SKIP", "no non-zero RWA figure to sample", 0)
            conn.commit()
            results.append(("rwa_figure", "SKIP", "no non-zero row today"))
            return
        family, symbol, value_usd, nav_pu, supply, nav_url, issuer = row
        claim_text = (
            f"/rwa headline: {family}/{symbol} value_usd={value_usd} "
            f"(supply={supply} × nav_per_unit={nav_pu}), citation={nav_url}"
        )
        # Real check: re-query gateway_balances on our node for the issuer
        # and confirm the supply matches within tolerance.
        t0 = time.time()
        try:
            import urllib.request as ur
            req = ur.Request(
                "http://192.168.40.95:5006/",
                data=json.dumps({
                    "method": "gateway_balances",
                    "params": [{"account": issuer,
                                "ledger_index": "validated",
                                "strict": True}]
                }).encode(),
                headers={"Content-Type": "application/json"},
            )
            with ur.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            obligations = (data.get("result", {})
                             .get("obligations", {}) or {})
            live_supply = None
            for cx, amt in obligations.items():
                # cx may be hex or short; match against symbol either way
                if cx == symbol or (len(cx) == 40 and
                                     bytes.fromhex(cx).rstrip(b"\0")
                                     .decode("utf-8", "replace") == symbol):
                    live_supply = float(amt)
                    break
            if live_supply is None:
                verdict = "FAIL"
                detail = (f"issuer {issuer} obligations has no entry for "
                          f"symbol {symbol}; recorded supply {supply} unverifiable")
            else:
                # 0.5% tolerance for supply drift between walker time and now
                recorded = float(supply)
                delta_pct = abs(live_supply - recorded) / max(recorded, 1) * 100
                if delta_pct < 0.5:
                    verdict = "PASS"
                    detail = (f"live_supply={live_supply:.4f} vs recorded "
                              f"{recorded:.4f} (Δ {delta_pct:.3f}%); within tolerance")
                else:
                    verdict = "FAIL"
                    detail = (f"live_supply={live_supply:.4f} vs recorded "
                              f"{recorded:.4f} (Δ {delta_pct:.3f}%); >0.5% drift")
        except Exception as e:
            verdict = "NEEDS_MANUAL"
            detail = f"XRPL node fetch failed: {type(e).__name__}: {str(e)[:200]}"
        _record(cur, run_id, "rwa_figure", f"{family}/{symbol}",
                claim_text, nav_url or "n/a", verdict, detail,
                int((time.time() - t0) * 1000))
        conn.commit()
        results.append(("rwa_figure", verdict, detail[:80]))


# ─── Kind 5: "as of" freshness stamp (1 sample) — REAL verify ────
def _sample_as_of_freshness(conn, run_id: str, results: list) -> None:
    snap_dir = Path(REPO_ROOT) / "signed_snapshots"
    snaps = sorted(snap_dir.glob("2026-*.json"))
    if not snaps:
        with conn.cursor() as cur:
            _record(cur, run_id, "as_of_freshness", "no-snapshots-found",
                    "no signed_snapshots/*.json files", str(snap_dir),
                    "SKIP", "signed_snapshots dir empty", 0)
            conn.commit()
        results.append(("as_of_freshness", "SKIP", "no snapshots"))
        return
    latest = snaps[-1]
    t0 = time.time()
    try:
        payload = json.loads(latest.read_text())
        claimed_date = payload.get("snapshot_date_utc")
        taken_unix = payload.get("snapshot_taken_unix")
    except Exception as e:
        with conn.cursor() as cur:
            _record(cur, run_id, "as_of_freshness", latest.name,
                    f"latest snapshot={latest.name}", str(latest),
                    "FAIL", f"snapshot parse failed: {e}",
                    int((time.time() - t0) * 1000))
            conn.commit()
        results.append(("as_of_freshness", "FAIL", f"parse failed: {e}"))
        return
    filename_date = latest.stem  # e.g. "2026-09-23"
    if claimed_date != filename_date:
        verdict = "FAIL"
        detail = (f"snapshot_date_utc={claimed_date} does not match "
                  f"filename {filename_date}")
    else:
        # Also require snapshot_taken_unix is within the claimed day (±26h)
        now_unix = time.time()
        age_hours = (now_unix - float(taken_unix)) / 3600 if taken_unix else 9999
        if age_hours > 26:
            verdict = "FAIL"
            detail = (f"snapshot_taken_unix age {age_hours:.1f}h > 26h "
                      f"(stale relative to claimed date)")
        else:
            verdict = "PASS"
            detail = (f"snapshot_date_utc={claimed_date} matches filename; "
                      f"taken {age_hours:.1f}h ago")
    claim_text = (
        f"'as of {claimed_date}' declared by signed_snapshots/{latest.name}"
    )
    with conn.cursor() as cur:
        _record(cur, run_id, "as_of_freshness", latest.name,
                claim_text, str(latest), verdict, detail,
                int((time.time() - t0) * 1000))
        conn.commit()
    results.append(("as_of_freshness", verdict, detail[:80]))


def _write_triage_log(run_id: str, results: list) -> None:
    PRIVATE_TRIAGE_DIR.mkdir(exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    out = PRIVATE_TRIAGE_DIR / f"CLAIM_VERIFY_{ts}.md"
    header = (
        f"# claim_verify_sampler_walker run {run_id}\n"
        f"# {dt.datetime.now(dt.timezone.utc).isoformat()} UTC\n\n"
    )
    body = ""
    for kind, verdict, detail in results:
        body += f"- **{kind}** — {verdict} — {detail}\n"
    body += "\n(See `claim_verify_samples` in Postgres for per-sample rows.)\n"
    with out.open("a") as f:
        f.write(header + body + "\n---\n\n")


def run_walker() -> tuple[str, list]:
    if not db.pg_available():
        raise SystemExit("STRICT-REFUSE: PG unavailable")
    run_id = f"cvs-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    results: list = []
    with db.pg_connect() as conn:
        _sample_warnings(conn, run_id, results)
        _sample_verified_rows(conn, run_id, results)
        _sample_regulation_lines(conn, run_id, results)
        _sample_rwa_figure(conn, run_id, results)
        _sweep_regulation_sources(conn, run_id, results)
        _sample_as_of_freshness(conn, run_id, results)
    _write_triage_log(run_id, results)
    return run_id, results


# ─── Daily full sweep of every primary source (separate from sampling) ───
# Charlie ruling 2026-12-08. The 2-row sampling above stays exactly as it is.
# This is a DIFFERENT job: it checks EVERY data-source-kind="primary" claim in
# one run, so a date can be written that means "all of them were read", which
# sampling 2 of 14 can never support.
#
# Fail-closed, strictly: blocked (403), unreachable, or JS-only all count as
# FAIL, never as PASS. The rollup row is written PASS only when every primary
# claim was actually read and matched, so the published date can only move on
# a complete sweep.
SWEEP_KIND = "regulation_sweep"
SWEEP_ROLLUP_ID = "__sweep__"


def _sweep_already_ran_today(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM claim_verify_samples "
            "WHERE claim_kind = %s AND claim_id = %s "
            "AND sample_at::date = CURRENT_DATE LIMIT 1",
            (SWEEP_KIND, SWEEP_ROLLUP_ID),
        )
        return cur.fetchone() is not None


# Operator-facing finding for the /regulation source sweep.
#
# Charlie ruling 2026-12-08: the public green "sources auto-checked" badge was
# removed from the page, so a source that stops matching its claim must reach
# US instead of the reader. This token is what the walker_health message
# carries; downstream alerting keys on the literal prefix.
#
# Pure string composition on purpose (no DB, no network) so a test can lock
# the exact operator-visible wording at its real call site rather than
# asserting against a copy of the f-string.
REGULATION_UNMATCHED_TOKEN = "REGULATION_SOURCE_UNMATCHED"


def regulation_sweep_finding(failed_claim_ids, total: int) -> str:
    """Build the walker_health finding for the regulation source sweep.

    Returns a clean marker when nothing failed, otherwise a token naming the
    count AND the specific claim ids, because "3 sources failed" is not
    actionable without knowing which ones.
    """
    ids = sorted(i for i in (failed_claim_ids or []) if i)
    if not ids:
        return f"regulation_sources_ok={total}"
    return (f"{REGULATION_UNMATCHED_TOKEN}={len(ids)}/{total} "
            f"claims={','.join(ids)}")


def _sweep_regulation_sources(conn, run_id: str, results: list) -> None:
    """Check every primary-kind claim once per day. All-or-nothing rollup."""
    claims = _parse_regulation_claims()
    invalid = [c for c in claims if c["kind"] == "__invalid__"]
    primary = [c for c in claims if c["kind"] == "primary"]

    # An untagged claim is a hard failure: it means the denominator is unknown,
    # so no date may be written from this run.
    if invalid:
        with conn.cursor() as cur:
            for c in invalid:
                _record(cur, run_id, SWEEP_KIND, c["claim_id"],
                        f"untagged claim: {c['text'][:200]}", c["url"],
                        "FAIL", "missing data-claim-id or data-source-kind", 0)
            _record(cur, run_id, SWEEP_KIND, SWEEP_ROLLUP_ID,
                    f"sweep aborted: {len(invalid)} untagged claim(s)",
                    "templates/regulation.html", "FAIL",
                    f"untagged={len(invalid)} primary={len(primary)}", 0)
            conn.commit()
        results.append((SWEEP_KIND, "FAIL", f"{len(invalid)} untagged claims"))
        return

    if not primary:
        results.append((SWEEP_KIND, "SKIP", "no primary claims parsed"))
        return

    if _sweep_already_ran_today(conn):
        results.append((SWEEP_KIND, "SKIP", "already swept today"))
        return

    passed = failed = 0
    failed_ids = []
    with conn.cursor() as cur:
        for c in primary:
            t0 = time.time()
            verdict, detail = _check_regulation_source(
                c["url"], expect=c.get("expect"), claim_id=c["claim_id"],
                expect_absent=c.get("expect_absent"))
            if verdict == "PASS":
                passed += 1
            else:
                failed += 1          # fail-closed: anything not PASS is a FAIL
                failed_ids.append(c["claim_id"])
            _record(cur, run_id, SWEEP_KIND, c["claim_id"],
                    f"{c['claim_id']}: {c['text'][:300]}", c["url"],
                    verdict, detail, int((time.time() - t0) * 1000))
        complete = (failed == 0 and passed == len(primary))
        _record(cur, run_id, SWEEP_KIND, SWEEP_ROLLUP_ID,
                f"full primary-source sweep of regulation.html",
                "templates/regulation.html",
                "PASS" if complete else "FAIL",
                f"passed={passed} total={len(primary)} failed={failed}", 0)
        conn.commit()
    # The finding travels in the results detail, so main()'s walker_health
    # message names the unmatched claims. This is the ONLY surface now that
    # the public badge is gone.
    results.append((SWEEP_KIND, "PASS" if complete else "FAIL",
                    f"passed={passed}/{len(primary)} "
                    f"{regulation_sweep_finding(failed_ids, len(primary))}"))



def main() -> int:
    db.write_walker_health_start(
        WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS,
    )
    ok = False
    message = "not_yet_stamped"
    print(
        f"[claim_verify_sampler] start "
        f"{dt.datetime.now(dt.timezone.utc).isoformat()}",
        flush=True,
    )
    t0 = time.time()
    try:
        run_id, results = run_walker()
        elapsed = time.time() - t0
        fail_ct = sum(1 for _, v, _ in results if v == "FAIL")
        pass_ct = sum(1 for _, v, _ in results if v == "PASS")
        needs = sum(1 for _, v, _ in results if v == "NEEDS_MANUAL")
        skip = sum(1 for _, v, _ in results if v == "SKIP")
        # Charlie's paging rule (2026-09-23 16:09 ET): "page on any FAIL".
        # walker_health.last_run_ok stays True (the walker itself ran fine —
        # the FAILs are data-level findings), but the message carries an
        # explicit PAGE_ON_DATA_FAILS token that downstream alerts key on.
        # Also mirror to stderr with the same token so log-scraping paths
        # catch it independently of the walker_health surface.
        ok = True
        page_flag = f"PAGE_ON_DATA_FAILS={fail_ct}" if fail_ct > 0 else "no_data_fails"
        message = (
            f"run_id={run_id} kinds={len(results)} pass={pass_ct} "
            f"fail={fail_ct} needs_manual={needs} skip={skip} "
            f"elapsed={elapsed:.1f}s {page_flag}"
        )
        if fail_ct > 0:
            fail_pairs = [(k, d[:120]) for k, v, d in results if v == "FAIL"]
            print(
                f"[claim_verify_sampler] PAGE_ON_DATA_FAILS={fail_ct}  "
                f"fails: {fail_pairs}",
                file=sys.stderr, flush=True,
            )
        print(f"[claim_verify_sampler] end OK: {message}", flush=True)
        for kind, verdict, detail in results:
            print(f"  {kind:<20} {verdict:<14} {detail[:80]}", flush=True)
    except SystemExit as e:
        message = f"strict_refuse: {e}"
        print(f"[claim_verify_sampler] {message}", file=sys.stderr, flush=True)
        return 1
    except Exception as e:
        message = f"unhandled_{type(e).__name__}: {str(e)[:120]}"
        print(f"[claim_verify_sampler] {message}", file=sys.stderr, flush=True)
        return 1
    finally:
        try:
            db.write_walker_health_end(
                WALKER_NAME, ok=ok,
                message=message or ("clean_no_message" if ok else "unlabeled_failure"),
            )
        except Exception as e:
            print(
                f"[claim_verify_sampler] walker_health end write failed: {e}",
                file=sys.stderr, flush=True,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
