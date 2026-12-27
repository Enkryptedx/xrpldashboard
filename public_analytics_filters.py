"""Shared public-analytics filter constants + SQL fragments.

Charlie ruling 2026-09-20 (evening): /analytics and scripts/
weekly_analytics.py must read from the same functions and allow-lists.
Prior state — /analytics counted googlebot as human (398 hits/7d) while
the morning report excluded it (~14/day); /analytics reported 147
countries while weekly_analytics reported 176. Divergence bred
inconsistent public numbers.

This module is the ONE DEFINITION:
- SELF_PROBE_UA_FRAGMENTS — canaries, walkers, JJ's shell — excluded
  from every public number.
- SELF_PROBE_PATHS / SELF_PROBE_PATH_PREFIXES — /health and every
  monitor/canary path (Charlie ruling 2026-09-25) — excluded from every
  public number regardless of UA, stamped is_bot=TRUE at ingest via
  is_self_probe(), and folded into db.BOT_PATH_PATTERNS for the writer.
- KNOWN_BOT_UA_FRAGMENTS — bots that self-declare (googlebot,
  bingbot, chatgpt-user, claudebot, …) or that the is_bot_writer may
  not have caught — excluded from every public number.
- _KNOWN_JUNK_COUNTRIES — T1 (Tor pseudo-country) and any other 2-letter
  codes that geoip resolves to but that don't represent a real
  sovereign — excluded from country counts.

Both weekly_analytics.py and db.py's public-analytics reader functions
import from here. Editing any list is a one-line diff that propagates
to /analytics AND the weekly report AND the standing-orders daily
report.
"""
from __future__ import annotations


SELF_PROBE_UA_FRAGMENTS = (
    "xrpldashboard-",         # every internal canary / walker HTTP client
    "xrpld-anchor-canary",    # anchor canary
    "public-route-canary",    # route-200 canary
    "standing-orders",        # standing-orders morning report
    "betterstack",            # BetterStack Uptime monitors
    "mac_tunnel",             # Mac tunnel health canary
    "dockvault",              # DockVault mirror/monitor canaries
    "route_5xx",              # route_5xx_rate walker
    "openclaw_",              # openclaw_cli_backend_drift
    "JJ-",                    # JJ interactive shell (owner-authenticated)
    "PROOF-",                 # Charlie's proof-of-life curl wrapper
    # ── Charlie ruling 2026-09-23 Wed 07:06 ET: tests that hit prod
    # ── endpoints (via `client.get(...)` in the test suite) pollute
    # ── production analytics + shadow-log rows. Tests already tag
    # ── their UAs with these markers (see
    # ── tests/test_agent_tier_rate_limit.py: `curl/rate-test-*`,
    # ── `GPTBot/rate-test-*`). Exclude those from every public count.
    "rate-test",              # rate-limit boundary tests
    "smoke-test",             # smoke-test writes (shadow-log wiring, etc.)
    "integration-test",       # integration-test scaffolding
)


