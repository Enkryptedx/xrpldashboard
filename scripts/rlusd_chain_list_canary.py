"""Flag when Ripple's published RLUSD chain list stops matching our copy.

WHY THIS EXISTS (2027-01-01). templates/rlusd.html said "RLUSD is a stablecoin
that lives on two networks at once" for months while Ripple's own docs listed
EIGHT chains. That was a false claim about RLUSD, not a scope statement about
us, and nothing on the site could have caught it: the number was typed prose
with no source behind it.

The page now names all eight and links Ripple's token-addresses doc. That
fixes today and guarantees nothing about tomorrow -- Ripple adds chains. So
this canary re-reads their page and reports when the list it publishes stops
matching the list we print.

DESIGN NOTE. The expected list is pinned HERE, and the template is asserted
against this pin by tests/test_rlusd_chain_list.py. One source, two consumers:
editing the names in the template without updating the pin fails the test
rather than silently leaving the canary comparing against stale copy. That is
the failure mode this whole audit batch kept finding -- a number with no
producer behind it.

A fetch failure is NOT a pass. An unreachable docs page means we are blind to
drift, which is a finding in its own right, so it is reported rather than
swallowed. Same discipline as the Jan-1 escrow watch: a watcher that cannot
see must not look healthy.
"""

import logging
import os
import re
import ssl
import sys
import urllib.error
import urllib.request

import certifi

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402

logging.basicConfig(
    format="%(asctime)s [rlusd_chain_list_canary] %(levelname)s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

WALKER_NAME = "rlusd_chain_list_canary"
WALKER_CADENCE_SECONDS = 86400  # daily

SOURCE_URL = (
    "https://docs.ripple.com/products/stablecoin/overview/token-addresses"
)
REQUEST_TIMEOUT = 15

# The eight chains Ripple published on 2027-01-01, verified against the
# explorer list on that page. Spelled as RIPPLE spells them: "XRPL" not
# "XRP Ledger", "INK" not "Ink". templates/rlusd.html must name exactly
# these, in this order -- tests/test_rlusd_chain_list.py enforces it.
EXPECTED_CHAINS = (
    "XRPL",
    "Ethereum",
    "Base",
    "INK",
    "Optimism",
    "Robinhood Chain",
    "Unichain",
    "XRPL EVM Sidechain",
)

# Ripple's page enumerates each chain once in a "Blockchain explorers" list,
# one anchor per chain. Matching THAT is far more stable than parsing the prose
# above it, which groups six chains into a single sentence.
#
# 2027-01-01, first run: this was originally a MARKDOWN-bullet regex
# (r"^\s*[-*]\s*\[([^\]]+)\]\(http"), built from a fixture I shaped by hand
# after reading the page through a markdown extractor. The canary fetches with
# urllib and gets 388KB of raw HTML with zero markdown bullets, so it parsed 0
# chains on its very first run. The unit test passed because the fixture and
# the regex shared my wrong assumption -- a self-fulfilling fixture. The
# fixture now comes from the real fetched HTML.
#
# Anchored on the explorer hostnames rather than the link text alone, so a
# nav/footer link whose text happens to read "Base" cannot be mistaken for a
# chain entry.
_EXPLORER_HOSTS = (
    "livenet.xrpl.org", "etherscan.io", "basescan.org",
    "explorer.inkonchain.com", "explorer.optimism.io",
    "robinhoodchain.blockscout.com", "unichain.blockscout.com",
    "explorer.xrplevm.org",
)
_EXPLORER_LINE = re.compile(
    r'<a[^>]+href="https?://[^"]*(?:'
    + "|".join(re.escape(h) for h in _EXPLORER_HOSTS)
    + r')[^"]*"[^>]*>([^<]{1,48})</a>',
    re.I,
)


def _fetch(url: str = SOURCE_URL) -> str:
    ctx = ssl.create_default_context(cafile=certifi.where())
    req = urllib.request.Request(
        url, headers={"User-Agent": "xrpldashboard-chain-list-canary/1.0"}
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT, context=ctx) as r:
        return r.read().decode("utf-8", "replace")


def parse_chains(body: str) -> list[str]:
    """Chain names from the Blockchain explorers list, in page order. Pure.

    De-duplicates while preserving order: the same explorer may legitimately
    be linked more than once on the page, and a duplicate would otherwise read
    as a chain-count change.
    """
    seen, out = set(), []
    for name in _EXPLORER_LINE.findall(body):
        n = name.strip()
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def compare(found: list[str], expected=EXPECTED_CHAINS) -> dict:
    """Diff found vs pinned. Pure, so the verdict table is unit-testable."""
    exp = list(expected)
    added = [c for c in found if c not in exp]
    removed = [c for c in exp if c not in found]
    return {
        "found": found,
        "count": len(found),
        "added": added,
        "removed": removed,
        "reordered": (not added and not removed and found != exp),
        "matches": found == exp,
    }


def run() -> int:
    db.write_walker_health_start(
        WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS
    )
    try:
        body = _fetch()
    except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
        # Blind, not clean. Report it.
        msg = f"fetch failed ({type(e).__name__}) -- cannot verify chain list"
        log.error(msg)
        db.write_walker_health_end(
            WALKER_NAME, ok=False, message=msg, findings_count=1
        )
        return 1

    found = parse_chains(body)
    if not found:
        msg = (
            "parsed 0 chains from the explorer list -- Ripple's page layout "
            "likely changed; the parser, not the list, needs review"
        )
        log.error(msg)
        db.write_walker_health_end(
            WALKER_NAME, ok=False, message=msg, findings_count=1
        )
        return 1

    result = compare(found)
    if result["matches"]:
        msg = f"chain list unchanged: {result['count']} chains match the pin"
        log.info("PASS: %s", msg)
        db.write_walker_health_end(
            WALKER_NAME, ok=True, message=msg, findings_count=0
        )
        return 0

    parts = [f"Ripple now publishes {result['count']} chains"]
    if result["added"]:
        parts.append(f"ADDED: {', '.join(result['added'])}")
    if result["removed"]:
        parts.append(f"REMOVED: {', '.join(result['removed'])}")
    if result["reordered"]:
        parts.append("order changed")
    parts.append("update EXPECTED_CHAINS and templates/rlusd.html together")
    msg = " | ".join(parts)
    log.error("DRIFT: %s", msg)
    db.write_walker_health_end(
        WALKER_NAME, ok=False, message=msg, findings_count=1
    )
    return 1


if __name__ == "__main__":
    sys.exit(run())
