"""Day 6 agent-tier rate-limit + fleet-block + AI-crawler audit-header tests.

Guards the design contract from docs/AGENT_TIER_DESIGN.md §Rate limiting +
abuse posture:

  - Anonymous requests to agent-tier surfaces: bucketed limit, 429 +
    Retry-After on breach (never silent throttling)
  - AI-crawler UAs get a higher bucket AND the X-XRPL-Dashboard-Audit-URL
    header on every response (warm-citations touch)
  - Fleet-signature match returns 429 immediately, bypassing bucket
    (same signature that runs on /whales inline block)
  - Non-agent-tier paths (/health, /) are untouched by all three arms

Rate boundaries are tested via env-var overrides that pinch the anon rate
down to a testable count. flask-limiter memory storage persists across
tests within a run, so bucket tests use unique User-Agent strings to
avoid cross-test bucket pollution.
"""
from __future__ import annotations

import os

import pytest


# ── unit: is_ai_crawler ─────────────────────────────────────────────

def test_is_ai_crawler_gptbot():
    from agent_tier_rate_limit import is_ai_crawler
    assert is_ai_crawler("Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)")


def test_is_ai_crawler_claudebot_case_insensitive():
    from agent_tier_rate_limit import is_ai_crawler
    assert is_ai_crawler("CLAUDEBOT/1.0")
    assert is_ai_crawler("claudebot/1.0")
    assert is_ai_crawler("Mozilla/5.0 (compatible; ClaudeBot/1.0)")


def test_is_ai_crawler_perplexity():
    from agent_tier_rate_limit import is_ai_crawler
    assert is_ai_crawler("Mozilla/5.0 (compatible; PerplexityBot/1.0)")


def test_is_ai_crawler_google_extended():
    from agent_tier_rate_limit import is_ai_crawler
    assert is_ai_crawler("Mozilla/5.0 Google-Extended")


def test_is_ai_crawler_regular_chrome_false():
    from agent_tier_rate_limit import is_ai_crawler
    assert not is_ai_crawler(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
    )


def test_is_ai_crawler_empty_or_none():
    from agent_tier_rate_limit import is_ai_crawler
    assert not is_ai_crawler("")
    assert not is_ai_crawler(None)


# ── unit: classify_ai_crawler (returns class label, not bool) ───────
#
# Charlie's rule 2026-08-02: unlisted / spoofed UAs get their own class
# 'UNLISTED' — never forced into the 15-substring allowlist.


def test_classify_returns_matched_substring_for_known_crawler():
    from agent_tier_rate_limit import classify_ai_crawler
    assert classify_ai_crawler("Mozilla/5.0 (compatible; GPTBot/1.2)") == "gptbot"
    assert classify_ai_crawler("ClaudeBot/1.0") == "claudebot"
    assert classify_ai_crawler("PerplexityBot/1.0") == "perplexitybot"
    assert classify_ai_crawler("Google-Extended") == "google-extended"


def test_classify_returns_unlisted_for_bot_shaped_ua():
    from agent_tier_rate_limit import classify_ai_crawler, UA_CLASS_UNLISTED
    # Bot-shaped substrings that don't match the allowlist.
    for ua in [
        "curl/8.4.0",
        "python-requests/2.31",
        "Wget/1.21",
        "Go-http-client/1.1",
        "MysteryScrapeBot/9",
        "SomeSpider/1",
        "HeadlessChrome/141",
    ]:
        assert classify_ai_crawler(ua) == UA_CLASS_UNLISTED, ua


def test_classify_returns_none_for_normal_browser():
    from agent_tier_rate_limit import classify_ai_crawler
    assert classify_ai_crawler(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
    ) is None
    assert classify_ai_crawler(
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Safari/604.1"
    ) is None


def test_classify_returns_none_for_empty_or_none():
    from agent_tier_rate_limit import classify_ai_crawler
    assert classify_ai_crawler(None) is None
    assert classify_ai_crawler("") is None