KNOWN_BOT_UA_FRAGMENTS = (
    # Search / crawl / SEO — declared, sometimes not stamped
    "PetalBot",               # Huawei
    "Bytespider",             # ByteDance
    "Amazonbot",              # Amazon Alexa's crawl
    "SemrushBot",
    "Applebot",
    "AhrefsBot",
    "MJ12bot",
    "DotBot",
    "YandexBot",
    "Baiduspider",
    "Googlebot",              # Google (both the classic crawler AND the mobile one)
    "GoogleOther",            # Google's non-search crawlers
    "Google-Extended",        # Google AI training opt-in
    "Bingbot",                # Microsoft Bing
    # AI-citation crawlers
    "GPTBot",
    "ChatGPT-User",
    "ClaudeBot",
    "Claude-Web",
    "Claude-User",
    "anthropic-ai",
    "PerplexityBot",
    # Headless + scraper frameworks
    "HeadlessChrome",
    "Lightpanda",             # /check.json headless
    "AionBot",                # declared, paces under limiter
    "Playwright",
    "Puppeteer",
    "Selenium",
    "Go-http-client",
    "python-requests",
    "aiohttp",
    "Werkzeug",
    "curl/",
    "Wget",
    "Scrapy",
    "Java/",
    "spider",
    "crawler",
    "/bot",
    "compatible; bot",
    # Non-browser UAs that were being counted as HUMAN (added 2026-10-14).
    # Both are bot-shaped: a bare name/version with no "Mozilla/" prefix,
    # one path each, and no referrer chain.
    "private-asset-ops",      # third-party scraper of /amendments; 99 hits,
                              # 27 distinct visitor hashes, KR only, all 200,
                              # Oct 8-12. Confirmed NOT ours: zero matches in
                              # the repo (tracked + code), the private infra
                              # tree, the workspace, and no launchd job -- run
                              # against a control that finds 8 files for
                              # "public-route-canary". 27 hashes from one
                              # country is not our shape; our own tooling
                              # reports from US-IN or localhost.
    "loadtest",               # our own load testing; 4 visitor hashes, ~139
                              # hits, all on /amendments, Oct 8, no country.
                              # NOTE: matched case-insensitively as a
                              # SUBSTRING, so a hypothetical "DownloadTester"
                              # UA would also match. Judged acceptable -- no
                              # such UA has ever appeared -- but prefer a
                              # longer fragment if one ever does.
    # Added 2026-10-26 (Charlie, from the weekly traffic report's top-bot-
    # names list). Both were ALREADY is_bot=TRUE on every row for the
    # Oct 19-25 window (937 / 842 hits respectively) via the behavioral
    # is_bot_writer classifier -- there was no human-count leak to fix.
    # Adding the UA fragment here is for labeling/reporting consistency
    # going forward: a bot-category breakdown that CASE-matches named UA
    # fragments (not just is_bot=TRUE) can now name these instead of
    # dumping them into an "unlisted/behavioral" bucket.
    "TalarionSearchBot",      # research crawler, self-declares a contact
                              # email in its UA string
    "ibou-search",            # declared SEO/search crawler
    # Added 2026-12-08 (Charlie, from the Dec 2-8 vs Nov 25-Dec 1 traffic
    # report's UNLISTED top-UA table). Same situation as the 2026-10-26 pair
    # above: BOTH were ALREADY is_bot=TRUE on EVERY row all-time, so the
    # human pv/visitors they contribute is 0/0 and there was NO human-count
    # leak to fix. This is a labeling change only -- it stops a UA-fragment
    # CASE breakdown dumping them into the "unlisted/behavioural" remainder.
    # Both self-declare: one carries a contact address, the other a URL.
    "stylecrawl-pilot",       # academic crawler, UA carries a berkeley.edu
                              # contact address. All-time 1,110 hits / 1
                              # visitor hash / 866 distinct paths, single day
                              # 2026-12-07, every row is_bot=TRUE.
    "DataForSeoBot",          # declared commercial SEO crawler, UA carries
                              # its +https:// URL. All-time 8,469 hits / 48
                              # visitor hashes / 1,457 distinct paths,
                              # 2026-07-31 to 2026-12-05, every row
                              # is_bot=TRUE. Matched case-insensitively as a
                              # substring, consistent with the rest of this
                              # tuple.
    # Added 2026-12-27 (Charlie, from the Dec 25-27 vs Dec 23-25 traffic
    # review). READ THIS ONE DIFFERENTLY FROM EVERY ADDITION ABOVE: this is
    # the first entry in this tuple that closes a REAL human-count leak.
    # Every prior addition was labeling-only on rows the behavioural
    # is_bot_writer had already stamped TRUE. SEOkicks was not stamped.
    #
    # Sized read-only all-time via jj_ro, 2026-12-27:
    #   SEOkicks   1,675 rows total -- is_bot=TRUE 90, is_bot IS NULL 1,585
    #              NULL rows by ET day: 2026-12-25 869, 2026-12-26 653,
    #              2026-09-21 63
    #              Inside the human set for Dec 25 08:00 -> Dec 27 08:00 ET:
    #              1,522 pv / 5 visitor hashes / 1,210 distinct paths
    #              Top paths /contact 180, /check 90, then a long
    #              /amendments/<name> tail at ~4 each
    #
    # Those 1,522 pv were 19% of that window's raw human pageview total and
    # had to be subtracted mid-report (7,919 -> 6,388). Unique VISITORS were
    # barely affected (5,217 -> 5,204) because the whole cluster is 5 hashes.
    #
    # Why the writer never caught it: page_view_classification_meta's
    # last_classified_ts was already PAST those rows at sizing time, so this
    # is a genuine classifier gap and not writer lag -- unlike KakaoBot's 19
    # rows in #296 or ExaSearchBot's 6 in #292, which were both lag. The UA
    # contains no "bot"/"crawl" token, which is why neither the behavioural
    # writer nor the not-bot-UA clause excluded it.
    #
    # Forward-only: existing NULL rows stay NULL. The leak closes immediately
    # anyway, because this clause is applied at QUERY time to every human
    # count rather than depending on the stamp.
    "SEOkicks",               # declared SEO crawler, UA carries its
                              # +https://www.seokicks.de/robot.html URL.
                              # Matched case-insensitively as a substring,
                              # consistent with the rest of this tuple.
)


