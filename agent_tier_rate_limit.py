"""Day 6 agent-tier rate limiting + fleet-block extension + AI-crawler
audit-URL header. Per docs/AGENT_TIER_DESIGN.md §Rate limiting + abuse
posture.

Shape:
- Anonymous / unidentified requests to agent-tier routes: 60/minute/IP
- Identified AI-crawler UAs (fetch-to-cite class per feedback_three_
  audience_rule): 300/minute/IP — warm citations, cold to scrapers
- 429 responses carry Retry-After; never silent throttling
- AI-crawler responses on agent-tier routes get X-XRPL-Dashboard-Audit-URL
  pointing at /coverage — the doc's "warm citations" touch
- Fleet signature detection extended from the proven /whales inline
  block (IL + Chrome/142 residential proxy 2026-07). Same signature
  applied to agent-tier routes so the fleet can't rotate to citing our
  spec instead of scraping /whales

The 3-audience rule is normative (feedback_three_audience_rule):
1. Humans: never friction — no agent-tier route is on the human path,
   so this module never touches them.
2. AI retrieval crawlers: never blocked, always identified — the
   `AI_CRAWLER_UA_SUBSTRINGS` list is a positive allowlist for
   fetch-to-cite classifiers. Additions require explicit review because
   the list is a public claim (surfaced in agents.json rate_limits copy).
3. Scraper fleets: cost-defended — fleet signature check applies before
   the rate-limit bucket, so a rotating residential fleet on Chrome/142
   is soft-blocked even at request 1 of its per-IP burst.

Three-question monitor rubric (feedback_three_question_monitor_rubric,
applied to the ai_crawler_hits telemetry surface built on top of this
module):
  Q1 What breaks silently? Writer death or table absence would zero
     the ai_crawler_hits stream. Guard: db._log_err surfaces write
     failures; count-nonzero-in-24h canary (queued).
  Q2 Ground-truth check? Compare hits.ua_class distribution against
     `/admin/stats` page_views for the same paths and same window; any
     ua_class we count MUST appear in raw page_view user_agent strings.
  Q3 Who watches it? Sunday queue audit reads ai_crawler_hits top-N;
     alarm surfaces on the same weekly cadence as R-series checks.

Route scope: `AGENT_TIER_ROUTE_PATHS` names the exact paths this module
guards. Kept explicit rather than pattern-matched — a new discovery
surface is a review-worthy decision, not an automatic broadening.

Test strategy: unit-test the classification functions in isolation
(no HTTP), integration-test the 429 shape via monkeypatched env-var
rates. Rate-limit bucket persists across tests via flask-limiter's
memory storage — tests that exercise the boundary use unique
User-Agent strings to isolate buckets.
"""
from __future__ import annotations

import os
from typing import Optional

from flask import request


