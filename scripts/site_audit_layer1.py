#!/usr/bin/env python3
"""Layer 1 of the nightly site audit: deterministic, read-only, reports only.

Charlie approved 2026-12-10. Layer 1 is the FREE half: no model, no API, no
cost. It finds only things a script can prove, and it NEVER fixes anything --
no edits, no commits, no PRs, no merges, no DB writes. Ever. The whole value
is that a human can trust every line it prints without re-deriving it.

Layer 2 (the local Hermes-3-8B pass) is a separate, later build. Any finding
it ever proposes must come back through a deterministic re-check here before
it is listed.

CHECKS
  1. HTTP status            -- every public route answers 200
  2. Broken links           -- internal + external, with a known-403 allowlist
  3. Stale currency dates   -- "as of"/"last verified" dates past a threshold
  4. Expired correction notes -- past the site-wide 7-day window, or undated
  5. Banned words           -- scam / impostor / bare "verified"
  6. Owner-name leaks       -- outside #247's agreed authorship markers
  7. Cross-page number disagreement -- one fact, two pages, two answers

DESIGN: the pure check functions take TEXT and return findings, so CI can
exercise all of them with no DB, no network and no `import app`. Only
`fetch_route` and `main` touch the network.

WHY A KNOWN-403 ALLOWLIST (check 2): congress.gov returns 403 to our fetcher
while sec.gov returns 200 -- measured 2026-12-09. Without the allowlist this
check would cry wolf every single night and get ignored, which is worse than
not running it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from content_policy import (            # noqa: E402  one source of truth
    PUBLIC_ROUTES,
    banned_word_hits,
    owner_name_leaks,
)
from page_corrections import (          # noqa: E402  same window as the site
    CORRECTION_WINDOW_DAYS,
    extract_note_date,
)

BASE_URL = os.environ.get("AUDIT_BASE_URL", "https://xrpldashboard.com")

# Hosts that answer 4xx to automated fetchers but are NOT broken links.
# Keep this list short and dated; every entry is a measured observation.
KNOWN_FETCH_REFUSERS = {
    "congress.gov": "403 to our fetcher, verified reachable by hand 2026-12-09",
    "www.congress.gov": "same",
}

# A date next to one of these phrases is a CURRENCY claim: the page is
# asserting it is up to date. A bare date in prose (a historical event) is
# not, which is why this check is phrase-anchored rather than date-anchored.
CURRENCY_PHRASES = (
    "as of", "last verified", "last checked", "last updated", "updated",
    "re-verified", "current as of",
)
STALE_AFTER_DAYS = int(os.environ.get("AUDIT_STALE_AFTER_DAYS", "30"))

_ISO = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")

# One fact, asserted on more than one page. If two pages disagree, at least
# one is wrong -- the single highest-value deterministic check we have.
# Seeded with the majority-rule pair shipped 2026-12-10; extend as pairs are
# identified rather than guessing at regexes for numbers nobody cross-cites.
SHARED_NUMBERS = (
    {
        "label": "validators heard (majority denominator)",
        "routes": ("/amendments",),
        "pattern": re.compile(
            r"more than 80 percent of the validators heard\s*[\u2014\-]+\s*"
            r"(\d+)\s+of\s+(\d+)"),
        "group": 2,
    },
)


# ══ pure helpers ═════════════════════════════════════════════════════════
def visible_text(html: str) -> str:
    """Rendered HTML -> approximate reader-visible text.

    Strips <script>/<style> bodies first: a banned word inside a script is a
    different (code) problem, and leaving them in made every CSS class
    containing "verified" a false positive.
    """
    s = html or ""
    s = re.sub(r"(?is)<script\b.*?</script>", " ", s)
    s = re.sub(r"(?is)<style\b.*?</style>", " ", s)
    s = re.sub(r"(?s)<!--.*?-->", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def find_stale_currency_dates(text: str, today=None,
                              stale_after=STALE_AFTER_DAYS) -> list[dict]:
    """Dates adjacent to a currency phrase that are older than the threshold."""
    today = today or date.today()
    out = []
    low = (text or "").lower()
    for m in _ISO.finditer(text or ""):
        a = max(0, m.start() - 60)
        ctx_low = low[a:m.end() + 20]
        if not any(p in ctx_low for p in CURRENCY_PHRASES):
            continue
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        age = (today - d).days
        if age > stale_after:
            out.append({
                "check": "stale_currency_date",
                "severity": "warn",
                "detail": f"{m.group(1)} is {age} days old",
                "evidence": " ".join((text or "")[a:m.end() + 40].split())[:150],
            })
    return out


def find_expired_correction_notes(text: str, today=None) -> list[dict]:
    """Correction notes still rendering past the site-wide window.

    Would have caught the /amendments block that sat on the page for 76 days
    (removed 2026-12-10). An UNDATED note is also a finding: it can never
    expire on its own, so it would otherwise live forever.
    """
    today = today or date.today()
    out = []
    for m in re.finditer(r"(?i)\bcorrect(?:ion|ed)\b[^.]{0,120}", text or ""):
        seg = m.group(0)
        d = extract_note_date(seg)
        if d is None:
            # Only flag note-shaped text: "Correction:" / "Corrected Sep 25:".
            if not re.match(r"(?i)\bcorrect(?:ion|ed)\b\s*[:\u2014-]", seg):
                continue
            out.append({
                "check": "undated_correction_note",
                "severity": "warn",
                "detail": "correction note carries no ISO date, so it can "
                          "never expire",
                "evidence": " ".join(seg.split())[:150],
            })
            continue
        age = (today - d).days
        if age > CORRECTION_WINDOW_DAYS:
            out.append({
                "check": "expired_correction_note",
                "severity": "error",
                "detail": f"dated {d}, {age} days old, window is "
                          f"{CORRECTION_WINDOW_DAYS}",
                "evidence": " ".join(seg.split())[:150],
            })
    return out


def check_page(route: str, html: str, today=None) -> list[dict]:
    """Every pure check for one fetched page."""
    text = visible_text(html)
    findings = []
    findings += find_stale_currency_dates(text, today)
    findings += find_expired_correction_notes(text, today)
    for hit in banned_word_hits(text):
        findings.append({
            "check": "banned_word",
            "severity": hit["severity"],
            "detail": f"banned word {hit['word']!r}",
            "evidence": hit["evidence"],
        })
    # Owner-name check runs on the RAW body, not visible text: #247's leaks
    # were inside <style>/<script> blocks and static assets, which
    # visible_text() deliberately strips.
    for leak in owner_name_leaks(html):
        findings.append({
            "check": "owner_name_leak",
            "severity": "error",
            "detail": "owner reference outside the agreed authorship markers",
            "evidence": leak,
        })
    for f in findings:
        f["route"] = route
    return findings


def extract_shared_numbers(pages: dict) -> list[dict]:
    """Compare one fact across the pages that assert it."""
    out = []
    for spec in SHARED_NUMBERS:
        seen = {}
        for route in spec["routes"]:
            html = pages.get(route)
            if not html:
                continue
            m = spec["pattern"].search(visible_text(html))
            if m:
                seen[route] = m.group(spec["group"])
        if len(set(seen.values())) > 1:
            out.append({
                "check": "cross_page_number_disagreement",
                "severity": "error",
                "route": ", ".join(sorted(seen)),
                "detail": f"{spec['label']}: " + "; ".join(
                    f"{r}={v}" for r, v in sorted(seen.items())),
                "evidence": "same fact, different answers",
            })
    return out


def find_links(html: str) -> list[str]:
    return re.findall(r'href="([^"#?][^"]*)"', html or "")


def link_finding(url: str, status: int | None, err: str | None) -> dict | None:
    """Classify one link probe. Known refusers are not findings."""
    host = re.sub(r"^https?://([^/]+).*$", r"\1", url).lower()
    if host in KNOWN_FETCH_REFUSERS and status in (401, 403, 429):
        return None
    if err:
        return {"check": "link_unreachable", "severity": "warn",
                "detail": err, "evidence": url}
    if status is not None and status >= 400:
        return {"check": "broken_link", "severity": "error",
                "detail": f"HTTP {status}", "evidence": url}
    return None


# ══ I/O layer (never exercised in CI) ════════════════════════════════════
def fetch_route(route: str, timeout: int = 30):
    import urllib.error
    import urllib.request
    url = route if route.startswith("http") else BASE_URL + route
    req = urllib.request.Request(url, headers={"User-Agent": "jj-site-audit"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), None
    except urllib.error.HTTPError as e:
        return e.code, "", None
    except Exception as e:                       # noqa: BLE001
        return None, "", f"{type(e).__name__}: {e}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=None, help="findings JSONL path")
    ap.add_argument("--routes", nargs="*", default=None)
    ap.add_argument("--skip-links", action="store_true")
    args = ap.parse_args(argv)

    routes = args.routes or PUBLIC_ROUTES
    findings: list[dict] = []
    pages: dict[str, str] = {}

    for route in routes:
        status, body, err = fetch_route(route)
        if err:
            findings.append({"route": route, "check": "route_unreachable",
                             "severity": "error", "detail": err,
                             "evidence": route})
            continue
        if status != 200:
            findings.append({"route": route, "check": "http_status",
                             "severity": "error", "detail": f"HTTP {status}",
                             "evidence": route})
            continue
        pages[route] = body
        findings += check_page(route, body)
        time.sleep(0.2)                    # be gentle with our own origin

    findings += extract_shared_numbers(pages)

    if not args.skip_links:
        seen: set[str] = set()
        for route, body in pages.items():
            for href in find_links(body):
                if href.startswith("/"):
                    href = BASE_URL + href
                if not href.startswith("http") or href in seen:
                    continue
                seen.add(href)
                st, _b, er = fetch_route(href, timeout=20)
                f = link_finding(href, st, er)
                if f:
                    f["route"] = route
                    findings.append(f)
                time.sleep(0.1)

    order = {"error": 0, "warn": 1, "review": 2}
    findings.sort(key=lambda f: (order.get(f.get("severity"), 9),
                                 f.get("route", ""), f.get("check", "")))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            for f in findings:
                fh.write(json.dumps(f, sort_keys=True) + "\n")

    counts: dict[str, int] = {}
    for f in findings:
        counts[f.get("severity", "?")] = counts.get(f.get("severity", "?"), 0) + 1
    print("layer1: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
                        or "clean") + f" | routes={len(pages)}/{len(routes)}")
    for f in findings[:40]:
        print(f"  [{f.get('severity')}] {f.get('route')} {f.get('check')}: "
              f"{f.get('detail')}")
    # Exit 0 even with findings: this is a REPORT, not a gate. A non-zero
    # exit would make a scheduler treat a real finding as a broken job.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