def test_classify_allowlist_wins_over_unlisted():
    # A UA that contains both an allowlist entry AND a bot-hint must
    # resolve to the allowlist entry, not UNLISTED. Real-world UAs
    # frequently contain "bot" alongside the specific name.
    from agent_tier_rate_limit import classify_ai_crawler
    assert classify_ai_crawler("GPTBot spider crawler") == "gptbot"


# ── unit: is_agent_tier_route ───────────────────────────────────────

def test_is_agent_tier_route_exact_matches():
    from agent_tier_rate_limit import is_agent_tier_route
    for path in [
        "/llms.txt",
        "/.well-known/agents.json",
        "/.well-known/security.txt",
        "/robots.txt",
        "/sitemap.xml",
        "/.well-known/snapshots/chain.json",
        "/.well-known/snapshots/pubkey.pem",
        "/openapi.json",
        "/docs",
    ]:
        assert is_agent_tier_route(path), path


def test_is_agent_tier_route_snapshot_date_prefix():
    from agent_tier_rate_limit import is_agent_tier_route
    assert is_agent_tier_route("/.well-known/snapshots/2026-07-31.json")


def test_is_agent_tier_route_human_pages_false():
    from agent_tier_rate_limit import is_agent_tier_route
    for path in ["/", "/whales", "/rlusd", "/methodology", "/coverage", "/analytics"]:
        assert not is_agent_tier_route(path), path


def test_is_agent_tier_route_empty_path_false():
    from agent_tier_rate_limit import is_agent_tier_route
    assert not is_agent_tier_route("")


# ── unit: fleet_signature ───────────────────────────────────────────

class _FakeReq:
    def __init__(self, headers):
        self.headers = headers


def test_fleet_signature_il_chrome_142_matches():
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({
        "CF-IPCountry": "IL",
        "User-Agent": "Mozilla/5.0 Chrome/142.0.0.0 Safari/537.36",
    })
    assert fleet_signature(req) == "IL_Chrome142_residential_2026_07"


def test_fleet_signature_us_chrome_142_no_match():
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({
        "CF-IPCountry": "US",
        "User-Agent": "Mozilla/5.0 Chrome/142.0.0.0 Safari/537.36",
    })
    assert fleet_signature(req) is None


def test_fleet_signature_il_chrome_141_no_match():
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({
        "CF-IPCountry": "IL",
        "User-Agent": "Mozilla/5.0 Chrome/141.0.0.0 Safari/537.36",
    })
    assert fleet_signature(req) is None


def test_fleet_signature_empty_headers_no_match():
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({})
    assert fleet_signature(req) is None


def test_fleet_signature_lightpanda_matches():
    """Lightpanda is a self-declared headless-browser library; the UA
    fragment is a hard positive signal (Charlie ruling 2026-09-21,
    Monday build item 7). 7-day baseline was 1,156 hits from 1,147
    distinct visitor_hashes — rotating residential-proxy fleet."""
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({"User-Agent": "Lightpanda/1.0"})
    assert fleet_signature(req) == "Lightpanda_declared_2026_09_21"


def test_fleet_signature_lightpanda_substring_matches():
    """UA can carry Lightpanda in a chained token, still catches."""
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({
        "User-Agent": "Mozilla/5.0 Lightpanda/1.1 (+headless) Chrome/140",
    })
    assert fleet_signature(req) == "Lightpanda_declared_2026_09_21"


def test_fleet_signature_chrome140_alone_no_lightpanda_match():
    """A bare Chrome UA — no Lightpanda fragment — does NOT match.
    Signature is narrow-positive on the self-declared library, not on
    Chrome-version guessing."""
    from agent_tier_rate_limit import fleet_signature
    req = _FakeReq({"User-Agent": "Mozilla/5.0 Chrome/140.0.0.0 Safari/537.36"})
    assert fleet_signature(req) is None