# ── AI-crawler classification (positive allowlist) ──────────────────
#
# The three-audience rule: AI retrieval crawlers (fetch-to-cite) are
# ALWAYS identified and get the higher rate. AI training-only crawlers
# with no citation path are handled by the pre-existing _BLOCKED_UA
# _FRAGMENTS list in app.py (fast-path 403). This module is only about
# the citation class.
#
# Substring match is case-insensitive. Each entry MUST be:
# - Documented publicly on the crawler's operator page (link in comment)
# - Unambiguously a citation crawler, not a generic scraper masquerading
# - Present in Cloudflare's verified-bot inventory OR self-documented
#
# Adding an entry here is a claim (declared in agents.json rate_limits
# copy). Removing an entry is also a claim — do not silently trim.
AI_CRAWLER_UA_SUBSTRINGS = (
    # OpenAI (retrieval/citation, distinct from GPTBot-training-only)
    "gptbot",
    "oai-searchbot",
    "chatgpt-user",
    # Anthropic
    "claudebot",
    "claude-web",
    "claude-searchbot",
    # Perplexity
    "perplexitybot",
    "perplexity-user",
    # Google (retrieval; the Extended token distinguishes AI-training opt-in)
    "google-extended",
    "googleother",
    # Apple Intelligence (retrieval; Applebot proper is search-index legacy)
    "applebot-extended",
    # Meta AI retrieval (distinct from meta-externalagent which is
    # training-only and blocked in app.py's _BLOCKED_UA_FRAGMENTS)
    "meta-searchbot",
    # ByteDance / TikTok search
    "bytespider",
    # Common Crawl (research corpus; documented, non-fleet)
    "ccbot",
    # You.com
    "youbot",
    # ── Charlie ruling 2026-09-23 Wed 07:06 ET: AI-answer crawlers
    # Moonshot AI (Kimi)
    "kimibot",
    "kimi-searchbot",
    "moonshotbot",
    # 01.ai (Yi)
    "yibot",
    # Zhipu AI (ChatGLM, China)
    "chatglm-spider",
    # Brave Search
    "bravebot",
    # xAI (Grok — Twitter/X's AI)
    "grokbot",
    # DeepSeek
    "deepseekbot",
    # Alibaba (Qwen)
    "qwenbot",
    # Cohere
    "cohere-ai",
    # Huawei Cloud (Pangu)
    "pangubot",
    # DuckDuckGo (Duck Assist — retrieval, distinct from index bot)
    "duckassistbot",
    # Reflection AI
    "reflectionbot",
    # Keenable AI
    "keenablebot",
    # ── Charlie ruling 2026-09-23 Wed 07:20 ET: classify the SEO
    # ── crawler bucket + other big UNLISTED groups into first-class
    # ── labels. Fragments below all map to shared class labels via
    # ── _CLASS_LABEL_OVERRIDES to keep observatory reporting clean.
    # SEO / backlink crawlers (collectively 'seo-crawler')
    "ahrefsbot",
    "semrushbot",
    "mj12bot",
    "dotbot",
    "dataforseobot",
    "seranking",
    # Huawei PetalBot (real, declared — not the spoofed Android 7.0 cluster)
    "petalbot",
    # Lightpanda (declared headless-scraping framework)
    "lightpanda",
    # ── Charlie go 2026-12-13 07:36 ET: three self-declaring crawlers that
    # were landing in UNLISTED. LABELING ONLY -- every row of all three was
    # ALREADY is_bot=TRUE all-time, so the human pv/visitors they contribute
    # is 0/0 and there is NO human-count leak being fixed here. Sized
    # read-only all-time 2026-12-13:
    #
    #   ExaSearchBot      22,621 hits / 18,964 visitor hashes /   946 paths
    #                     2026-09-08 -> 2026-12-13, declares crawler.exa.ai
    #   ShapBot            8,800 hits /    327 visitor hashes / 1,056 paths
    #                     2026-06-20 -> 2026-12-13, name+version only
    #   stylecrawl-pilot   1,110 hits /      1 visitor hash   /   866 paths
    #                     single day 2026-12-07, berkeley.edu contact
    #
    # Both dicts are required: classify_ai_crawler() returns a label only
    # for a fragment in THIS tuple, and every one of these contains "bot" or
    # "crawl", so without the entry here they fall through _BOTLIKE_UA_HINTS
    # to UA_CLASS_UNLISTED and a CRAWLER_BUCKETS entry alone would be inert.
    "exasearchbot",
    "shapbot",
    "stylecrawl-pilot",
    # ── Charlie go 2026-12-13 22:21 ET: the four crawlers the 22:14 traffic
    # review found dominating UNLISTED the SAME day #292 shrank it. Again
    # LABELING ONLY -- all four were already is_bot=TRUE, so the human
    # pv/visitors they contribute is 0/0 and no leak is being closed. Sized
    # read-only all-time 2026-12-13 via jj_ro:
    #
    #   RiverBot      1,442 hits /  49 visitor hashes / 1,104 paths
    #                 2026-10-24 -> 2026-12-13, declares river.ai/bot
    #   SpiderLing    1,685 hits /  34 visitor hashes /   798 paths
    #                 2026-10-08 -> 2026-12-13, declares sketchengine.eu
    #   pircrawl      1,130 hits /   1 visitor hash   /   882 paths
    #                 single day 2026-12-13, berkeley.edu contact
    #   KakaoBot        739 hits / 478 visitor hashes /   511 paths
    #                 2026-10-14 -> 2026-12-13, declares cs.kakao.com
    #
    # KakaoBot also showed 19 is_bot=NULL rows at sizing time, stamped
    # 22:19:57-22:22:13 ET against an is_bot_writer watermark of 22:19:50 ET
    # -- writer lag past the watermark, not unclassified traffic. Same shape
    # as ExaSearchBot's 6 rows in #292.
    #
    # NOT added: "sketchengine", the alternate UA token Lexical Computing
    # documents for the SAME crawler. It has never been seen here as a UA --
    # an ILIKE '%sketchengine%' probe returns exactly SpiderLing's 1,685 rows
    # because the string occurs in SpiderLing's own operator URL. Adding it
    # ABOVE "spiderling" would relabel every one of those rows "sketchengine",
    # since this tuple returns on first match.
    "riverbot",
    "spiderling",
    "pircrawl",
    "kakaobot",
    # ── Charlie go 2026-12-18 20:06 ET: two crawlers found dominating
    # ── UNLISTED in the 19:32 ET traffic review (UNLISTED ran 497 -> 5,155
    # ── sitewide hits over Dec 14-18). Both buckets below are taken from the
    # ── operator's OWN declared purpose at the URL in its UA, fetched
    # ── 2026-12-18, not inferred.
    # ──
    # ── Sized read-only all-time via jj_ro, 2026-12-18:
    # ──   WoxaSearch   5,948 rows /   4 visitor hashes, 2026-12-17 -> 12-18
    # ──   MirendilBot    801 rows /  31 visitor hashes, 2026-12-14 -> 12-16
    # ──
    # ── Unlike #292/#296, these are NOT is_bot=TRUE on every row: WoxaSearch
    # ── is TRUE on 5,012 of 5,948 and MirendilBot on 801 of 801. WoxaSearch's
    # ── remaining 936 rows are is_bot IS NULL (unstamped by the writer), not
    # ── FALSE. They still contribute 0 human pageviews and 0 human visitors,
    # ── because both UA strings contain "bot" and the human predicate's
    # ── not-bot-UA clause excludes them independently of is_bot. So no human
    # ── leak is being closed here either -- but do not restate the "is_bot=TRUE
    # ── on every row all-time" wording from #292/#296, which is false here.
    "woxasearch",
    "mirendilbot",
    # MCP-Cloud probe
    "mcp-cloud",
    # ── Charlie ruling 2026-09-23 Wed 09:27 ET: search-index crawlers
    # ── (bucket = search-seo). Kept as their own classes rather than
    # ── collapsed — they're distinct operators with different crawl
    # ── behavior, unlike the SEO-backlink brands that all do the same
    # ── thing. Order matters: applebot-extended and google-extended
    # ── are already in the AI-answer list ABOVE these entries; the
    # ── tuple iterates top-to-bottom and returns first match, so
    # ── extended-variant UAs correctly match the AI-answer entries
    # ── before falling through to the bare search-index labels below.
    "googlebot",
    "bingbot",
    "amazonbot",
    "applebot",
    "duckduckbot",
    # ── Charlie go 2026-12-27 08:16 ET: found by the Dec 25-27 vs Dec 23-25
    # ── traffic review. UNLIKE #292/#296/#300, this crawler was NOT already
    # ── excluded from human counts -- it was the first real human-count leak
    # ── any of these reviews turned up. See the long note beside "SEOkicks"
    # ── in public_analytics_filters.py for the sizing; the short version is
    # ── 1,675 rows all-time, only 90 stamped is_bot=TRUE, and 1,522 human
    # ── pageviews from 5 visitor hashes inside one 48h window.
    # ──
    # ── The entry here is the LABEL half and is useless on its own, per this
    # ── tuple's pairing invariant: without the CRAWLER_BUCKETS entry below,
    # ── bucket_for() answers "other". stylecrawl-pilot is the live proof of
    # ── the inverse -- a KNOWN_BOT fragment since 2026-12-07 that still read
    # ── as UNLISTED until it was given both halves.
    # ──
    # ── Bucket is search-seo from the operator's OWN declared purpose at the
    # ── URL in its UA (seokicks.de/robot.html, read 2026-12-27): a backlink
    # ── and SEO index crawler. No training use is claimed.
    # ──
    # ── Placed AFTER the search-index block, not before: this tuple returns
    # ── on FIRST match, and no earlier fragment can match "seokicks" -- the
    # ── only other seo-bearing entry is "dataforseobot" (checked 2026-12-27).
    "seokicks",
)