_KNOWN_JUNK_COUNTRIES = frozenset({"T1"})


# ── Self-probe PATHS (Charlie ruling 2026-09-25 18:39 ET) ────────────
# /health and every monitor/canary path are part of the ONE self-probe
# definition, alongside the UA fragments above. Rationale: uptime monitors
# and health checkers that present a browser UA (yesterday: 12 hits from
# 11 distinct visitor hashes, identical Mac-Chrome UA, no referrer, all on
# /health) slip past the UA list and inflate the human count. A hit on a
# monitor path is infrastructure traffic regardless of UA.
#   SELF_PROBE_PATHS          — exact matches (request.path, no query string)
#   SELF_PROBE_PATH_PREFIXES  — prefix matches
# /healthz is already skipped at ingest (app._PAGEVIEW_SKIP_PREFIXES); it is
# listed here so the SQL side agrees with the ingest side if that ever
# changes. Consumers: sql_not_bot_ua_clause + sql_not_self_probe_ua_clause
# (weekly_analytics + every db.py public-analytics reader), is_self_probe()
# (ingest-time stamp in app.py), and db.BOT_PATH_PATTERNS (is_bot_writer).
SELF_PROBE_PATHS = (
    "/health",
    "/healthz",
)
SELF_PROBE_PATH_PREFIXES = (
    "/health/",
    "/healthz/",
    "/api/health",
    "/_status",
    "/ping",
)


def is_self_probe_path(path) -> bool:
    """True when `path` (request.path, no query string) is a monitor/canary
    path per SELF_PROBE_PATHS / SELF_PROBE_PATH_PREFIXES."""
    p = (path or "").split("?", 1)[0]
    if p in SELF_PROBE_PATHS:
        return True
    return any(p.startswith(pre) for pre in SELF_PROBE_PATH_PREFIXES)


def is_self_probe_ua(user_agent) -> bool:
    """True when the UA carries any SELF_PROBE_UA_FRAGMENTS entry
    (case-insensitive substring, mirroring the SQL ILIKE)."""
    ua = (user_agent or "").lower()
    return any(f.lower() in ua for f in SELF_PROBE_UA_FRAGMENTS)


def is_self_probe(user_agent, path) -> bool:
    """THE python-side self-probe predicate: UA fragment OR monitor path.
    Used at ingest (app.py) to stamp is_bot=TRUE on our own traffic the
    moment it lands, so the row never counts as human even before the
    is_bot_writer pass."""
    return is_self_probe_ua(user_agent) or is_self_probe_path(path)