# ── integration: audit-URL header ───────────────────────────────────

def test_ai_crawler_response_has_audit_url_header(client):
    """AI-crawler UAs get X-XRPL-Dashboard-Audit-URL on agent-tier
    routes — the warm-citations touch."""
    r = client.get(
        "/llms.txt",
        headers={"User-Agent": "GPTBot/1.2 (+https://openai.com/gptbot)"},
    )
    assert r.status_code == 200
    from agent_tier_rate_limit import AUDIT_URL_HEADER_NAME
    assert AUDIT_URL_HEADER_NAME in r.headers
    assert r.headers[AUDIT_URL_HEADER_NAME].endswith("/coverage")


def test_anonymous_response_no_audit_url_header(client):
    """Anonymous requests don't get the audit-URL header — no
    citation-graph value to expose, per design doc."""
    r = client.get(
        "/llms.txt",
        headers={"User-Agent": "curl/8.4.0"},
    )
    assert r.status_code == 200
    from agent_tier_rate_limit import AUDIT_URL_HEADER_NAME
    assert AUDIT_URL_HEADER_NAME not in r.headers


def test_human_page_no_audit_url_header_even_for_ai_crawler(client):
    """Non-agent-tier routes never get the audit-URL header, even for
    an AI-crawler UA. The header is a machine-consumption breadcrumb;
    HTML pages have inline audit surfaces."""
    r = client.get(
        "/",
        headers={"User-Agent": "ClaudeBot/1.0"},
    )
    from agent_tier_rate_limit import AUDIT_URL_HEADER_NAME
    assert AUDIT_URL_HEADER_NAME not in r.headers


# ── integration: fleet-block ────────────────────────────────────────

def test_fleet_signature_returns_429_on_agent_tier_route(client):
    """IL + Chrome/142 fingerprint on /llms.txt → 429 + Retry-After
    + X-Fleet-Signature label. Founding /whales fleet signature
    extended to the agent-tier surface."""
    r = client.get(
        "/llms.txt",
        headers={
            "CF-IPCountry": "IL",
            "User-Agent": "Mozilla/5.0 Chrome/142.0.0.0 Safari/537.36",
        },
    )
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "86400"
    assert r.headers.get("X-Fleet-Signature") == "IL_Chrome142_residential_2026_07"


def test_fleet_signature_fires_on_any_route_including_human_pages(client):
    """Fleet block widened 2026-09-20 (Sun) to fire on every route,
    not just agent-tier surfaces (see app.py `_agent_tier_fleet_block`
    docstring: 'Was gated on is_agent_tier_route(request.path) (Day 6
    design) — that shape covered llms.txt … but NOT /check. AionBot
    proved the miss.'). Homepage / must 429 when the fleet signature
    matches — the block is UA-fingerprint-scoped, not route-scoped,
    because a scraper fleet targets whichever endpoint has the data
    it wants, including the human-facing pages."""
    r = client.get(
        "/",
        headers={
            "CF-IPCountry": "IL",
            "User-Agent": "Mozilla/5.0 Chrome/142.0.0.0 Safari/537.36",
        },
    )
    assert r.status_code == 429
    assert r.headers.get("X-Fleet-Signature") == "IL_Chrome142_residential_2026_07"


def test_fleet_signature_lightpanda_fires_on_any_route(client):
    """Lightpanda-declared UA gets 429 on /, /check, /amendments,
    /llms.txt — every route, no allow-listed page. This is the whole
    point of item 7: push the block upstream so we save the render
    cost, not just count-and-discard post-hoc."""
    for path in ("/", "/check", "/amendments", "/llms.txt"):
        r = client.get(path, headers={"User-Agent": "Lightpanda/1.0"})
        assert r.status_code == 429, (
            f"Lightpanda on {path} did NOT 429 (got {r.status_code})"
        )
        assert r.headers.get("X-Fleet-Signature") == "Lightpanda_declared_2026_09_21"
        assert r.headers.get("Retry-After") == "86400"