# Fragment → canonical class label. Fragments NOT in this map return
# themselves as the class label (backwards compatible with the earlier
# tuple-of-labels design). Present here for two reasons:
#   1) Collapse Moonshot's three UAs (KimiBot, Kimi-SearchBot,
#      MoonshotBot) into one 'kimi' class so /observatory reports the
#      operator, not the SKU.
#   2) Bucket the six SEO / backlink crawlers into one 'seo-crawler'
#      class — Charlie's ruling 2026-09-23 Wed 07:20 ET. Same operator
#      kind, same tier, same policy story: they crawl for SEO products,
#      not for AI answers. Keeping them as one row on /observatory keeps
#      the unclassified bucket honest and small without pretending the
#      six brands are the same product.
_CLASS_LABEL_OVERRIDES = {
    "kimibot":        "kimi",
    "kimi-searchbot": "kimi",
    "moonshotbot":    "kimi",
    "ahrefsbot":      "seo-crawler",
    "semrushbot":     "seo-crawler",
    "mj12bot":        "seo-crawler",
    "dotbot":         "seo-crawler",
    "dataforseobot":  "seo-crawler",
    "seranking":      "seo-crawler",
}


# ── Crawler kind buckets (Charlie ruling 2026-09-23 Wed 07:35 ET) ────
#
# Four buckets tell an honest story on /observatory: which crawler
# hit us for what purpose. Ordering used in the display:
#   ai-answer   — retrieval-to-cite. In-conversation lookups, AI-answer
#                 index crawls. This is the bucket the "so what" line
#                 names and the headline table shows.
#   training    — bulk-ingest for model training corpora. Distinct from
#                 answer engines: no citation path back to us.
#   search-seo  — search-index crawlers + SEO backlink audit crawlers.
#   scraper     — declared headless-scraping frameworks and unfamiliar
#                 probes we haven't attributed to a legitimate operator.
#
# Anything not in the map falls into 'other' — a small residual bucket
# rendered as a footnote.
CRAWLER_BUCKETS = {
    # AI answer engines
    "chatgpt-user":      "ai-answer",
    "oai-searchbot":     "ai-answer",
    "claudebot":         "ai-answer",
    "claude-web":        "ai-answer",
    "claude-searchbot":  "ai-answer",
    "perplexitybot":     "ai-answer",
    "perplexity-user":   "ai-answer",
    "google-extended":   "ai-answer",
    "googleother":       "ai-answer",
    "applebot-extended": "ai-answer",
    "meta-searchbot":    "ai-answer",
    "youbot":            "ai-answer",
    "kimi":              "ai-answer",
    "yibot":             "ai-answer",
    "chatglm-spider":    "ai-answer",
    "bravebot":          "ai-answer",
    "grokbot":           "ai-answer",
    "deepseekbot":       "ai-answer",
    "qwenbot":           "ai-answer",
    "cohere-ai":         "ai-answer",
    "pangubot":          "ai-answer",
    "duckassistbot":     "ai-answer",
    "reflectionbot":     "ai-answer",
    "keenablebot":       "ai-answer",
    # Training crawlers
    "gptbot":            "training",   # OpenAI's training crawler
                                       # (retrieval is chatgpt-user +
                                       # oai-searchbot; docs at
                                       # platform.openai.com/docs/gptbot)
    "ccbot":             "training",   # Common Crawl corpus
    "bytespider":        "training",   # ByteDance training + search
    # Search / SEO
    "seo-crawler":       "search-seo", # Ahrefs / Semrush / MJ12 / DotBot
                                       # / DataForSeo / SERanking
                                       # (collapsed by _CLASS_LABEL_OVERRIDES)
    "petalbot":          "search-seo", # Huawei Petal Search
    # ── Charlie ruling 2026-09-23 Wed 09:27 ET: search-index crawlers
    # ── as their own labels (distinct operators, not collapsed).
    "googlebot":         "search-seo",
    "bingbot":           "search-seo",
    "amazonbot":         "search-seo",
    "applebot":          "search-seo", # bare Applebot; applebot-extended
                                       # stays in the AI-answer bucket above
    "duckduckbot":       "search-seo",
    # Scrapers
    "lightpanda":        "scraper",    # Declared headless framework
    "mcp-cloud":         "scraper",    # Unfamiliar probe (github.com/mcp-cloud)
    # Charlie go 2026-12-13: see the sizing block in
    # AI_CRAWLER_UA_SUBSTRINGS. Labeling only -- all three were already
    # is_bot=TRUE on every row all-time.
    "exasearchbot":      "search-seo", # crawler.exa.ai builds an AI SEARCH
                                       # INDEX; not a per-query answer fetch,
                                       # so deliberately not ai-answer
    "shapbot":           "scraper",    # no operator URL or contact, 1,056
                                       # paths over 6 months: bucket is
                                       # inferred from breadth, not declared
    "stylecrawl-pilot":  "scraper",    # declared academic pilot; already a
                                       # KNOWN_BOT fragment in
                                       # public_analytics_filters.py, which
                                       # is why it still read as UNLISTED --
                                       # that layer does not feed bucket_for
    # Charlie go 2026-12-13 22:21: see the second sizing block in
    # AI_CRAWLER_UA_SUBSTRINGS. Labeling only -- all four were already
    # is_bot=TRUE. Each bucket below is taken from the operator's OWN
    # declared purpose at the URL in its UA, read 2026-12-13, not inferred.
    "riverbot":          "training",   # river.ai/bot: pages "we use to train
                                       # and evaluate our AI models". The one
                                       # DECLARED training crawler of the set;
                                       # ai-answer would inflate the
                                       # citation metric, scraper would hide
                                       # a stated training use
    "spiderling":        "scraper",    # sketchengine.eu/crawler: corpus text
                                       # for linguistic analysis, and states
                                       # "not a generative-AI or search-engine
                                       # crawler" -- so explicitly NOT
                                       # training and NOT search-seo
    "pircrawl":          "scraper",    # swlee.me/pircrawl: Berkeley private-
                                       # information-retrieval research
                                       # snapshot, and states the pages are
                                       # "not used to train machine-learning
                                       # models" -- so not training. Same
                                       # operator as stylecrawl-pilot above,
                                       # which its page names as its earlier
                                       # crawl, so it inherits that bucket
    "seokicks":          "search-seo", # seokicks.de/robot.html: backlink +
                                      # SEO index crawler. Pairs with the
                                      # "seokicks" entry in
                                      # AI_CRAWLER_UA_SUBSTRINGS; neither half
                                      # works alone. Added 2026-12-27 with
                                      # the KNOWN_BOT fragment that closes its
                                      # human-count leak.
    "kakaobot":          "search-seo", # cs.kakao.com help page; Kakao's
                                       # portal/search index crawler. Widest
                                       # hash spread of the four (478 over
                                       # 511 paths), the index-crawl shape
    # Charlie go 2026-12-18 20:06 ET: see the third sizing block in
    # AI_CRAWLER_UA_SUBSTRINGS. Each bucket is the operator's OWN declared
    # purpose, quoted from the URL in its UA and fetched 2026-12-18.
    "woxasearch":        "search-seo", # woxa.com/bot: "the web search crawler
                                       # operated by WOXA Corporation LTD",
                                       # fetching pages "to build an
                                       # independent web search index" whose
                                       # results "cite and link directly back
                                       # to the original source". The page
                                       # also states "We do not retain or
                                       # reuse crawled pages to train AI or
                                       # machine-learning models", so NOT
                                       # training; and it is an index build,
                                       # not a per-query answer fetch, so NOT
                                       # ai-answer -- the same distinction
                                       # #292 drew for exasearchbot
    "mirendilbot":       "training",   # crawler.mirendil.dev/bot, operator
                                       # "Mirendil Research": fetches pages
                                       # "for scientific research and
                                       # open-web pretraining corpus
                                       # curation". "Pretraining corpus" is
                                       # the operator's own term, so training
                                       # rather than scraper -- same basis as
                                       # riverbot above. Signs every request
                                       # with RFC 9421 web-bot-auth, so the
                                       # UA claim is cryptographically
                                       # checkable even though we do not
                                       # verify it on the request path
    # Charlie ruling 2026-09-23 Wed 13:32 ET: behavioral fingerprint
    # class for generic-browser UAs with a session shape that reads as
    # scraping (no static-asset fetches + high hit count + narrow path
    # set). Labeled by the sitewide rollup query, not by
    # classify_ai_crawler — the UA is a real browser string; the
    # signal is the session profile. Classification only, no blocks.
    "scraper-unclassified": "scraper",
}