def sql_not_self_probe_path_clause(alias: str = "p") -> str:
    """AND-joined SQL fragment excluding rows on monitor/canary paths.
    No wildcards in the exact list, so no psycopg escaping needed for
    those; prefixes use LIKE with a trailing % — callers that splice into
    cursor.execute(sql, params) pass psycopg_escape via the wrappers."""
    exact = ", ".join(f"'{p}'" for p in SELF_PROBE_PATHS)
    parts = [f"{alias}.path NOT IN ({exact})"]
    parts += [f"{alias}.path NOT LIKE '{pre}%'" for pre in SELF_PROBE_PATH_PREFIXES]
    return " AND ".join(parts)


def _path_clause(alias: str, psycopg_escape: bool) -> str:
    c = sql_not_self_probe_path_clause(alias)
    return c.replace("%", "%%") if psycopg_escape else c


def sql_not_bot_ua_clause(alias: str = "p", psycopg_escape: bool = False) -> str:
    """Return an AND-joined SQL clause that excludes rows whose
    `user_agent` matches any SELF_PROBE_UA_FRAGMENTS or
    KNOWN_BOT_UA_FRAGMENTS entry. Use in WHERE clauses on the
    page_views table.

    Callers must have full control of the alias — DO NOT pass a
    user-supplied string here; the fragments themselves are hard-coded
    and safe.

    `psycopg_escape`: when True, doubles the ILIKE `%` wildcards to
    `%%` so psycopg's parameter-string parser doesn't interpret them
    as placeholders. Set True when this fragment is spliced into a
    query executed with cursor.execute(sql, params). Default False for
    raw-SQL callers (e.g. subprocess psql, or SQL rendered offline)."""
    fragments = SELF_PROBE_UA_FRAGMENTS + KNOWN_BOT_UA_FRAGMENTS
    wc = "%%" if psycopg_escape else "%"
    ua = " AND ".join(
        f"COALESCE({alias}.user_agent, '') NOT ILIKE '{wc}{f}{wc}'"
        for f in fragments
    )
    # 2026-09-25: monitor/canary PATHS are part of the same definition.
    return ua + " AND " + _path_clause(alias, psycopg_escape)


def sql_not_self_probe_ua_clause(alias: str = "p", psycopg_escape: bool = False) -> str:
    """Return an AND-joined SQL clause that excludes rows whose
    `user_agent` matches any SELF_PROBE_UA_FRAGMENTS entry — but NOT
    the declared-bot list.

    Use for kind='all' analytics where we want humans+declared-bots
    combined but not our own canaries/walkers. Charlie ruling
    2026-09-21: /analytics's "countries (all)" must exclude self-probes
    so we don't inflate the count with our own infra.

    Same `psycopg_escape` semantics as sql_not_bot_ua_clause."""
    wc = "%%" if psycopg_escape else "%"
    ua = " AND ".join(
        f"COALESCE({alias}.user_agent, '') NOT ILIKE '{wc}{f}{wc}'"
        for f in SELF_PROBE_UA_FRAGMENTS
    )
    # 2026-09-25: monitor/canary PATHS are part of the same definition.
    return ua + " AND " + _path_clause(alias, psycopg_escape)


def sql_valid_country_clause(alias: str = "p") -> str:
    """Return a SQL fragment that keeps only rows whose `country`
    field is a real ISO-3166-1 alpha-2 code (two uppercase letters,
    not T1)."""
    junk = ", ".join(f"'{c}'" for c in _KNOWN_JUNK_COUNTRIES)
    return (
        f"{alias}.country IS NOT NULL "
        f"AND LENGTH({alias}.country) = 2 "
        f"AND {alias}.country ~ '^[A-Z][A-Z]$' "
        f"AND {alias}.country NOT IN ({junk})"
    )