# ── integration: rate-limit boundary ────────────────────────────────

def test_agent_tier_429_includes_retry_after(client, monkeypatch):
    """Boundary behavior: pinch the anon rate down and blow past it.
    Response must be 429 with Retry-After (per design doc — "never
    silent throttling")."""
    from app import limiter
    limiter.reset()
    monkeypatch.setenv("AGENT_TIER_ANON_RATE", "2 per minute")

    ua = "curl/rate-test-anon-boundary/8.4.0"
    # First 2 should pass under the 2/min bucket.
    for i in range(2):
        r = client.get("/llms.txt", headers={"User-Agent": ua})
        assert r.status_code == 200, f"request {i} unexpectedly {r.status_code}"

    # The 3rd should breach.
    r = client.get("/llms.txt", headers={"User-Agent": ua})
    assert r.status_code == 429
    assert "Retry-After" in r.headers, "flask-limiter must set Retry-After on 429"

    limiter.reset()


def test_ai_crawler_gets_higher_bucket(client, monkeypatch):
    """Same bucket count for the AI crawler UA should NOT breach
    when the anon rate is pinched — verifies the two-tier bucket
    routing works. Anon rate = 1/min; AI rate = 100/min; fire 3
    requests as the AI crawler → all pass.

    Charlie ruling 2026-09-23 Wed 06:58 ET: the AI-tier branch fires
    only when crawler_identity_check.verify() returns 'trusted' (rDNS
    PTR + forward-confirm both pass against the UA's published
    suffix). A unit test can't produce a real trusted PTR, so we
    monkeypatch verify() to return ('trusted', 'bot.openai.com').
    Without this monkeypatch the AI-tier branch never fires and the
    test collapses to the anon branch — that's the shape the test
    was silently failing in before this ruling."""
    from app import limiter
    limiter.reset()
    monkeypatch.setenv("AGENT_TIER_ANON_RATE", "1 per minute")
    monkeypatch.setenv("AGENT_TIER_AI_RATE", "100 per minute")

    import crawler_identity_check as _cic
    monkeypatch.setattr(_cic, "verify", lambda ua, ip: ("trusted", "bot.openai.com"))

    ua = "GPTBot/rate-test-ai-bucket/1.2"
    for i in range(3):
        r = client.get("/llms.txt", headers={"User-Agent": ua})
        assert r.status_code == 200, f"AI-crawler request {i} got {r.status_code}"

    limiter.reset()


def test_fleet_block_bypasses_rate_limit_bucket(client, monkeypatch):
    """Fleet signature match is a soft-block; it returns 429 without
    consuming the rate-limit bucket. Ordering matters — fleet check
    fires before limiter check."""
    from app import limiter
    limiter.reset()
    monkeypatch.setenv("AGENT_TIER_ANON_RATE", "100 per minute")

    r = client.get(
        "/llms.txt",
        headers={
            "CF-IPCountry": "IL",
            "User-Agent": "Mozilla/5.0 Chrome/142.0.0.0 Safari/537.36",
        },
    )
    assert r.status_code == 429
    # The signature header proves the block came from the fleet check,
    # not the rate limiter.
    assert r.headers.get("X-Fleet-Signature") == "IL_Chrome142_residential_2026_07"

    limiter.reset()


# ── contract: agents.json rate-limit copy mentions the enforcement ──