BUCKET_ORDER = ("ai-answer", "training", "search-seo", "scraper", "other")
BUCKET_LABELS = {
    "ai-answer":  "AI answer engines",
    "training":   "Training crawlers",
    "search-seo": "Search / SEO",
    "scraper":    "Scrapers",
    "other":      "Other",
}


def bucket_for(ua_class: str | None) -> str:
    """Return the bucket for a ua_class label, or 'other' if unknown.
    UNLISTED is treated separately by the observatory template (rendered
    below the buckets as an unclassified count)."""
    if not ua_class:
        return "other"
    return CRAWLER_BUCKETS.get(ua_class, "other")


AUDIT_URL_HEADER_NAME = "X-XRPL-Dashboard-Audit-URL"
AUDIT_URL_PATH = "/coverage"


# ── Route scope (explicit, review-required) ─────────────────────────
#
# Only these paths are guarded by the agent-tier limit + audit-header +
# fleet-block. Human-facing pages have their own limiter decorators or
# no limit at all (three-audience rule call #1).
AGENT_TIER_ROUTE_PATHS = frozenset({
    "/llms.txt",
    "/.well-known/agents.json",
    "/.well-known/security.txt",
    "/robots.txt",
    "/sitemap.xml",
    "/.well-known/snapshots/chain.json",
    "/.well-known/snapshots/pubkey.pem",
    "/openapi.json",
    "/docs",
})

# Prefix-matched routes with dynamic segments (per-date snapshots).
AGENT_TIER_ROUTE_PREFIXES = (
    "/.well-known/snapshots/",  # covers /.well-known/snapshots/{date}.json
)


def is_agent_tier_route(path: str) -> bool:
    """True if `path` is one of the machine-facing agent-tier surfaces
    guarded by this module. Anything else falls through to app.py's
    existing per-route limits and skips both the audit-URL header and
    the fleet-block."""
    if not path:
        return False
    if path in AGENT_TIER_ROUTE_PATHS:
        return True
    for prefix in AGENT_TIER_ROUTE_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def is_ai_crawler(user_agent: Optional[str]) -> bool:
    """True if the User-Agent matches a known citation crawler.
    Case-insensitive substring match; empty/None UA returns False."""
    if not user_agent:
        return False
    ua_lower = user_agent.lower()
    for fragment in AI_CRAWLER_UA_SUBSTRINGS:
        if fragment in ua_lower:
            return True
    return False


# ── ai_crawler_hits classification (Charlie's rule 2026-08-02) ──────
#
# `classify_ai_crawler` is the upgrade from `is_ai_crawler`: instead of
# a bool it returns WHICH crawler class matched, so the writer can bucket
# citation crawlers by operator. Two special classes exist beyond the
# 15-substring allowlist:
#
#   UA_CLASS_UNLISTED — UA smells bot-like (contains "bot" / "crawl" /
#       "spider" / "http" / "python" / "curl" etc.) but does NOT match
#       any allowlist entry. Charlie's rule: "if the Day 6 classifier's
#       UA list turns out to catch something unexpected in live traffic
#       (a spoofed UA, an unlisted agent), log it honestly as its own
#       class rather than forcing it into the fifteen."
#
#   None (return) — normal browser or empty UA. NOT logged to
#       ai_crawler_hits (that's what page_views is for). The caller
#       decides what to do with a None return.
#
# Design contract: this classifier is called on the request path, so
# it must be allocation-cheap. Case-lower once, membership-test against
# short substring tuples. No regex.
UA_CLASS_UNLISTED = "UNLISTED"