def test_agents_json_rate_limit_copy_matches_module(client, monkeypatch):
    """agents.json declares '60 requests/hour/IP' and '300 requests/hour'.
    If we ever change the defaults in agent_tier_rate_limit.agent_tier_limit_rate,
    we must also update the agents.json copy — this test guards the two
    staying in sync.

    Charlie ruling 2026-09-23 Wed 06:58 ET: the AI-tier module-side
    computation only fires when rDNS verify() returns 'trusted'. In a
    unit test we can't produce that from a real PTR, so we monkeypatch
    verify() → ('trusted', 'bot.openai.com') for the AI-tier call and
    let the anon-tier call fall through the natural 'not-a-bot-claim'
    branch. Prior version of this test never actually exercised the
    AI branch — it always fell back to anon and asserted '300' in a
    string that read '60 per minute', which was silently failing."""
    aj = client.get("/.well-known/agents.json").get_json()
    anon_copy = aj["rate_limits"]["anonymous"]
    ai_copy = aj["rate_limits"]["identified_ai_crawler"]
    mcp_copy = aj["rate_limits"]["mcp_session"]
    human_copy = aj["rate_limits"]["human_html_pages"]

    import agent_tier_rate_limit as atrl
    import crawler_identity_check as _cic
    saved_anon = os.environ.pop("AGENT_TIER_ANON_RATE", None)
    saved_ai = os.environ.pop("AGENT_TIER_AI_RATE", None)
    try:
        # Anon default: no crawler UA claim → 'not_a_bot_claim' path.
        with client.application.test_request_context(
            "/", headers={"User-Agent": "curl/8.4.0"}
        ):
            default_anon = atrl.agent_tier_limit_rate()
        # AI default: fake rDNS 'trusted' verdict so the AI branch fires.
        monkeypatch.setattr(_cic, "verify", lambda ua, ip: ("trusted", "bot.openai.com"))
        with client.application.test_request_context(
            "/", headers={"User-Agent": "GPTBot/1.2"}
        ):
            default_ai = atrl.agent_tier_limit_rate()
    finally:
        if saved_anon is not None:
            os.environ["AGENT_TIER_ANON_RATE"] = saved_anon
        if saved_ai is not None:
            os.environ["AGENT_TIER_AI_RATE"] = saved_ai

    # 11c0269 (2026-09-23, "Rate-limit coherent set") deliberately rewrote the
    # `anonymous` and `human_html_pages` copy as DESCRIPTIVE prose carrying no
    # number and no unit — they describe which clients fall in the tier, and
    # the rate itself lives in the module default (anon) or in a separate
    # flask-limiter decorator (human). The numeric/unit coherence check below
    # therefore applies only to the tiers whose copy states a rate by design.
    # Asserting digits in the prose tiers is what had this test red: it was
    # guarding a copy shape that was intentionally retired.
    import re

    NUMERIC_COPY = {"identified_ai_crawler": ai_copy, "mcp_session": mcp_copy}
    PROSE_COPY = {"anonymous": anon_copy, "human_html_pages": human_copy}

    # (a) numbers must appear in both copy and default, for numeric tiers
    assert "300" in ai_copy and "300" in default_ai, (
        f"AI copy {ai_copy!r} vs module default {default_ai!r}"
    )
    assert "600" in mcp_copy, f"mcp copy {mcp_copy!r} missing 600"
    # The anon rate is still guarded — on the module side, which is where it
    # now lives. This keeps the original drift guard intact.
    assert "60" in default_anon, (
        f"anon module default lost its rate: {default_anon!r}"
    )

    # (a2) the prose tiers must STAY prose. A number creeping back into this
    # copy would be a second place the rate is stated, free to drift from the
    # module -- exactly the divergence this test exists to prevent.
    for name, copy in PROSE_COPY.items():
        assert not re.search(r"\d", copy), (
            f"{name} copy is prose-only by design (11c0269); it now states a "
            f"number and would drift from the module: {copy!r}"
        )

    # (b) units — agent-tier is hourly; human page tier is per-minute.
    assert "hour" in default_anon.lower(), (
        f"anon must be hourly (agent tier): default={default_anon!r}"
    )
    assert "hour" in ai_copy.lower() and "hour" in default_ai.lower(), (
        f"AI must be hourly (agent tier): copy={ai_copy!r} default={default_ai!r}"
    )
    assert "hour" in mcp_copy.lower(), f"MCP must be hourly: {mcp_copy!r}"
    for name, copy in NUMERIC_COPY.items():
        assert copy.strip(), f"{name} copy is empty"