# Substrings that mark a UA as "something automated" without matching
# our positive allowlist. Case-insensitive. Kept small and boring on
# purpose — the point is to catch spoofers and unlisted agents, not to
# reinvent the training-crawler blocklist (that's app.py's job via
# _BLOCKED_UA_FRAGMENTS).
_BOTLIKE_UA_HINTS = (
    "bot",
    "crawl",
    "spider",
    "scrape",
    "fetch",
    "http-client",
    "http_client",
    "python-requests",
    "python-urllib",
    "aiohttp",
    "httpx",
    "okhttp",
    "curl/",
    "wget/",
    "go-http-client",
    "java/",
    "libwww",
    "headlesschrome",
    "phantomjs",
)


def classify_ai_crawler(user_agent: Optional[str]) -> Optional[str]:
    """Return the matched AI-crawler class label for a User-Agent, or
    None for normal browser / empty UA (which should not be logged to
    ai_crawler_hits).

    Return values:
    - Exact substring from AI_CRAWLER_UA_SUBSTRINGS for a known citation
      crawler (e.g. "gptbot", "claudebot", "perplexitybot"). Case-lowered
      as stored in the allowlist.
    - UA_CLASS_UNLISTED for a bot-shaped UA that doesn't match the
      allowlist — Charlie's rule 2026-08-02: don't force spoofers into
      the 15.
    - None for empty/None UA or a UA with no bot-hint substring.

    Called on the request path; must stay allocation-light."""
    if not user_agent:
        return None
    ua_lower = user_agent.lower()
    for fragment in AI_CRAWLER_UA_SUBSTRINGS:
        if fragment in ua_lower:
            return _CLASS_LABEL_OVERRIDES.get(fragment, fragment)
    for hint in _BOTLIKE_UA_HINTS:
        if hint in ua_lower:
            return UA_CLASS_UNLISTED
    return None