def test_agent_tier_ordering_invariant(client, monkeypatch):
    """Charlie ruling 2026-09-23 Wed 06:58 ET, Sept 6 design:
      verified crawler (300/hr) > anonymous agent (60/hr)
      MCP session (600/hr)     > verified crawler (300/hr)
      MCP session (600/hr)     > anonymous agent (60/hr)
    If someone ever bumps anonymous above verified (the inversion
    that shipped from ~2026-09-11 through 2026-09-23), or bumps
    verified above MCP, this test fails."""
    aj = client.get("/.well-known/agents.json").get_json()

    def _hourly(copy: str) -> int:
        """Parse the leading number from a rate-limit copy string and
        convert to hourly. Handles 'N requests/hour', 'N requests/minute',
        'N tool calls/hour', etc."""
        import re
        # Accepts 'N requests/hour', 'N tool calls/hour' and the module's own
        # 'N per hour' shape -- the last is needed because the anonymous rate
        # is read from the module, not from agents.json copy (see below).
        m = re.search(
            r"(\d[\d,]*)\s*(?:requests|tool calls)?\s*(?:/|per)?\s*(hour|minute)",
            copy.lower(),
        )
        assert m, f"could not parse rate from: {copy!r}"
        n = int(m.group(1).replace(",", ""))
        return n if m.group(2) == "hour" else n * 60

    # The `anonymous` and `human_html_pages` copy is deliberately prose-only
    # since 11c0269 (2026-09-23), so the anon tier's number must come from the
    # module default rather than from agents.json. Parsing the prose is what
    # had this test red; the ordering invariant itself is unchanged.
    import agent_tier_rate_limit as atrl
    import crawler_identity_check as _cic

    monkeypatch.setattr(_cic, "verify", lambda ua, ip: ("unverified", None))
    saved_anon = os.environ.pop("AGENT_TIER_ANON_RATE", None)
    try:
        with client.application.test_request_context(
            "/", headers={"User-Agent": "curl/8.4.0"}
        ):
            anon_rate = atrl.agent_tier_limit_rate()
    finally:
        if saved_anon is not None:
            os.environ["AGENT_TIER_ANON_RATE"] = saved_anon

    anon_hr = _hourly(anon_rate)
    ai_hr = _hourly(aj["rate_limits"]["identified_ai_crawler"])
    mcp_hr = _hourly(aj["rate_limits"]["mcp_session"])

    # Sept 6 design ordering — verified strictly above anonymous, MCP above both.
    assert ai_hr > anon_hr, (
        f"verified AI crawler ({ai_hr}/hr) must be strictly above anonymous "
        f"agent ({anon_hr}/hr); Sept 6 design"
    )
    assert mcp_hr > ai_hr, (
        f"MCP session ({mcp_hr}/hr) must be strictly above verified AI "
        f"crawler ({ai_hr}/hr); Sept 6 design"
    )
    assert mcp_hr > anon_hr, (
        f"MCP session ({mcp_hr}/hr) must be strictly above anonymous "
        f"agent ({anon_hr}/hr); Sept 6 design"
    )
    # Human page tier is separate and its copy is prose-only (11c0269); its
    # rate lives in its own flask-limiter decorator, not in this payload, so
    # there is no hourly number here to order against. Assert the tier is
    # still declared and still describes itself as the browser-page tier.
    human_copy = aj["rate_limits"]["human_html_pages"]
    assert human_copy.strip(), "human_html_pages tier missing"
    assert "browser-page tier" in human_copy.lower(), (
        f"human_html_pages no longer identifies itself as the browser-page "
        f"tier: {human_copy!r}"
    )