# ── Fleet signature (extension of /whales inline block) ─────────────
#
# Founding case: 2026-07-22, 2,036 unique IPs from IL geo hitting /whales
# with a single Chrome/142 UA string, 3am-7am IDT cron. Fleet-block first-
# night result 2026-07-23: BLOCKED with no adaptation; IL /whales collapsed
# 210 → 30 requests. Same signature applied here so the fleet cannot
# rotate from /whales to citing our OpenAPI spec (a competitor-intel
# scraping path we don't want to subsidize).
#
# Returning a label (not just bool) so instrumentation can distinguish
# multiple future fleets and so the whales_cache_daily.blocked counter
# gains a signature dimension in the follow-up.
FLEET_BLOCK_RETRY_AFTER_SECONDS = 86400  # 24h — well-behaved compliance signal


def fleet_signature(req=None) -> Optional[str]:
    """Return the fleet-signature label if the current request matches
    a known scraper-fleet fingerprint, else None.

    Signatures (add here on new-fleet observation, one per line):
    - IL_Chrome142_residential_2026_07: IL geo + Chrome/142 UA, first
      seen 2026-07-22 hitting /whales via rotating residential proxy.
    - AionBot_declared_2026_09_19: AionBot self-declares in UA as
      "compatible; AionBot/N.N" and the classifier does mark those rows
      is_bot=TRUE (matched by BOT_UA_PATTERNS %bot/%), but the
      request-time rate limiter's per-IP anon bucket (60/min) lets a
      well-paced scraper run indefinitely without tripping — Sat 09-19
      weekly analytics found 681 /check.json hits across 8 hashes in
      one day, ALL served 200 with zero 429s. Same class as IL_Chrome142:
      cost-defend at the fleet layer before the rate bucket fires.
    - Lightpanda_declared_2026_09_21: Lightpanda is a self-declared
      headless-browser library ("Lightpanda/N.N" in UA). Charlie
      Monday build item 7: the disguised-Chrome fleet investigation
      surfaced 1,156 hits from 1,147 distinct visitor_hashes over
      7 days — a rotating residential-proxy fleet. Real users don't
      emit this UA, so false-positive risk is essentially zero.
      Prior state: caught by is_bot_writer (Lightpanda already in
      KNOWN_BOT_UA_FRAGMENTS), served 200, counted-and-discarded
      post-hoc. This signature pushes the block one hop upstream so
      we save the render + write cost.
    """
    r = req if req is not None else request
    country = r.headers.get("CF-IPCountry", "")
    ua = r.headers.get("User-Agent", "")
    if country == "IL" and "Chrome/142" in ua:
        return "IL_Chrome142_residential_2026_07"
    if "AionBot" in ua:
        return "AionBot_declared_2026_09_19"
    if "Lightpanda" in ua:
        return "Lightpanda_declared_2026_09_21"
    return None


# ── Dynamic rate for flask-limiter ──────────────────────────────────
#
# flask-limiter accepts a callable in @limiter.limit(...); the callable
# is invoked in request context so `flask.request` works. Env-var
# overrides let tests exercise the boundary with a tight rate.

def _client_ip_for_tier() -> Optional[str]:
    """Prefer CF-Connecting-IP (Render sits behind Cloudflare), then
    X-Forwarded-For's first hop, then request.remote_addr. Kept local
    to this module to avoid a circular import with app._client_ip."""
    cf = request.headers.get("CF-Connecting-IP")
    if cf:
        return cf.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr


def agent_tier_limit_rate() -> str:
    """Return the rate-limit string for the current request.

    Charlie ruling 2026-09-22 Tue PM: the elevated rate is a verified-
    identity tier, not a citation-intent tier. Only crawlers whose UA
    claim we can INDEPENDENTLY VERIFY via rDNS + forward-confirm
    (crawler_identity_check.verify) get AGENT_TIER_AI_RATE. A UA that
    CLAIMS to be GPTBot / Googlebot / Bingbot / ClaudeBot / Perplexity
    but connects from an IP whose PTR doesn't resolve back to the
    operator's published domain gets the ANONYMOUS rate — same as any
    browser.

    Assignment:
    - UA matches an rDNS-verifiable claim (crawler_identity_check
      policy dict) AND verify() == "trusted": AGENT_TIER_AI_RATE
      (default 300/hr).
    - UA matches an rDNS-verifiable claim but verify() ∈ {forged,
      no_ptr, resolve_failed}: AGENT_TIER_ANON_RATE (60/min). Claimant
      not proven; treated as anonymous. rDNS failure never grants the
      elevated tier (Charlie's rule: fail closed on identity check).
    - UA matches a citation class we know but don't verify by rDNS
      (bytespider, ccbot, youbot, google-extended, applebot-extended,
      meta-searchbot, claude-searchbot, perplexity-user):
      AGENT_TIER_ANON_RATE (60/min). Still logged to ai_crawler_hits by
      the caller — the UA signal is real, we just don't grant the tier
      without an identity anchor.
    - No AI-crawler UA claim at all: AGENT_TIER_ANON_RATE.

    Tests override via env vars to exercise the boundary."""
    ua = request.headers.get("User-Agent", "")

    # Verified-identity gate takes precedence over is_ai_crawler. Even
    # a UA outside AI_CRAWLER_UA_SUBSTRINGS (e.g. plain "Googlebot",
    # "bingbot") gets the elevated tier IF the rDNS check passes.
    try:
        from crawler_identity_check import match_ua_claim, verify
        if match_ua_claim(ua):
            ip = _client_ip_for_tier()
            verdict, _ptr = verify(ua, ip)
            if verdict == "trusted":
                return os.environ.get("AGENT_TIER_AI_RATE", "300 per hour")
            return os.environ.get("AGENT_TIER_ANON_RATE", "60 per hour")
    except Exception:
        pass

    # No rDNS-verifiable UA claim. Everything else — including citation
    # crawlers we can't PTR-verify — goes to the anonymous tier.
    # Charlie ruling 2026-09-23 Wed 06:58 ET: default corrected from
    # "60 per minute" (= 3,600/hr) to "60 per hour" — the prior value
    # inverted the design (anon 3,600/hr outranked verified 300/hr).
    # Sept 6 design: 60/hr anon, 300/hr verified, 600/hr MCP; verified
    # strictly above anon, MCP above both. Human-facing HTML routes
    # (that never call agent_tier_limit_rate) keep their hardcoded
    # @limiter.limit("60 per minute") — that's a distinct browser-page
    # tier, documented in agents.json.rate_limits.human_html_pages.
    return os.environ.get("AGENT_TIER_ANON_RATE", "60 per hour")
