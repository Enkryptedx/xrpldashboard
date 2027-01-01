"""Flask app: render live XRPL AMM scan results.

Local dev:    python app.py  (binds 127.0.0.1:5001)
Production:   gunicorn app:app  (PORT from env, set by host)
"""

import hmac
import json
import math
import os
import secrets
import sqlite3
import sys
import threading
import token_label
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, g, jsonify, make_response, redirect, render_template, request, send_from_directory, url_for
from markupsafe import Markup, escape
from flask_limiter import Limiter
from flask_smorest import Api
from werkzeug.middleware.proxy_fix import ProxyFix

# GAP-5 (2026-09-25): the web app no longer imports the scan module's RPC
# client / node / live scan — its last live caller
# (wallet_explainer._build_amm_lookup) reads walker-cached rows. Only the
# pure formatters remain.
from amm_scan_pools import (
    fmt_money,
    fmt_num,
)
from public_analytics_filters import is_self_probe as _is_self_probe
# Poll/auto-refresh detection. Deliberately a SEPARATE module from
# public_analytics_filters: a poll is NOT a bot, and the two must never
# share a code path. See poll_detection.py's HARD RULE.
import poll_detection as _poll
from network_pulse import fetch_pulse_cached
from tx_type_mix import fetch_tx_type_mix, WINDOWS as TX_MIX_WINDOWS, DEFAULT_WINDOW as TX_MIX_DEFAULT_WINDOW
from xrp_price import fetch_xrp_price_cached
# cold_storage / escrow_supply live-fetch functions removed from top-level
# imports 2026-09-03: routes now import fetch_*_from_db() at call site
# instead. The old live-fetch functions still exist in the modules for
# tests / CLI use but are no longer called from any web route.
from total_supply import fetch_total_supply_cached, XRP_DESIGN_SUPPLY_FALLBACK
import amendments_state
from amendments_state import fetch_amendments_state_cached
from regulation_comment_periods import regulation_comment_phrases
import network_state
from network_state import fetch_network_state_cached, build_unl_diff_view
from credentials_state import get_credentials_state
from lending_amendment import fetch_lending_status_cached
from lending_data import CACHE_TTL as LENDING_CACHE_TTL
from lending_data import fetch_lending_data_cached, load_lending_snapshot
from mpt_data import fetch_mpt_data_cached, load_mpt_snapshot, strip_js_undefined
from token_data import fetch_token_data_cached
from wallet_data import fetch_wallet_data_cached
from mcp_server import SERVER_VERSION as MCP_SERVER_VERSION
import geoip_state

try:
    import qrcode
    import qrcode.image.svg as _qr_svg
    from io import BytesIO as _BytesIO

    def _wallet_qr_svg(address: str) -> str:
        buf = _BytesIO()
        qrcode.make(
            f"xrpl:{address}",
            image_factory=_qr_svg.SvgPathImage,
            box_size=4,
            border=2,
        ).save(buf)
        svg = buf.getvalue().decode("utf-8")
        if svg.startswith("<?xml"):
            svg = svg[svg.index("<svg"):]
        return svg
except ImportError:
    def _wallet_qr_svg(address: str) -> str:
        return ""
from i18n import init_i18n
from flask_babel import gettext as babel_gettext
import db
import institutional_treasuries
import og_image
import price_oracle
import shared_tier_verifier  # Part C 2026-09-10: live registry tier resolver
import turnstile_verify  # 2026-09-23: Cloudflare Turnstile for /contact + /institutional
from agent_tier_rate_limit import (
    AUDIT_URL_HEADER_NAME,
    AUDIT_URL_PATH,
    FLEET_BLOCK_RETRY_AFTER_SECONDS,
    agent_tier_limit_rate,
    classify_ai_crawler,
    fleet_signature,
    is_agent_tier_route,
    is_ai_crawler,
)

HERE = os.path.dirname(os.path.abspath(__file__))
SCAN_STATE_PATH = os.path.join(HERE, "amm_scan_state.json")
STREAM_STATE_PATH = os.path.join(HERE, "xrpl_stream_state.json")
STREAM_LOG_PATH = os.path.join(HERE, "xrpl_stream.log")
SCAN_LOG_PATH = os.path.join(HERE, "amm_scan.log")
AMM_INDEX_PATH = os.path.join(HERE, "amm_index.json")
AMM_RANKED_PATH = os.path.join(HERE, "amm_ranked.json")
AMM_RANK_STATE_PATH = os.path.join(HERE, "amm_rank_state.json")
EVENTS_DB_PATH = os.path.join(HERE, "events.db")
VOLUMES_DB_PATH = os.path.join(HERE, "volumes.db")
NAMED_ACCOUNTS_PATH = os.path.join(HERE, "named_accounts.json")
TOKEN_NAMES_PATH = os.path.join(HERE, "token_names.json")
GLOSSARY_PATH = os.path.join(HERE, "glossary.json")
D1_HERO_SNAPSHOT_PATH = os.path.join(HERE, "d1_hero_snapshot.json")
AXELAR_BRIDGE_ISSUER = "rfmS3zqrQrka8wVyhXifEeyTwe8AMz2Yhw"
ISO_CONTINENT_PATH = os.path.join(HERE, "iso_country_to_continent.json")
SNAPSHOT_DIR = os.path.join(HERE, "historical_snapshots")
SIGNED_SNAPSHOTS_DIR = os.path.join(HERE, "signed_snapshots")
SNAPSHOT_PUBKEY_PEM_PATH = os.path.join(HERE, "snapshot_pubkey.pem")
SNAPSHOT_PUBKEY_FP_PATH = os.path.join(HERE, "snapshot_pubkey_fingerprint.txt")

WHALE_XRP_THRESHOLD = 100_000  # editorial display floor (100K).
# Capture is wider — see xrpl_stream.py WHALE_XRP_THRESHOLD_DROPS
# (default 50K). Display filters the wider capture set down to
# the editorial "whale" tier. See 46334fb for the rename + raise.

TAGGED_XRP_FLOOR = 100  # homepage "watchlist activity" visibility floor.
# Named accounts (exchanges, bridges, issuers) trigger the homepage
# Whale-moves card on any token-denominated tx (amount_drops IS NULL —
# IOU/MPT) OR any XRP tx >= 100 XRP. Meaningful-action floor: ~$200-300
# at current mid, one order below the 100K whale display floor and
# three orders above fee-scale dust. Keeps organic watchlist activity
# visible without letting sub-dollar transfers dominate the card.
# Homepage-only tonight; /whales predicate untouched by design (see
# scope guard on the follow-up: extending this to /whales adds rows
# to a page whose stated contract is "payments over 100,000 XRP", so
# it needs its own title/copy update in the same commit).
TAGGED_XRP_FLOOR_DROPS = TAGGED_XRP_FLOOR * 1_000_000

# Canonical production origin. Used for og:url / canonical / sitemap.xml.
# Override with SITE_URL env var if a preview deploy needs a different host.
SITE_URL = os.environ.get("SITE_URL", "https://xrpldashboard.com").rstrip("/")

# Public pages worth surfacing to crawlers. Order = sitemap order.
# Detail pages (/wallet/<addr>, /token/<cur>/<iss>) are excluded — the
# universe of valid addresses is unbounded and we don't want crawlers
# burning quota on every wallet they can guess.
PUBLIC_ROUTES = [
    "/",
    "/whales",
    "/tokens",
    "/pools",
    "/mpts",
    "/nfts",
    "/rlusd",
    "/cold-storage",
    "/price-data",
    "/health",
    "/about",
    "/institutional",
    "/security",
    "/subprocessors",
    "/thisweek",
    "/registry/taxonomy",
    "/changes",
    "/observatory",
]



def _is_valid_utm_value(v):
    """Reject anything outside the Google utm_source convention. Charlie
    ruling 2026-09-20: drop stranger-controlled utm_source BEFORE
    storing. Values that pass this check are HTML-safe by construction
    (no <, >, ", ', &, backslashes, whitespace) — even without Jinja
    escape, they cannot form a tag or an event handler."""
    if not isinstance(v, str):
        return False
    if not v or len(v) > 100:
        return False
    import re as _re
    return bool(_re.match(r"^[A-Za-z0-9._~-]+$", v))


# Running build identity. Render sets RENDER_GIT_COMMIT on every deploy
# (documented default env var). Exposed on /healthz and as X-Commit on every
# response so an outside measurement can prove WHICH version answered,
# instead of assuming a deploy has rolled. "unknown" off-Render.
_GIT_COMMIT = (os.environ.get("RENDER_GIT_COMMIT") or "").strip()[:12] or "unknown"

# Set True in-process by wallet_summary_walker only. Never set from a request.
WALLET_FORCE_RENDER = False


def ttl_cache(seconds=60):
    """Per-process TTL cache for hot helpers that re-fetch identical results
    within seconds. Sized to a single value per arg-tuple — fine for the
    no-arg snapshot loaders below. Race on simultaneous miss is benign:
    one wasted compute, last writer wins, no corruption. Returned values
    are shared by reference, so decorated functions must not return
    objects that callers mutate in place."""
    def decorator(fn):
        store = {}
        def wrapper(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            now = time.time()
            entry = store.get(key)
            if entry is not None and now - entry[1] <= seconds:
                return entry[0]
            value = fn(*args, **kwargs)
            store[key] = (value, now)
            return value
        wrapper.__wrapped__ = fn
        return wrapper
    return decorator


@ttl_cache(seconds=60)
def _cached_token_volume_aggregates(hours_back, limit):
    """db.read_token_volume_aggregates(), cached 60s per (hours_back, limit).
    Data is hourly-bucketed, so a 60s cache is invisible. Callers only
    iterate the rows (grep-verified; the three `rows.append/sort` sites in
    app.py belong to other routes)."""
    return db.read_token_volume_aggregates(hours_back=hours_back, limit=limit)


@ttl_cache(seconds=60)
def _cached_token_volume_bucket_stats():
    """db.read_token_volume_bucket_stats(), cached 60s.

    Server-Timing sub-stage rows.stats was the single largest cost on
    /tokens (1.4-4.0s on the Mac, the ENTIRE rows stage). EXPLAIN on Neon:
    MIN/MAX are index endpoints and free; COUNT(DISTINCT hour_bucket) walks
    all 1.48M index entries with ~780K heap fetches (stale visibility map)
    -- 404 ms execution, 1.2s wall. It yields a number that changes once an
    hour (3873 at the time) and feeds a freshness label. 60s is nothing."""
    return db.read_token_volume_bucket_stats()


@ttl_cache(seconds=60)
def _cached_token_warnings_recent(hours_back, limit):
    """db.read_token_warnings_recent(), cached 60s per (hours_back, limit).
    Sub-stage enrich.warnings, ~370 ms, the only other uncached DB call on
    the route. Hourly-bucketed data."""
    return db.read_token_warnings_recent(hours_back=hours_back, limit=limit)


@ttl_cache(seconds=60)
def _cached_tier_lookup_map():
    """shared_tier_verifier.resolve_all_map(), cached 60s per process.

    2026-10-19: /tokens opened 14 fresh Postgres connections per request --
    pg_connect() is connect-per-call -- and 88% of a 6.5s TTFB was
    connection setup for three slowly-changing maps refetched on every hit.
    Callers never mutate the returned map (grep-verified), so sharing by
    reference is safe. Returns the (map, source) tuple unchanged."""
    return shared_tier_verifier.resolve_all_map()


@ttl_cache(seconds=60)
def _cached_token_prices_map():
    """db.read_token_prices_map(), cached 60s. See _cached_tier_lookup_map."""
    return db.read_token_prices_map()


_token_category_inferred_cache = {"watermark": None, "result": None, "checked_mono": 0.0}
_TOKEN_CATEGORY_INFERRED_PROBE_INTERVAL_S = 60


def _cached_token_category_inferred_map():
    """db.read_token_category_inferred_map(), snapshot-gated.

    2026-10-27 egress audit: this was a plain @ttl_cache(seconds=60) --
    the top row-puller in that day's pg_stat_statements pull (~8,000
    rows/call, ~11 calls/hr), because every gunicorn worker re-pulled the
    FULL token_category_inferred table every 60s on a timer regardless of
    whether any row had actually changed. token_category_inferred has no
    single snapshot_ts column the way amm_ranked_pools does, but every
    row carries fetched_at, so MAX(fetched_at) (one row, cheap) serves the
    same role: probe it at most once every
    _TOKEN_CATEGORY_INFERRED_PROBE_INTERVAL_S seconds, and only pay for
    the full map read when that value changed. Same pattern as
    app.py's _ranked_amm_snapshot() (amm-reads-snapshot-cache-2026-10-27)."""
    c = _token_category_inferred_cache
    now = time.monotonic()
    if (c["result"] is not None
            and now - c["checked_mono"] < _TOKEN_CATEGORY_INFERRED_PROBE_INTERVAL_S):
        return c["result"]
    c["checked_mono"] = now
    try:
        watermark = db.read_token_category_inferred_watermark()
    except Exception:
        watermark = None
    if watermark is not None and watermark == c["watermark"] and c["result"] is not None:
        return c["result"]
    result = db.read_token_category_inferred_map()
    c["watermark"], c["result"] = watermark, result
    return result


@ttl_cache(seconds=60)
def _cached_db_mpt_snapshot():
    """60s cache wrapper around db.read_mpt_snapshot(). The snapshot is
    refreshed daily by the mpt_snapshot worker; rereading the multi-MB
    JSONB blob on every /mpts request was the dominant per-request
    allocation pre-cache."""
    return db.read_mpt_snapshot()


app = Flask(__name__)
# Flask needs a server-side secret for any feature that signs cookies or
# tokens. We don't use sessions today, but setting one defensively keeps
# future use safe. Prefer FLASK_SECRET_KEY from env (stable across deploys);
# fall back to a per-process random so dev/local always has *something*.
app.secret_key = (
    os.environ.get("FLASK_SECRET_KEY") or secrets.token_urlsafe(48)
)
_VISITOR_HASH_KEY = app.secret_key.encode("utf-8")

# Boot-time targeted migration (2026-09-23): add turnstile_verified BOOLEAN
# to contact_inquiries + institutional_inquiries when missing. Idempotent
# `ADD COLUMN IF NOT EXISTS` — metadata-only, no table rewrite. Fail-open
# so a migration hiccup doesn't take the app down; the CONTACT_DIAG line
# `SMTP_DIAG turnstile_migration ERR` gives a paper trail.
try:
    db.ensure_turnstile_verified_column()
    app.logger.warning("SMTP_DIAG turnstile_migration ok")
except Exception as _e:
    app.logger.warning(
        "SMTP_DIAG turnstile_migration ERR exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )

# OOM post-mortem follow-up (Charlie ruling 2026-09-24 15:37 ET):
# self-hosted getrusage sampler, no Render API key. Runs a daemon thread
# that samples RSS every 60s and inserts into memory_samples. The
# standing-orders daily report reads a summary line from the same table.
# Import inside the try/except so a sampler bug can never break app boot.
try:
    import memory_sampler
    memory_sampler.start_background_sampler(process_role="web")
    app.logger.info("memory_sampler: started")
except Exception as _e:
    app.logger.warning(
        "memory_sampler: start failed exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )
try:
    db.ensure_rwa_family_attestation_current()
    app.logger.warning("SMTP_DIAG rwa_family_reconcile ok")
except Exception as _e:
    app.logger.warning(
        "SMTP_DIAG rwa_family_reconcile ERR exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )
try:
    db.ensure_tier_reverify_and_claim_verify_tables()
    app.logger.warning("SMTP_DIAG tier_reverify_and_claim_verify_tables ok")
except Exception as _e:
    app.logger.warning(
        "SMTP_DIAG tier_reverify_and_claim_verify_tables ERR exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )
try:
    db.ensure_token_icon_table()
    app.logger.warning("SMTP_DIAG token_icon_table ok")
except Exception as _e:
    app.logger.warning(
        "SMTP_DIAG token_icon_table ERR exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )

# Boot-time targeted migration (2026-10-14): add page_views.is_poll BOOLEAN
# so auto-refresh/JS-poll requests can be tagged instead of counted as
# pageviews. Nullable, no default -> metadata-only, no table rewrite, and
# pre-existing rows stay NULL because we are NOT rewriting history.
# Same fail-open shape as the migrations above: the app must boot even if
# this DDL fails, and the log line is the paper trail.
try:
    db.ensure_page_views_is_poll_column()
    app.logger.warning("SMTP_DIAG page_views_is_poll ok")
except Exception as _e:
    app.logger.warning(
        "SMTP_DIAG page_views_is_poll ERR exc=%s: %s",
        type(_e).__name__, str(_e)[:200],
    )

# NOTE (2026-12-08): page_views.had_q is deliberately NOT created at boot.
# Charlie's rule, same as #236 and the wallet_summary deploy_sha column: this
# process issues no ALTER TABLE. The column comes only from the owner-applied
# migration in migrations/2026_12_08_page_views_had_q.sql, after a
# schema-only backup of page_views.
#
# db.page_views_has_had_q() is a cached READ-ONLY probe, so the writer
# tolerates the column's absence and starts recording had_q shortly after the
# migration lands -- no restart, no DDL from here. See db.py for the
# re-probe window and the fail-closed reasoning.

# Cloudflare → Render → Flask is a two-proxy chain: Cloudflare puts the
# visitor IP at the head of X-Forwarded-For, Render's edge appends its own
# hop. x_for=2 strips both trusted hops so request.remote_addr is the
# real client IP, not a shared proxy egress (which would collapse every
# visitor into one rate-limit bucket).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=2, x_proto=1)
app.jinja_env.globals.update(fmt_money=fmt_money, fmt_num=fmt_num)


def _unix_utc(ts):
    """Jinja filter: format a unix-seconds timestamp as `YYYY-MM-DD HH:MM UTC`.
    Empty / None / Jinja Undefined → empty string (matches the pre-filter
    template default so a caller that forgets to populate `now` still
    renders the surrounding prose). Non-numeric input that survives the
    int() cast falls back to str(ts) so the template never crashes.
    Added 2026-08-30 to close the raw-unix-in-prose leak on /learn and
    /coverage caught in the site audit."""
    try:
        ts_int = int(ts)
    except Exception:
        # None, Jinja Undefined, empty string, or a non-numeric string all
        # land here and render as empty prose. Broad except because
        # jinja2.Undefined raises UndefinedError (not TypeError) from int().
        return ""
    if ts_int == 0:
        return ""
    return datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


app.jinja_env.filters["unix_utc"] = _unix_utc


# The node is physically in Indianapolis, Indiana. We render every wall-clock
# time in that zone (NOT a fixed -4/-5 offset): the IANA tz database knows that
# America/Indiana/Indianapolis is EDT (UTC-4) through 2026-11-01 02:00 local,
# then falls back to EST (UTC-5). Using the named zone means the DST transition
# is handled by the tz data, never by us.
_NODE_TZ = ZoneInfo("America/Indiana/Indianapolis")

# The price chip's clock (Charlie ruling 2026-12-03). DELIBERATELY NOT
# _NODE_TZ: that one is Indianapolis, the rippled node's own zone, and it
# does not always share Eastern's offset. The chip is read by visitors, so
# it uses Eastern; ZoneInfo handles the DST transition, which a fixed
# -0500/-0400 offset would get wrong twice a year.
_CHIP_TZ = ZoneInfo("America/New_York")


def chip_time_strings(fetched_at):
    """("3:50 PM", "measured 3:50:14 PM ET (20:50:14 UTC)") from fetched_at.

    PURE, and called by the context processor rather than duplicated there,
    so a test locks the real call site instead of a copy of the f-string.

    fetched_at is the moment the price was SAMPLED. Deliberately not now():
    the chip must not claim a freshness it does not have.

    Returns (None, None) for a missing/unusable stamp, so the template's
    existing `{% if %}` keeps the freshness marker off rather than printing
    a half-formed time.
    """
    if not fetched_at:
        return None, None
    try:
        utc = datetime.fromtimestamp(int(fetched_at), timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None, None
    et = utc.astimezone(_CHIP_TZ)
    # %-I is glibc-only, so the 12-hour hour is arithmetic. midnight -> 12.
    h12 = et.hour % 12 or 12
    ampm = "AM" if et.hour < 12 else "PM"
    return (
        f"{h12}:{et:%M} {ampm}",
        f"measured {h12}:{et:%M:%S} {ampm} ET ({utc:%H:%M:%S} UTC)",
    )


def datetime_to_et_first(value):
    """Jinja filter: render an instant Eastern-first with UTC in parentheses,
    converted ON THE SERVER so crawlers and no-JS readers see the real local
    time. Example output: ``Wed 11:30 AM ET (15:30 UTC)``; a sub-hour example
    ``Oct 7, 9:25 PM ET (01:25 UTC)``.

    Accepts a tz-aware datetime, a naive datetime (assumed UTC), or an ISO-8601
    string (``...Z`` or ``+00:00``). The abbreviation (EDT->"ET") comes from
    the America/Indiana/Indianapolis zone at that instant, so a date after the
    Nov 1 2026 fall-back is correctly EST. None / Undefined / unparseable ->
    empty string (render-killer rule: never crash a page on a bad timestamp).
    'ET' is intentionally shown instead of EDT/EST so the public label stays
    stable across the DST switch; the underlying conversion is still DST-correct.
    """
    if value is None:
        return ""
    dt = value
    if isinstance(dt, str):
        s = dt.strip()
        if not s:
            return ""
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if not isinstance(dt, datetime):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    et = dt.astimezone(_NODE_TZ)
    utc = dt.astimezone(timezone.utc)
    # %-I / %-M are platform-glibc-ish; macOS + Linux both accept %-I. Fall back
    # to a manual strip so this never raises on an exotic libc.
    try:
        et_str = et.strftime("%a %b %-d, %-I:%M %p ET")
    except ValueError:
        et_str = et.strftime("%a %b %d, %I:%M %p ET").replace(" 0", " ")
    # ITEM E (Charlie 2026-10-02): when the UTC calendar date differs from the
    # Eastern calendar date (e.g. a late-evening ET time that is already the
    # next day in UTC), show the UTC date too so the parenthetical is
    # unambiguous: "Wed Oct 7, 9:25 PM ET (Oct 8, 01:25 UTC)". Same-date times
    # keep the shorter "(01:25 UTC)" form.
    if et.date() != utc.date():
        try:
            utc_str = utc.strftime("%b %-d, %H:%M UTC")
        except ValueError:
            utc_str = utc.strftime("%b %d, %H:%M UTC").replace(" 0", " ")
    else:
        utc_str = utc.strftime("%H:%M UTC")
    return f"{et_str} ({utc_str})"


app.jinja_env.filters["datetime_to_et_first"] = datetime_to_et_first


def datetime_to_et_first_html(value):
    """HTML variant of datetime_to_et_first (owner ruling 2026-10-03, CHANGE 2).
    Same Eastern-first text, but the UTC parenthetical is wrapped in
    ``<span class="utc-paren">(...)</span>`` so the page can (a) keep the whole
    parenthesis together on a narrow phone via ``white-space: nowrap`` — it may
    drop to the next line but never gets cut off or split — and (b) render the
    UTC part slightly lighter/smaller than the Eastern time. Returns Markup so
    the span is not escaped; the Eastern text itself is still escaped. Empty
    string stays empty (and safe).
    """
    plain = datetime_to_et_first(value)
    if not plain:
        return Markup("")
    # Split on the first ' (' so only the trailing UTC parenthetical is wrapped.
    idx = plain.rfind(" (")
    if idx == -1 or not plain.endswith(")"):
        return Markup(escape(plain))
    et_part = plain[:idx]
    paren = plain[idx + 1:]  # includes the leading '(' and trailing ')'
    return Markup(
        f'{escape(et_part)} <span class="utc-paren">{escape(paren)}</span>'
    )


app.jinja_env.filters["datetime_to_et_first_html"] = datetime_to_et_first_html


def countdown_to(value, now=None):
    """Jinja filter: server-render the initial d/h/m/s countdown to an instant
    so people with JavaScript off, and crawlers, see a real countdown in the
    right place (owner ruling 2026-10-03). The browser script takes over the
    same element and ticks it every second, correcting a stale server value.

    Output matches the script's live format exactly, e.g. ``5d 09h 12m 00s``
    (days only shown when > 0; hours/minutes/seconds always two digits). When
    the instant is already in the past, returns ``past`` so the script's
    'past, awaiting next-ledger activation' state is consistent. Bad / missing
    input -> empty string (never crash a page on a bad timestamp).
    """
    if value is None:
        return ""
    dt = value
    if isinstance(dt, str):
        s = dt.strip()
        if not s:
            return ""
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if not isinstance(dt, datetime):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    _now = now or datetime.now(timezone.utc)
    if _now.tzinfo is None:
        _now = _now.replace(tzinfo=timezone.utc)
    diff = int((dt - _now).total_seconds())
    if diff <= 0:
        return "past"
    days, rem = divmod(diff, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    parts.append(f"{hrs:02d}h")
    parts.append(f"{mins:02d}m")
    parts.append(f"{secs:02d}s")
    return " ".join(parts)


app.jinja_env.filters["countdown_to"] = countdown_to


def _entity_encode(text):
    """Render a string as HTML numeric character entities. Every char becomes
    &#N; where N is its Unicode codepoint. Browsers decode entities natively,
    so the visible text is identical to the source string. Naive regex-based
    email scrapers that look for `[\\w.-]+@[\\w.-]+` in raw HTML miss it —
    they don't decode entities before pattern-matching. Intended use:
    obfuscate exposed email addresses in prose to break the harvesting tier
    of email-scraper bots. Not defense against sophisticated scrapers that
    parse HTML entities; those are a different threat model. Marked Markup
    so Jinja does not re-escape the ampersands."""
    from markupsafe import Markup
    if text is None:
        return Markup("")
    return Markup("".join(f"&#{ord(c)};" for c in str(text)))


app.jinja_env.filters["entity_encode"] = _entity_encode

# Wire Flask-Babel: cookie-based locale, /lang/<code> switcher, template
# helpers (language_list, current_locale, is_rtl). Strings still need _()
# wrapping per-template — this just makes the machinery available.
init_i18n(app)

# In-memory limiter — Render free tier is single-process / single-replica,
# so memory storage is correct. Counts reset on deploy (intentional: we're
# stopping curl loops, not enforcing daily quotas). If we ever scale to
# multiple replicas, swap storage_uri to Redis or a Neon-backed store.
# No global default — limits are applied explicitly per-route so health
# checks and HTML pages stay unthrottled.
def _client_ip_key():
    """Rate-limit key: prefer Cloudflare's CF-Connecting-IP (authoritative
    client IP, set by CF and not client-modifiable), fall back to
    request.remote_addr (ProxyFix-resolved). Defense in depth — even if
    the X-Forwarded-For chain changes shape, the per-IP bucket stays correct."""
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    return request.remote_addr or "anonymous"


def _client_ip():
    """Analytics client IP: prefer Cloudflare's CF-Connecting-IP (authoritative,
    not client-modifiable), fall back to ProxyFix-resolved request.remote_addr.
    Defense in depth — if the X-Forwarded-For hop count ever changes (Render
    infra shift, added edge), per-visitor dispersion stays correct instead of
    silently collapsing to a Cloudflare egress pool. Returns "" (not "anonymous")
    so downstream _visitor_hash / _ip_day_hash keep their empty-IP semantics."""
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    return request.remote_addr or ""


limiter = Limiter(
    app=app,
    key_func=_client_ip_key,
    storage_uri="memory://",
)


@app.context_processor
def inject_site_url():
    """Make {{ site_url }} available to every template, primarily for the
    shared _head_meta.html partial that builds canonical / og:url."""
    return {"site_url": SITE_URL}


# Manually curated — bump on every /regulation copy update. The page's
# freshness chip AND the homepage banner both read this via the
# inject_regulation_freshness context processor. Codified in CLAIMS.yaml
# claim regulation_freshness_chip.
LAST_VERIFIED_REGULATION = "2026-12-08"

# /regulation corrections. A DATED list: each entry renders on the page for
# REGULATION_CORRECTION_WINDOW_DAYS after its own date and then drops off by
# itself. The permanent record lives in git history, not on the page.
#
# Charlie ruling 2026-12-08: the previous single hard-coded correction block
# was 113 days old and still displayed, which reads as a current erratum. A
# window means nobody has to remember to remove one. The heading is hidden
# entirely when the visible list is empty (see templates/regulation.html).
# The filtering now lives in page_corrections so EVERY page shares one rule
# instead of a per-page copy (Charlie 2026-12-10). Imported beside its use
# rather than at the top of this 14k-line module.
from page_corrections import visible_note_text  # noqa: E402

# DELIBERATELY A LITERAL 7, not an alias for page_corrections.
# CORRECTION_WINDOW_DAYS. tests/test_regulation_audit_cleanup.py reads this
# value by AST-extracting ONLY these two assignments plus the helper below
# and exec'ing them in a bare namespace (it refuses to `import app`, which
# makes live RPC calls). An imported name is unresolvable in that subset, so
# aliasing turned four passing guards into NameErrors. The literal keeps that
# audit working and readable from source; drift against the shared constant is
# caught by test_page_corrections.py::
# test_regulation_window_matches_the_shared_constant instead.
REGULATION_CORRECTION_WINDOW_DAYS = 7
REGULATION_CORRECTIONS = [
    {
        "date": "2026-12-08",
        "text": (
            "Re-audited the page against the Senate-reported bill text "
            "(BILLS-119hr3633rs). Four corrections: the bill "
            "restricts central bank digital currency rather than leaving it "
            "to separate bills; the SEC's 270-day rulemaking deadline for "
            "blockchains that fail to mature and the provisional-registration "
            "path exist only in the superseded House text, not the reported "
            "Senate text; the reported text's short title drops \u201cof "
            "2025\u201d; and claims carrying no citation have been removed."
        ),
    },
]


def _visible_regulation_corrections(today=None):
    """Corrections whose date is within the display window.

    Thin wrapper over the shared site-wide helper, kept as a name because the
    /regulation route and its tests call it. Behaviour is unchanged: future
    entries withheld, malformed dates skipped rather than raising.

    The import is FUNCTION-LOCAL on purpose: the audit test exec's this
    function body out of a bare AST subset of app.py, where a module-level
    import is not in scope. Importing at call time resolves normally there
    and keeps that guard passing without editing it.
    """
    from page_corrections import visible_corrections
    return visible_corrections(REGULATION_CORRECTIONS, today,
                               REGULATION_CORRECTION_WINDOW_DAYS)

# /pools + homepage TVL correction (2027-01-01). Same dated-window mechanism
# as REGULATION_CORRECTIONS: each entry renders for its window after its own
# date and then drops off by itself, so nobody has to remember to remove it.
# The PERMANENT record is the corrections section on /methodology and the
# errata on /snapshots -- those are static and are NOT windowed.
#
# Charlie's wording, VERBATIM 2027-01-01. Do not paraphrase, re-wrap for
# tone, or "improve" it. tests/test_tvl_correction_note.py asserts the
# rendered string equals this text exactly, so an edit here fails CI rather
# than quietly changing what readers are told.
POOLS_CORRECTION_WINDOW_DAYS = 7
POOLS_CORRECTIONS = [
    {
        "date": "2027-01-01",
        "text": (
            "We found an issue that has existed since our first signed "
            "record. Pool values (TVL) were calculated with a fixed XRP "
            "price of $1.44 in place of the live price, which overstated "
            "them from May 14, 2026 through Jan 1, 2027. We can't change "
            "the signed records, and we wouldn't. We can only correct the "
            "issue and move forward. Pool values are now priced live, "
            "starting Jan 1, 2027."
        ),
        # Homepage sits next to the TVL figure and links to the full note.
        "short": "Correction to pool values before Jan 1, 2027",
    },
]


def _visible_pools_corrections(today=None):
    """POOLS_CORRECTIONS entries still inside their display window.

    Function-local import for the same reason as the /regulation helper.
    """
    from page_corrections import visible_corrections
    return visible_corrections(POOLS_CORRECTIONS, today,
                               POOLS_CORRECTION_WINDOW_DAYS)

# CLARITY Act cloture vote — Senate-scheduled date. Rendered on
# /regulation and computed to derive its day-of-week rather than
# typed (Charlie ruling 2026-09-14 after "Monday" survived on the
# page for Tuesday 2026-09-15). Primary source: Senate Press
# Gallery + Congress.gov actions list. Bump only if the Senate
# reschedules.
CLARITY_CLOTURE_DATE = "2026-09-15"
CLARITY_CLOTURE_TIME_ET = "2:15 PM ET"
CLARITY_CLOTURE_TIME_UTC = "18:15 UTC"

# CLARITY-window homepage banner self-expires on this date (Senate
# recess-return day). After this, the strip disappears from any page
# that reads regulation_banner_live even if no one pulls it manually.
# Manual pull earlier is still preferred if the bill's status resolves
# before recess ends — the guard is defense-in-depth, not the plan.
REGULATION_BANNER_EXPIRES = "2026-09-14"

# Single source of truth for the agent-tier discovery layer freshness
# stamp. Read by three surfaces that must move together: _LLMS_TXT
# (served at /llms.txt), _AGENTS_JSON (served at /.well-known/agents.json),
# and templates/methodology.html §"For AI agents". Bump on every
# agent-tier surface change; three surfaces refresh from one edit.
# Codified in CLAIMS.yaml (agents_json_status_booleans,
# methodology_for_ai_agents_envelope_matches_agents_json siblings).
LAST_VERIFIED_AGENT_TIER_METHODOLOGY = "2026-09-26"  # Re-verified 2026-09-26 — (a) /check.json responses carry the full `proof.check_v09_signature` block with Ed25519 sig, canonical_hash, domain_separator, signer fingerprint (live-tested 2026-09-22); llms.txt + agents.json match. (b) Live-feed sovereignty — CURRENT TRUTH (Option B Milestone 2 deployed log-only 2026-09-26 11:36:48Z, template swap 8e087dc): /pools, /tokens, /whales, /wallet subscribe to the own-node relay wss.xrpldashboard.com named feeds (amm_transactions / token_top100_transactions + amm_transactions / whale_transactions / wallet_transactions); Playwright on prod showed all four on wss.xrpldashboard.com with zero browser_wss fallback rows since the deploy. wss://xrplcluster.com is fallback only (after repeated relay connections fail to prove live; logged in walker_node_fallback). Copy on /about, /methodology, agents.json states this as current truth with no "sovereign since" date (Charlie microcopy ruling 2026-09-26). (c) Verified-tokens manifest 71 rows incl. the full 49 verified-issuer list; RLUSD row-level citation aligned with the row's own ripple.com two-way TOML proof (regression at tests/test_verified_row_no_negation.py).


@app.context_processor
def inject_regulation_freshness():
    """Expose the /regulation last-verified date + a banner-live flag
    to every template — so the homepage strip can show the same date
    the /regulation page shows, without hard-coding it in a second
    place (would violate the regulation_freshness_chip CLAIMS entry)."""
    try:
        expiry = datetime.strptime(REGULATION_BANNER_EXPIRES, "%Y-%m-%d").date()
        banner_live = date.today() <= expiry
    except Exception:
        banner_live = False
    return {
        "regulation_last_verified": LAST_VERIFIED_REGULATION,
        "regulation_banner_live": banner_live,
    }


@app.context_processor
def inject_agent_tier_freshness():
    """Expose LAST_VERIFIED_AGENT_TIER_METHODOLOGY to every template
    so the /methodology "For AI agents" section reads the same date
    that llms.txt and agents.json read. Single source of truth per
    the Day 1 commit-D constraint — bump the constant, three surfaces
    refresh from one edit."""
    return {
        "agent_tier_methodology_last_verified": LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
    }


# ─────────────────────────────────────────────────────────────────────
# Agent Tier — OpenAPI decoration (Day 5, 2026-07-31)
#
# flask-smorest wires /openapi.json + Swagger UI at /docs. The spec
# documents the LIVE free surface only: the discovery and well-known
# endpoints that already exist on main, plus a documented pointer to
# the 15 MCP tools (envelope schema is the standard response wrapper
# every future JSON payload will carry — MCP tools today, HTTP
# read-only API when it lands).
#
# Fences (per Day 5 commit contract):
#   • Zero payment surface — no endpoints touch money, keys, or gating.
#   • Zero new HTTP routes — this is decoration of what already ships.
#   • parked/api-v1-scaffold stays parked; unpark-time rebase carries
#     these schemas forward. See MEMORY.md for the drift note.
#   • Error handlers untouched — smorest Api is used only to serve
#     /openapi.json + /docs and to register spec metadata; the
#     existing @app.errorhandler(404)/(500) HTML handlers stay dominant
#     because no smorest Blueprint is registered here.
#
# Freshness contract: LAST_VERIFIED_AGENT_TIER_METHODOLOGY governs
# this surface too — bump it whenever the OpenAPI spec changes shape.
# ─────────────────────────────────────────────────────────────────────

# Static MCP tool inventory — mirrors mcp_server._register_tools() and
# the tool_* function names in mcp_tools_*.py. Kept as data (not a live
# import) so the Flask app doesn't drag the FastMCP dependency in at
# web-app startup. Test tests/test_openapi.py::test_mcp_inventory_count
# holds this list in sync with the actual registered-tool count.
AGENT_TIER_MCP_INVENTORY = [
    {"name": "get_ledger_stats",      "source": "local_rippled",             "freshness": "≤ 5min",         "batch": "ledger-primitives"},
    {"name": "get_amendment_status",  "source": "local_rippled",             "freshness": "≤ 30min",        "batch": "ledger-primitives"},
    {"name": "get_unl_status",        "source": "local_rippled",             "freshness": "≤ 30min",        "batch": "ledger-primitives"},
    {"name": "get_whale_events",      "source": "local_rippled_stream_capture", "freshness": "≤ 5min",      "batch": "value-flows"},
    {"name": "get_whale_watchlist",   "source": "local_rippled_stream_capture", "freshness": "≤ 5min",      "batch": "value-flows"},
    {"name": "get_rlusd_supply",      "source": "neon_postgres",             "freshness": "≤ 5min",         "batch": "value-flows"},
    {"name": "get_rlusd_flow_24h",    "source": "neon_postgres",             "freshness": "finalized_only", "batch": "value-flows"},
    {"name": "get_amm_pool",          "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_amm_top_by_tvl",    "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_token_attestation", "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_rwa_families",      "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_rwa_pools",         "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_mpt_snapshot",      "source": "neon_postgres",             "freshness": "daily",          "batch": "amm-tokens"},
    {"name": "get_signed_snapshot",   "source": "signed_snapshot_walker",     "freshness": "daily",          "batch": "signed-snapshot"},
    {"name": "verify_snapshot_signature", "source": "signed_snapshot.verify_envelope+pinned_pubkey", "freshness": "≤ 5min", "batch": "signed-snapshot"},
    {"name": "get_tokens",            "source": "token_category_current+token_facts", "freshness": "≤ 30min", "batch": "broad-surfaces"},
    {"name": "get_whales",            "source": "whales_summary",             "freshness": "≤ 5min",         "batch": "broad-surfaces"},
    {"name": "get_pools",             "source": "rank_amms_walker+amm_tvl_recorder", "freshness": "≤ 30min", "batch": "broad-surfaces"},
    {"name": "get_amendments",        "source": "amendments_state+amendments_network_votes", "freshness": "daily", "batch": "broad-surfaces"},
]


def _build_enriched_mcp_inventory():
    """Enrich AGENT_TIER_MCP_INVENTORY with FastMCP-derived `inputSchema`
    and `description` for each tool. Cross-references the static
    inventory rows (source / freshness / batch — properties FastMCP does
    not know about) with live tool metadata FastMCP derives from Python
    signatures and docstrings, so the OpenAPI spec surfaces one row per
    tool with both proof-envelope framing AND callable-shape schema.

    Cross-import happened cleanly on 2026-08-28 in the same venv the web
    app runs in (mcp_server already imported at line 48; tool modules
    are deferred-loaded inside _register_tools so bare import stays
    cheap). Extraction here calls _register_tools on a bare FastMCP
    probe and takes ~1s at module load — paid once, cached in module
    scope.

    Falls back to the sparse AGENT_TIER_MCP_INVENTORY on any failure
    (import fight, FastMCP shape change, tool module drift). Logs the
    failure so /openapi.json still ships rather than 500ing at boot,
    and the drift-guard tests in test_openapi.py catch the missing
    schemas on the next CI run.
    """
    try:
        import asyncio
        from mcp.server.fastmcp import FastMCP
        import mcp_server as _mcp_server_mod

        _probe = FastMCP("_openapi_inventory_probe")
        _mcp_server_mod._register_tools(_probe)
        _live = asyncio.run(_probe.list_tools())
        _live_by_name = {t.name: t for t in _live}

        _enriched = []
        for stub in AGENT_TIER_MCP_INVENTORY:
            tool = _live_by_name.get(stub["name"])
            if tool is None:
                _enriched.append(dict(stub))
                continue
            _enriched.append({
                **stub,
                "description": " ".join((tool.description or "").split()),
                "inputSchema": tool.inputSchema or {
                    "type": "object", "properties": {},
                },
            })
        return _enriched
    except Exception as _e:  # noqa: BLE001 — boot-time defense in depth
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "MCP inventory enrichment failed; falling back to sparse "
            "AGENT_TIER_MCP_INVENTORY. Error: %s: %s",
            type(_e).__name__, _e,
        )
        return list(AGENT_TIER_MCP_INVENTORY)


AGENT_TIER_MCP_INVENTORY_ENRICHED = _build_enriched_mcp_inventory()

# Tools whose `freshness` must be resolved from the DATA at request time
# rather than asserted as a cadence literal.
#
# 2026-11-28: get_tokens advertised "<= 30min" while token_facts had not
# been written since 2026-09-07 -- every one of its 16,742 rows carries one
# microsecond-identical bulk-load timestamp, and no inserter exists in the
# repo. The claim was wrong by 82 days.
#
# It cannot be fixed by editing the literal: AGENT_TIER_MCP_INVENTORY is a
# static list and the enricher above runs ONCE at module load ("paid once,
# cached in module scope"), so any date baked in there freezes at boot.
# Hence resolution here, per request, from max(observed_at) -- which also
# means the value corrects itself the day a writer lands, with no flag to
# remember to flip.
_LIVE_FRESHNESS_RESOLVERS = {
    "get_tokens": lambda: __import__("token_facts_asof").freshness_label(),
}


def _inventory_with_live_freshness():
    """The enriched inventory with data-derived `freshness` where known.

    Copies the rows it changes so the module-level list stays pristine --
    mutating it would make the first request's answer permanent, which is
    the exact bug being fixed.
    """
    out = []
    for row in AGENT_TIER_MCP_INVENTORY_ENRICHED:
        resolver = _LIVE_FRESHNESS_RESOLVERS.get((row or {}).get("name"))
        if resolver is None:
            out.append(row)
            continue
        try:
            row = {**row, "freshness": resolver()}
        except Exception:
            # Keep the static row rather than 500 the spec endpoint.
            app.logger.exception("live freshness resolve failed")
        out.append(row)
    return out


app.config["API_TITLE"] = "xrpldashboard — Agent Tier (read-only)"
app.config["API_VERSION"] = "v1"
app.config["OPENAPI_VERSION"] = "3.0.3"
app.config["OPENAPI_URL_PREFIX"] = "/"
app.config["OPENAPI_JSON_PATH"] = "openapi.json"
app.config["OPENAPI_SWAGGER_UI_PATH"] = "docs"
app.config["OPENAPI_SWAGGER_UI_URL"] = "https://cdn.jsdelivr.net/npm/swagger-ui-dist/"
# Keep smorest's ETag machinery off — we don't use it and it'd add a
# response-header surface we haven't audited.
app.config["API_ETAG_DISABLED"] = True

# API_SPEC_OPTIONS is passed through to apispec.APISpec as **kwargs.
# Info fields, externalDocs, servers, and tags live here because
# apispec builds the info block at construction time, not by
# post-hoc mutation. Schema components and path items DO get added
# post-hoc via api.spec.components.schema()/api.spec.path().
app.config["API_SPEC_OPTIONS"] = {
    "info": {
        "description": (
            "Machine-readable index of xrpldashboard's LIVE read-only "
            "surface. Every endpoint listed here is publicly served "
            "today; every response either is or will be wrapped in the "
            "ProofAnnotationEnvelope schema (MCP tools today; HTTP "
            "read-only API when it lands). Free for humans and "
            "identified agents at reasonable volume — no accounts, no "
            "API keys, no payment rails. See /methodology#for-ai-agents "
            "for the full contract, and docs/AGENT_TIER_DESIGN.md in "
            "the source repo for the design behind this surface. "
            "Independent project — not affiliated with Ripple, the XRP "
            "Ledger Foundation, any exchange, or with xrpdashboard.com "
            "(note: missing 'L' — that's a separate XRP portfolio product)."
        ),
        "contact": {
            "name": "xrpldashboard",
            "url": f"{SITE_URL}/contact",
            "email": "contact@xrpldashboard.com",
        },
        "license": {
            "name": "MIT (source); data derived from public XRPL and Ethereum ledgers",
            "url": "https://github.com/Enkryptedx/xrpldashboard/blob/main/LICENSE",
        },
        "x-agent-tier-freshness": {
            "last_verified": LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
            "source_of_truth": "app.py:LAST_VERIFIED_AGENT_TIER_METHODOLOGY",
            "note": (
                "Bump the constant whenever the OpenAPI spec, llms.txt, "
                "or agents.json shape changes. Three surfaces refresh "
                "from one edit."
            ),
        },
        "x-mcp-tools": {
            "server_name": "xrpldashboard-mcp",
            "server_version": MCP_SERVER_VERSION,
            "protocol": "MCP (Model Context Protocol) — stdio + streamable HTTP",
            "documentation": f"{SITE_URL}/methodology#for-ai-agents",
            "design_doc": (
                "https://github.com/Enkryptedx/xrpldashboard/blob/main/"
                "docs/AGENT_TIER_DESIGN.md"
            ),
            "envelope_schema_ref": "#/components/schemas/ProofAnnotationEnvelope",
            "tool_count": len(AGENT_TIER_MCP_INVENTORY_ENRICHED),
            "tools": _inventory_with_live_freshness(),
            "status": (
                "Public beta, no end date set, at https://mcp.xrpldashboard.com/mcp "
                "— server publicly reachable (streamable "
                "HTTP, MCP protocol 2025-06-18, 19 read-only tools, no "
                "auth, 600 tool calls/hour/session enforced). Backed by "
                "our own xrpld node. Listed in the Anthropic MCP "
                "Registry (server id com.xrpldashboard/xrpldashboard-mcp, "
                "DNS-verified namespace, listed 2026-08-05) and Smithery "
                "(listed 2026-08-05). See mcp_server.py + mcp_tools_*.py "
                "in the source repo for implementation."
            ),
        },
    },
    "externalDocs": {
        "description": "Full methodology, per-surface freshness contracts, and the four-layer truth audit design.",
        "url": f"{SITE_URL}/methodology",
    },
    "servers": [
        {"url": SITE_URL, "description": "Production"},
    ],
    "tags": [
        {"name": "discovery", "description": "Discovery-layer surfaces — how agents find this site's machine-readable contracts."},
        {"name": "signed-snapshots", "description": "Tamper-evident daily Ed25519-signed database snapshots. Verify locally against the pinned public key."},
        {"name": "documentation", "description": "OpenAPI JSON and Swagger UI for this spec itself."},
    ],
}

api = Api(app)

# Envelope schema — the standard response wrapper every MCP tool
# returns, and the shape every future HTTP JSON endpoint will follow.
# Sourced from mcp_server.wrap_envelope() and matched by the
# proof-annotation contract in templates/methodology.html.
api.spec.components.schema(
    "ProofAnnotationEnvelope",
    {
        "type": "object",
        "description": (
            "Standard response envelope. Every MCP tool response is "
            "wrapped in this shape via mcp_server.wrap_envelope(). "
            "The `proof` block carries source, freshness, and "
            "cross-check metadata that lets agents verify the payload "
            "against ledger truth without a support ticket."
        ),
        "required": ["data", "proof", "server"],
        "properties": {
            "data": {
                "description": "Tool-specific payload. Shape varies per tool.",
            },
            "proof": {
                "type": "object",
                "required": [
                    "source", "as_of", "freshness_contract",
                    "methodology_url", "cross_check_status", "honest_partial",
                ],
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "Data source identifier.",
                        "examples": ["local_rippled", "neon_postgres", "ethereum_1rpc", "local_rippled_stream_capture"],
                    },
                    "as_of": {
                        "type": "string",
                        "format": "date-time",
                        "description": "ISO 8601 UTC timestamp for when the payload was materialized.",
                    },
                    "freshness_contract": {
                        "type": "string",
                        "enum": ["≤ 5min", "≤ 30min", "daily", "finalized_only"],
                        "description": "The declared freshness bound for this payload. `finalized_only` means the tool refuses to serve partial-day rows (R1/R2 rule).",
                    },
                    "claims_ref": {
                        "type": ["string", "null"],
                        "description": "CLAIMS.yaml claim id where one exists. `null` when the datum isn't a public claim.",
                    },
                    "methodology_url": {
                        "type": "string",
                        "format": "uri",
                        "description": "Deep link to the /methodology section describing this source.",
                    },
                    "cross_check_status": {
                        "type": "string",
                        "enum": ["agree", "disagree", "not_applicable"],
                        "description": "Result of the tool's internal cross-check (where one is defined; `not_applicable` otherwise).",
                    },
                    "honest_partial": {
                        "type": "boolean",
                        "description": "True when the tool served a partial result because a dependency was unavailable. Always accompanied by `scope_note`.",
                    },
                    "scope_note": {
                        "type": ["string", "null"],
                        "description": "Required when honest_partial=True. Names exactly which slice is missing.",
                    },
                },
            },
            "server": {
                "type": "object",
                "required": ["name", "version", "public_key_fingerprint", "docs"],
                "properties": {
                    "name": {"type": "string", "examples": ["xrpldashboard-mcp"]},
                    "version": {"type": "string", "examples": ["1.0.0"]},
                    "public_key_fingerprint": {
                        "type": "string",
                        "description": "SHA-256 fingerprint of the signed-snapshot public key. Pin locally for tamper detection.",
                    },
                    "docs": {"type": "string", "format": "uri"},
                },
            },
        },
    },
)


def _register_agent_tier_openapi_paths(app_ref, spec):
    """Register path items for the LIVE well-known and discovery
    surfaces. These are documented under this OpenAPI spec but served
    by the existing @app.route decorators — smorest is not the router
    here, only the documenter. See fence #3 in the header above.

    Flask-smorest's FlaskPlugin requires a real werkzeug Rule (extracted
    from app.url_map) for every documented path — it inspects the rule
    to infer path parameters and to translate Flask's `<type:name>` to
    OpenAPI's `{name}`. So we resolve each path by matching url_map
    rules, and skip anything that didn't register (defensive — this
    file's routes should always be present, but a missed import
    shouldn't crash startup)."""

    def _text_ok(mime="text/plain"):
        return {
            "200": {
                "description": "OK",
                "content": {mime: {"schema": {"type": "string"}}},
            },
        }

    def _json_ok(schema=None):
        return {
            "200": {
                "description": "OK",
                "content": {
                    "application/json": {
                        "schema": schema or {"type": "object"},
                    },
                },
            },
        }

    def _rule_for(path_pattern):
        """Find the werkzeug Rule whose rule matches the given
        pattern. Returns None if not registered."""
        for r in app_ref.url_map.iter_rules():
            if r.rule == path_pattern:
                return r
        return None

    def _register(path_pattern, operations, parameters=None):
        rule = _rule_for(path_pattern)
        if rule is None:
            return  # defensive; missing routes just skip documentation
        # flask-smorest 0.47.0 FlaskPlugin.rule_to_params does
        # `argument not in rule.defaults`, which raises TypeError when
        # rule.defaults is None (werkzeug's default). Force to empty
        # dict so the plugin can iterate — no routing impact because
        # {} and None both mean "no defaults" for werkzeug matching.
        if rule.defaults is None:
            rule.defaults = {}
        # Path-level `parameters` (OpenAPI convention: shared across all
        # operations under a path). FlaskPlugin.path_helper merges its
        # rule-derived auto-params into whatever we pass here by matching
        # on (name, in) — same-name entries update in place, so our
        # richer schema (e.g. YYYY-MM-DD regex) survives and no duplicate
        # is emitted. Keeping this at path-level is what avoids the
        # Grok-flagged duplicate `parameters` block that appeared when
        # the same param was declared under `get.parameters` instead.
        kwargs = {"rule": rule, "operations": operations}
        if parameters is not None:
            kwargs["parameters"] = list(parameters)
        spec.path(**kwargs)

    _register(
        "/llms.txt",
        {
            "get": {
                "tags": ["discovery"],
                "summary": "llmstxt.org site directory",
                "description": (
                    "Markdown-formatted site directory following the "
                    "llmstxt.org convention. Every URL listed resolves "
                    "to a live public surface."
                ),
                "responses": _text_ok("text/markdown"),
            },
        },
    )
    _register(
        "/.well-known/agents.json",
        {
            "get": {
                "tags": ["discovery"],
                "summary": "Agent-discovery manifest (Wildcard-AI flavor)",
                "description": (
                    "Site identity, rate limits, trust surfaces, and "
                    "the proof-annotation envelope agents should "
                    "expect. Status booleans stay honest — each flips "
                    "to true only after the corresponding surface "
                    "responds."
                ),
                "responses": _json_ok(),
            },
        },
    )
    _register(
        "/.well-known/security.txt",
        {
            "get": {
                "tags": ["discovery"],
                "summary": "Security disclosure contact",
                "description": "RFC 9116 security.txt.",
                "responses": _text_ok(),
            },
        },
    )
    _register(
        "/robots.txt",
        {
            "get": {
                "tags": ["discovery"],
                "summary": "Crawler directives",
                "responses": _text_ok(),
            },
        },
    )
    _register(
        "/sitemap.xml",
        {
            "get": {
                "tags": ["discovery"],
                "summary": "XML sitemap (curated public routes + per-MPT detail pages)",
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {"application/xml": {"schema": {"type": "string"}}},
                    },
                },
            },
        },
    )
    _register(
        "/.well-known/snapshots/chain.json",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Chain-linked list of daily signed snapshots",
                "description": (
                    "Each entry is chain-linked to the previous day, "
                    "giving a tamper-evident audit trail across the "
                    "full snapshot history."
                ),
                "responses": _json_ok(),
            },
        },
    )
    _register(
        "/amendments/<date>.json",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Signed amendment tallies for a specific date (YYYY-MM-DD) — machine twin of /amendments/<date>",
                "description": (
                    "The day's signed leaf (leaf_hash, chain_root, signature, "
                    "audit path, verifier verdict) with its amendments_block "
                    "tallies, plus the day's majority events and roll-call "
                    "counts — the latter two labeled NOT inside the leaf. "
                    "Unsigned/gap days return 200 with a notice and no tallies; "
                    "dates before the first leaf or in the future return 404."
                ),
                "responses": _json_ok(),
            },
        },
        parameters=[{
            "name": "date",
            "in": "path",
            "required": True,
            "schema": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
            "description": "UTC calendar date, YYYY-MM-DD.",
        }],
    )
    _register(
        "/.well-known/snapshots/<date>.json",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Ed25519-signed snapshot for a specific date (YYYY-MM-DD)",
                "responses": _json_ok(),
            },
        },
        parameters=[{
            "name": "date",
            "in": "path",
            "required": True,
            "schema": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
            "description": "UTC calendar date, YYYY-MM-DD.",
        }],
    )
    _register(
        "/.well-known/snapshots/pubkey.pem",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Ed25519 public key for snapshot verification",
                "description": "Pin locally. Verify snapshot signatures against this key.",
                "responses": _text_ok("application/x-pem-file"),
            },
        },
    )
    _register(
        "/.well-known/snapshots/pubkey.json",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Same public key as pubkey.pem in machine-friendly JSON (hex + base64)",
                "description": (
                    "Generic HTTP clients frequently choke on "
                    "application/x-pem-file. This endpoint returns the "
                    "raw 32-byte Ed25519 public key in hex and base64 "
                    "encodings plus the SHA-256 fingerprint, without "
                    "requiring the client to parse PEM."
                ),
                "responses": _json_ok(),
            },
        },
    )
    _register(
        "/.well-known/anchors.json",
        {
            "get": {
                "tags": ["signed-snapshots"],
                "summary": "Machine-readable index of on-ledger XRPL anchor transactions",
                "description": (
                    "For each anchor: number, date, tx hash, ledger "
                    "index, close time, chain_root, decoded memo, "
                    "block-explorer URLs, and a chain.json cross-check "
                    "(roots_match). The Proof Page in machine form."
                ),
                "responses": _json_ok(),
            },
        },
    )
    _register(
        "/check.json",
        {
            "get": {
                "tags": ["read-api"],
                "summary": "Typed triage for XRPL addresses, tokens, URLs, or pasted text",
                "description": (
                    "Live HTTP API surface. `?q=` accepts an XRPL "
                    "r-address, a token identifier (currency+issuer), a "
                    "URL, or free-text. The response `data` field is "
                    "typed by input kind: `wallet`, `token`, `url`, or "
                    "`message`. Each capability entry carries "
                    "`source_label` (the origin RPC / on-ledger object "
                    "the capability was derived from) and `checked_at_utc` "
                    "(ISO timestamp). Full envelope shape (top-level "
                    "`proof` object like MCP tools use) is a build item "
                    "in progress — today's response provides per-field "
                    "provenance instead. "
                    "identified verified-bot rate limit 300/hour."
                ),
                "responses": _json_ok(),
            },
            "post": {
                "tags": ["read-api"],
                "summary": "Same as GET; POST body accepts free-text or JSON with a `q` field",
                "responses": _json_ok(),
            },
        },
        parameters=[{
            "name": "q",
            "in": "query",
            "required": False,
            "schema": {"type": "string"},
            "description": "Input to triage: r-address, currency+issuer, URL, or free text.",
        }],
    )

    # ---- Live JSON read-API surfaces (2026-11-13) --------------------
    # All seven return 200 and carry the same v0.9 signed envelope as
    # /check.json, but NONE were documented: the live spec listed 12
    # paths and not one of these. llms.txt calls openapi.json "an index
    # of the LIVE free surface", so an agent reading the spec concluded
    # they do not exist. Registering truth, not adding a claim.
    _read_api_note = (
        "Returns the v0.9 proof-annotation envelope: a `data` payload plus "
        "`proof.check_v09_signature` (Ed25519 signature, canonical_hash, "
        "domain separator, signer fingerprint, signed_at_utc). Verify "
        "locally against the published receipt key rather than trusting "
        "the response."
    )
    for _p, _summary in (
        ("/tokens.json",
         "Categorized XRPL tokens ranked by on-ledger trade count"),
        ("/whales.json", "Large-transfer feed statistics"),
        ("/pools.json", "AMM pools ranked by total value locked"),
        ("/amendments.json",
         "XRPL amendment status, counts and thresholds"),
        ("/cold-storage/unlocks.json", "Scheduled escrow release data"),
        ("/claims/index.json", "Public claims manifest index"),
        ("/.well-known/verified-tokens.json",
         "Signed verified-token manifest"),
    ):
        _register(
            _p,
            {
                "get": {
                    "tags": ["read-api"],
                    "summary": _summary,
                    "description": _read_api_note,
                    "responses": _json_ok(),
                },
            },
        )



# NOTE: the actual _register_agent_tier_openapi_paths(app, api.spec)
# call happens at the BOTTOM of this module — after all @app.route
# decorators have run — because the FlaskPlugin looks up rules in
# app.url_map, which is only populated as routes are registered.


_SNAPSHOT_FP_CACHE = {"path_mtime": None, "value": None}


# In-process 60s cache for /whales, keyed on the already-normalized
# (tier, filter_type) tuple — a closed 12-bucket address space (3 tiers ×
# 4 filter types incl. empty). Query-string salting can't mint new cache
# entries because unknown values snap to defaults before the key is built;
# scanners CAN'T address anything outside the 12 legit buckets. This is a
# tighter defense than canonical-path keying — the key space is closed.
# Shipped 2026-07-21 in response to observed distributed crawl (944 sources
# hitting /whales at ~1:1 probes/sources ratio). See feedback memories
# defenses_deploy_against_observed_attacks + adversary_behavior_not_
# mission_driver: this is CPU cost defense, not anti-scrape gate.
_WHALES_CACHE_LOCK = threading.Lock()
_WHALES_CACHE = {}  # (tier, filter_type) -> (expiry_ts, body_str, gen_ms)
_WHALES_CACHE_TTL_S = 60
# Charlie ruling 2026-09-21 (Mon PM item 4): /whales cold-cache miss
# on ?tier=1m, ?tier=50k, and ?type=trustset takes 5-19s on Render
# because the SQL aggregate scans events with no matching summary row
# to short-circuit. Interim mitigation: extend the STALE serve
# ceiling so SWR keeps expired-but-cached bodies servable for much
# longer than the 60s TTL. First hit generates the body (5-19s);
# subsequent hits for 30 min serve the cached body instantly and
# rebuild in the background. The proper fix — a walker-written
# summary row (like /nfts) — is filed as follow-up.
_WHALES_CACHE_STALE_CEILING_S = int(os.environ.get(
    "WHALES_CACHE_STALE_CEILING_S", "1800",  # 30 min
))
_WHALES_CACHE_STATS = {
    "hits": 0,
    "misses": 0,
    "blocked": 0,
    "stale_serves": 0,  # SWR: stale body served + async rebuild triggered
    "hits_flushed": 0,
    "misses_flushed": 0,
    "blocked_flushed": 0,
    "last_flush_ts": 0.0,
}
# SWR (stale-while-revalidate): rebuild-in-flight guard per cache key. A stale
# hit serves the expired body immediately and fires ONE background rebuild;
# subsequent stale hits for the same key just serve stale until in_flight
# clears. Prevents a thundering herd from spawning N concurrent rebuilds.
_WHALES_REBUILD_LOCK = threading.Lock()
_WHALES_REBUILD_IN_FLIGHT = set()  # elements: (tier, filter_type) tuples
# Opportunistic hit-path flush interval. Miss-path-only flushing would
# systematically undercount hits on a warm cache day, and worker recycling
# would take unflushed residuals to the grave. Flushing on hit path too
# when it's been >5min bounds the residual undercount at ~5min of hits per
# recycle — honest and small enough that receipts stay decision-grade.
_WHALES_CACHE_FLUSH_INTERVAL_S = 300


def _maybe_flush_whales_receipts(force):
    """Flush accumulated hit/miss deltas to whales_cache_daily.

    force=True: always attempt (used from miss path — a miss just happened,
        so misses_delta is at least 1).
    force=False: only flush if hits_delta > 0 AND >_FLUSH_INTERVAL_S since
        last flush (opportunistic hit-path drain so worker recycles don't
        drop the accumulated hit tally).

    Best-effort; PG hiccup = no-op, deltas stay unflushed and roll into
    the next attempt.
    """
    now = time.time()
    with _WHALES_CACHE_LOCK:
        hits_delta = (
            _WHALES_CACHE_STATS["hits"] - _WHALES_CACHE_STATS["hits_flushed"]
        )
        misses_delta = (
            _WHALES_CACHE_STATS["misses"] - _WHALES_CACHE_STATS["misses_flushed"]
        )
        blocked_delta = (
            _WHALES_CACHE_STATS["blocked"] - _WHALES_CACHE_STATS["blocked_flushed"]
        )
        if hits_delta == 0 and misses_delta == 0 and blocked_delta == 0:
            return
        if not force:
            if hits_delta == 0 and blocked_delta == 0:
                return
            if now - _WHALES_CACHE_STATS["last_flush_ts"] < _WHALES_CACHE_FLUSH_INTERVAL_S:
                return
        _WHALES_CACHE_STATS["hits_flushed"] = _WHALES_CACHE_STATS["hits"]
        _WHALES_CACHE_STATS["misses_flushed"] = _WHALES_CACHE_STATS["misses"]
        _WHALES_CACHE_STATS["blocked_flushed"] = _WHALES_CACHE_STATS["blocked"]
        _WHALES_CACHE_STATS["last_flush_ts"] = now
    try:
        db.write_whales_cache_daily_delta(hits_delta, misses_delta, blocked_delta)
    except Exception:
        pass


# /analytics 60s in-process cache — mirrors the whales pattern above.
# Key space is a single bucket (no query params vary the view), so the dict
# is effectively single-slot; keeping the dict shape matches whales for
# consistency and leaves room if we ever add ?kind=bot as a variant later.
# The view is expensive (28 DB queries incl. 4 all-time scans + 22 through
# the heavy _bot_filter_sql with two IN-subqueries on page_views). One
# origin render per 60s is the goal; delta polling for right-now counts
# goes through the separate /analytics/live endpoint.
_ANALYTICS_CACHE_LOCK = threading.Lock()
_ANALYTICS_CACHE = {}  # "full" -> (expiry_ts, body_str, gen_ms)
_ANALYTICS_CACHE_TTL_S = 300
_ANALYTICS_CACHE_STATS = {
    "hits": 0,
    "misses": 0,
    "stale_serves": 0,  # SWR: stale body served + async rebuild triggered
    "hits_flushed": 0,
    "misses_flushed": 0,
    "last_flush_ts": 0.0,
}
_ANALYTICS_CACHE_FLUSH_INTERVAL_S = 300
# SWR guard — see _WHALES_REBUILD_LOCK. Single-key cache so a plain bool is
# enough; kept in a dict for stable identity across the closure.
_ANALYTICS_REBUILD_LOCK = threading.Lock()
_ANALYTICS_REBUILD_STATE = {"in_flight": False}
# Thread-local flag set by the SWR rebuild + warmer threads before they
# re-invoke the cached view. When True, the view skips the cache-read
# short-circuit and forces a real render — otherwise the background
# rebuild would itself take the stale-serve branch and never repopulate.
_CACHE_REBUILD_LOCAL = threading.local()


def _maybe_flush_analytics_receipts(force):
    """Same shape as _maybe_flush_whales_receipts, separate table
    (analytics_cache_daily). See that docstring for semantics."""
    now = time.time()
    with _ANALYTICS_CACHE_LOCK:
        hits_delta = (
            _ANALYTICS_CACHE_STATS["hits"]
            - _ANALYTICS_CACHE_STATS["hits_flushed"]
        )
        misses_delta = (
            _ANALYTICS_CACHE_STATS["misses"]
            - _ANALYTICS_CACHE_STATS["misses_flushed"]
        )
        if hits_delta == 0 and misses_delta == 0:
            return
        if not force:
            if hits_delta == 0:
                return
            if (
                now - _ANALYTICS_CACHE_STATS["last_flush_ts"]
                < _ANALYTICS_CACHE_FLUSH_INTERVAL_S
            ):
                return
        _ANALYTICS_CACHE_STATS["hits_flushed"] = _ANALYTICS_CACHE_STATS["hits"]
        _ANALYTICS_CACHE_STATS["misses_flushed"] = (
            _ANALYTICS_CACHE_STATS["misses"]
        )
        _ANALYTICS_CACHE_STATS["last_flush_ts"] = now
    try:
        db.write_analytics_cache_daily_delta(hits_delta, misses_delta)
    except Exception:
        pass


def _trigger_analytics_rebuild():
    """SWR: fire a background rebuild of the analytics cache iff no rebuild
    is already in flight. Called from the analytics() view when it detects
    a stale (expired) cache entry — the stale body is served immediately
    and this repopulates the cache asynchronously so the NEXT visitor gets
    a fresh body without paying the render cost themselves.

    The in_flight guard prevents thundering-herd: N concurrent stale hits
    fire ONE rebuild, not N. `finally` clears the flag so a rebuild error
    can't wedge the guard shut.
    """
    with _ANALYTICS_REBUILD_LOCK:
        if _ANALYTICS_REBUILD_STATE["in_flight"]:
            return
        _ANALYTICS_REBUILD_STATE["in_flight"] = True

    def _run():
        try:
            _CACHE_REBUILD_LOCAL.bypass = True
            with app.test_request_context("/analytics"):
                analytics()
        except Exception:
            pass
        finally:
            _CACHE_REBUILD_LOCAL.bypass = False
            with _ANALYTICS_REBUILD_LOCK:
                _ANALYTICS_REBUILD_STATE["in_flight"] = False

    threading.Thread(
        target=_run, daemon=True, name="analytics-swr-rebuild"
    ).start()


def _trigger_whales_rebuild(tier, filter_type):
    """SWR twin of _trigger_analytics_rebuild — see that docstring. Guard
    is per cache key (tier, filter_type) so a stale hit on one tier can't
    block a rebuild on another. filter_type may be '' (default view) — the
    test_request_context omits the query param in that case so the rebuild
    parses to the same normalized key the read path saw."""
    key = (tier, filter_type)
    with _WHALES_REBUILD_LOCK:
        if key in _WHALES_REBUILD_IN_FLIGHT:
            return
        _WHALES_REBUILD_IN_FLIGHT.add(key)

    qs_parts = [f"tier={tier}"]
    if filter_type:
        qs_parts.append(f"type={filter_type}")
    path = "/whales?" + "&".join(qs_parts)

    def _run():
        try:
            _CACHE_REBUILD_LOCAL.bypass = True
            with app.test_request_context(path):
                whales()
        except Exception:
            pass
        finally:
            _CACHE_REBUILD_LOCAL.bypass = False
            with _WHALES_REBUILD_LOCK:
                _WHALES_REBUILD_IN_FLIGHT.discard(key)

    threading.Thread(
        target=_run, daemon=True, name=f"whales-swr-rebuild-{tier}-{filter_type or 'default'}"
    ).start()


def _analytics_warmer_loop():
    """Background daemon: keeps the /analytics cache perpetually warm so
    no human visitor ever hits a cold 28-query render.

    Logic: every 30s check whether the cache entry expires within 30s (or
    is already expired). If so, rebuild by calling analytics() inside a
    test_request_context — that provides the app + request context the
    template render needs. analytics() itself has the cache-miss guard, so
    a concurrent hit from a real visitor while we're rebuilding is safe:
    the first to finish stores, the other returns immediately on the next
    lock check. Rate limiter sees 127.0.0.1 (2 hits/min, far under cap).

    Eliminates the recurring ~seconds-wait the first visitor each 60s
    window previously got — the original /analytics complaint (CF 25s
    timeout under load).
    """
    time.sleep(10)  # let gunicorn worker fully start before first build
    while True:
        try:
            # NOTE: bot-hash tables (page_view_bot_hashes,
            # page_view_scanner_combos) are refreshed exclusively by the
            # scripts/is_bot_writer.py walker on the Mac Mini (launchd, ~5min
            # cadence). The web tier used to call refresh_bot_hash_tables()
            # here every 30s, but that racked up cross-host TRUNCATE
            # contention with the walker and produced the deadlock storm
            # documented in docs/WALKER_WOUNDS_2026-08-22.md. Sole-writer
            # invariant: only is_bot_writer writes those tables. 5-min
            # staleness is negligible against the 7-day scanner window.
            with _ANALYTICS_CACHE_LOCK:
                entry = _ANALYTICS_CACHE.get("full")
                expiry = entry[0] if entry else 0
            if time.time() + 30 >= expiry:
                # Bypass the SWR short-circuit: with stale-while-revalidate
                # in place, the read path would otherwise return the stale
                # body without repopulating.
                _CACHE_REBUILD_LOCAL.bypass = True
                try:
                    with app.test_request_context("/analytics"):
                        analytics()
                finally:
                    _CACHE_REBUILD_LOCAL.bypass = False
        except Exception:
            pass
        time.sleep(30)


# ── Web-tier gate for module-scope background daemons ──────────────────
# Every daemon below this point is started at MODULE SCOPE, so it starts
# on any `import app` -- not only on a gunicorn boot. That is correct for
# the web tier and wrong everywhere else.
#
# Verified 2026-10-29: signed_snapshot.py does `import app as _app`, and
# 16 launchd entrypoints reach app transitively through it, so every Mac
# walker run inherited the web tier's daemons. The burst-cohort scanner's
# own INFO line appears 28,520 times across four walker .err.log files
# (homepage_summary 14,331 / wallet_summary 6,928 / whales_summary 5,614 /
# tokens_summary 1,647), each stamped with this file as its source. In a
# short-lived walker process the `time.sleep(86400)` at the end of the
# scanner loop never executes at all, so nothing ever throttled it: the
# 90-day scan_burst_cohorts ran roughly every 343s instead of once a day.
#
# Detection is positive-only -- gunicorn is present in sys.modules exactly
# when gunicorn imported this module, which a walker never does. The two
# env vars are escape hatches, not the primary mechanism, so a missing
# env var cannot silently strip the web tier of its warmers:
#   XRPLD_WEB_TIER=1      force ON  (a future non-gunicorn web runner)
#   XRPLD_NO_BG_THREADS=1 force OFF (tests, one-off imports) -- wins
_BACKGROUND_THREADS_STARTED = []


def _is_web_tier():
    """True only in the process that serves HTTP. See the note above."""
    if os.environ.get("XRPLD_NO_BG_THREADS") == "1":
        return False
    if os.environ.get("XRPLD_WEB_TIER") == "1":
        return True
    return any(
        m == "gunicorn" or m.startswith("gunicorn.") for m in sys.modules
    )


def _start_background_thread(target, name):
    """Start one module-scope daemon, but only in the web tier.

    Returns True if it started. Every module-scope thread in this file
    MUST go through here -- tests/test_background_thread_gating.py walks
    app.py's AST and fails if a bare module-level threading.Thread(...)
    .start() is reintroduced.

    Both branches log at INFO so the gate's decision is greppable on
    every boot, in Render and in a walker's .err.log alike. Neither
    daemon logged anything at startup before this, so "is the warmer
    actually running on this build?" could only be inferred indirectly
    (from analytics_rollup_cache rows appearing at the hour rollover).
    Grep tokens, deliberately distinct and prefix-stable:
        background_thread_started: <name>
        background_thread_skipped: <name>
    """
    if not _is_web_tier():
        app.logger.info(
            "background_thread_skipped: %s (not web tier)", name
        )
        return False
    threading.Thread(target=target, daemon=True, name=name).start()
    _BACKGROUND_THREADS_STARTED.append(name)
    app.logger.info("background_thread_started: %s", name)
    return True


_start_background_thread(_analytics_warmer_loop, "analytics-warmer")


def _burst_cohort_scanner_loop():
    """Background daemon: runs scan_burst_cohorts() at startup (after a brief
    grace period) and then every 24h. Sets db._burst_cohort_table_ready = True
    on first success so _bot_filter_sql starts including the cohort predicate.
    Receipts: logs reclassified-row count at INFO level for evidence tracking.
    Review trigger: re-audit threshold when daily human traffic exceeds 1,000."""
    time.sleep(15)  # let Neon connection warm before the first scan
    while True:
        try:
            result = db.scan_burst_cohorts(lookback_days=90)
            if "error" not in result:
                app.logger.info(
                    "burst_cohort_scan: cohort_days=%d reclassified_rows=%d "
                    "inserted_or_updated=%d",
                    result.get("total_cohort_days", 0),
                    result.get("reclassified_rows", 0),
                    result.get("inserted", 0),
                )
        except Exception:
            pass
        time.sleep(86400)  # re-scan daily


_start_background_thread(
    _burst_cohort_scanner_loop, "burst-cohort-scanner"
)


@app.context_processor
def inject_snapshot_fingerprint():
    """Expose the Ed25519 signed-snapshot pubkey fingerprint to every
    template, so /about and /methodology can pin it inline without each
    route handler having to read the file. Cached by mtime — re-reads
    only after a fresh keygen rewrites the fingerprint file."""
    try:
        st = os.stat(SNAPSHOT_PUBKEY_FP_PATH)
    except FileNotFoundError:
        return {"snapshot_fingerprint": None}
    if _SNAPSHOT_FP_CACHE["path_mtime"] != st.st_mtime:
        try:
            with open(SNAPSHOT_PUBKEY_FP_PATH) as f:
                _SNAPSHOT_FP_CACHE["value"] = f.read().strip() or None
        except OSError:
            _SNAPSHOT_FP_CACHE["value"] = None
        _SNAPSHOT_FP_CACHE["path_mtime"] = st.st_mtime
    return {"snapshot_fingerprint": _SNAPSHOT_FP_CACHE["value"]}


# Per-page Open Graph card config. Slug -> (title, subtitle, accent_hex).
# Slugs are stable URL fragments served at /og/<slug>.png. Adding a new
# entry here + a path mapping below is all it takes to give a route its
# own social-share preview.
_OG_PAGES = {
    "home":          ("xrpldashboard",         "The XRP Ledger, made legible.",                       "#3ec8e0"),
    "whales":        ("Whale Activity",        "Live large-transfer monitor across the XRP Ledger.",  "#3ec8e0"),
    "pools":         ("AMM Pools",             "Every pool, ranked by depth and 24h volume.",         "#5ee08a"),
    "tokens":        ("Token Trades",          "Live trade tape across the XRP Ledger.",              "#b388f6"),
    "mpts":          ("MPT Registry",          "Every multi-purpose token on XRPL, decoded.",         "#ec4899"),
    "rlusd":         ("RLUSD",                 "Cross-chain treasury data — XRPL + Ethereum.",        "#3b82f6"),
    "lending":       ("XRPL Lending",          "Loan brokers, vaults, and TVL — XLS-66d.",            "#f59e0b"),
    "health":        ("System Health",         "Live operational status of every worker.",            "#10b981"),
    "methodology":   ("How It Works",          "Sources, methods, and freshness windows.",            "#94a3b8"),
    "about":         ("About xrpldashboard",   "What it is and why it exists.",                       "#94a3b8"),
    "institutional": ("For Institutions",      "Custom data feeds and direct access.",                "#fbbf24"),
    "terms":         ("Terms of Service",      "Plain-English terms for using xrpldashboard.",        "#94a3b8"),
    "privacy":       ("Privacy Policy",        "What we collect, what we don't.",                     "#94a3b8"),
    "security":      ("Security",              "How we handle data, harden surfaces, and disclose gaps.", "#10b981"),
    "subprocessors": ("Subprocessors",         "Every vendor that touches data, what they see, where they run.", "#94a3b8"),
}

# Path -> OG slug. Anything not in this map falls through to the generic
# /static/og-image.jpg (so subpages and detail routes still get *an* image,
# just the shared one).
_OG_PATH_SLUG = {
    "/":              "home",
    "/whales":        "whales",
    "/pools":         "pools",
    "/tokens":        "tokens",
    "/mpts":          "mpts",
    "/rlusd":         "rlusd",
    "/lending":       "lending",
    "/health":        "health",
    "/methodology":   "methodology",
    "/about":         "about",
    "/institutional": "institutional",
    "/terms":         "terms",
    "/privacy":       "privacy",
    "/security":      "security",
    "/subprocessors": "subprocessors",
}

# Cache of rendered PNG bytes by slug. The output is deterministic for the
# life of the process (config is static), so a single render-per-slug is all
# we ever need. ~36KB per slug × 13 slugs = ~470KB max footprint.
_OG_CACHE = {}


@app.context_processor
def inject_og_image():
    """Resolve the per-page og:image URL based on request.path.

    Templates pick this up via _head_meta.html. Pages without a config
    entry just see the existing /static/og-image.jpg — so adding a new
    page without an OG slug doesn't break sharing, it just keeps the
    generic card. Detail pages with dynamic slugs (e.g. /wallet/<addr>,
    /token/<cur>/<iss>) also fall through to the generic card on purpose
    — we don't want crawlers minting per-address renders."""
    slug = _OG_PATH_SLUG.get(request.path or "/")
    if slug:
        return {"og_image_url": f"{SITE_URL}/og/{slug}.png"}
    return {"og_image_url": f"{SITE_URL}/static/og-image.jpg"}


@app.route("/og/<slug>.png")
@limiter.limit("120 per minute")
def og_card(slug):
    """Serve the per-page OG image. Cached in-memory after first render.

    Three layers of fallback to /static/og-image.jpg:
      1. Unknown slug
      2. Pillow missing (og_image.render returns None)
      3. Any exception during render
    A failed render is cached as None for the rest of the process lifetime
    too — no point rebuilding a broken image on every social-card fetch."""
    cfg = _OG_PAGES.get(slug)
    if not cfg:
        return redirect("/static/og-image.jpg", code=302)
    if slug in _OG_CACHE:
        cached = _OG_CACHE[slug]
        if cached is None:
            return redirect("/static/og-image.jpg", code=302)
        return Response(cached, mimetype="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})
    try:
        png = og_image.render(*cfg)
    except Exception:
        png = None
    _OG_CACHE[slug] = png
    if not png:
        return redirect("/static/og-image.jpg", code=302)
    return Response(png, mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.context_processor
def inject_xrp_usd():
    """Expose the live XRP/USD anchor (from price_oracle, derived from
    XRPL-native AMMs) to every template — so any page can render a live
    pricing chip without per-route plumbing. Cached ~60s in the oracle."""
    try:
        from price_oracle import (
            xrp_usd, xrp_usd_sources, xrp_usd_fetched_at,
            xrp_usd_check_failed, xrp_usd_hover, xrp_usd_source_line,
            xrp_usd_failure_header,
        )
        # xrp_usd() FIRST -- it populates the cached decision that
        # xrp_usd_hover() reads. Reversing these renders an empty hover on
        # the first request after a cache expiry.
        rate = xrp_usd()
        fetched_at = xrp_usd_fetched_at()
        check_failed = xrp_usd_check_failed()
        # Pre-format "HH:MM" UTC for the chip so the template doesn't
        # need a custom strftime filter (Charlie ruling 2026-09-21 —
        # the chip's freshness marker; a stalled anchor set is visible
        # at a glance).
        fetched_hhmm = None
        if fetched_at:
            fetched_hhmm = time.strftime("%H:%M", time.gmtime(int(fetched_at)))
        # Eastern, 12-hour, no leading zero (Charlie ruling 2026-12-03).
        #
        # Both strings are derived from fetched_at -- the moment the price was
        # SAMPLED -- not from now(), so the chip cannot claim a freshness it
        # does not have. %-I is not portable (glibc-only), so the 12-hour hour
        # is computed arithmetically.
        #
        # The title is composed HERE, not in the template: the chip markup
        # sits between the XRPCHIP markers that app.py regex-replaces in a
        # cached body, and that region must carry no template logic. A
        # server-side string keeps the template to plain substitution.
        fetched_et_hhmm, _measured = chip_time_strings(fetched_at)
        chip_title = xrp_usd_source_line()
        if _measured:
            chip_title = f"{_measured}\n{chip_title}" if chip_title else _measured
        return {
            "live_xrp_usd": rate,
            "live_xrp_usd_sources": xrp_usd_sources(),
            "live_xrp_usd_fetched_at": fetched_at,
            "live_xrp_usd_fetched_hhmm": fetched_hhmm,
            "live_xrp_usd_fetched_et_hhmm": fetched_et_hhmm,
            "live_xrp_usd_chip_title": chip_title,
            "live_xrp_usd_check_failed": check_failed,
            # Visitor copy. The strings live in price_health so the page and
            # the decision cannot drift apart.
            "live_xrp_usd_source_line": xrp_usd_source_line(),
            "live_xrp_usd_failure_header": xrp_usd_failure_header(),
            "live_xrp_usd_hover": xrp_usd_hover(),
        }
    except Exception:
        # FAIL CLOSED, with copy. The old version returned check_failed=False
        # here, which rendered NO chip at all -- a visitor saw an empty space
        # and could not tell the price was withheld rather than simply absent.
        # A context processor that throws would 500 every page, so this path
        # must stay total.
        return {
            "live_xrp_usd": None,
            "live_xrp_usd_sources": [],
            "live_xrp_usd_fetched_at": None,
            "live_xrp_usd_fetched_hhmm": None,
            "live_xrp_usd_fetched_et_hhmm": None,
            "live_xrp_usd_chip_title": "",
            "live_xrp_usd_check_failed": True,
            "live_xrp_usd_source_line": "",
            "live_xrp_usd_failure_header": "XRP price unavailable",
            "live_xrp_usd_hover": (
                "No XRP/USD price could be verified: the price check could "
                "not be run."),
        }


@app.route("/api/walker-node-fallback", methods=["POST"])
@limiter.limit("60 per minute")
def api_walker_node_fallback():
    """Browser-side ping when a page's live WSS stream falls back
    from our node to the public XRPL cluster (Charlie ruling
    2026-09-21 item 1). Fire-and-forget: no body, no return payload.
    Writes one row into `walker_node_fallback` labeled `browser_wss`
    so the fallback rate is visible in the same telemetry as walker
    fallbacks. Query params: source, primary, fallback. Silent
    no-op when PG isn't configured."""
    src = (request.args.get("source") or "browser_wss")[:32]
    prim = (request.args.get("primary") or "")[:64]
    fall = (request.args.get("fallback") or "")[:64]
    reason = f"{src}: {prim} → {fall}"[:200]
    try:
        db.write_walker_node_fallback("browser_wss", reason)
    except Exception:
        pass
    return ("", 204)


@app.context_processor
def inject_token_icon_lookup():
    """Token-icon emblem lookup for /tokens (canvas coin faces) and
    downstream surfaces (/token, warnings feed). Charlie ruling
    2026-09-11 (extended 2026-09-23 17:29 ET to all lanes): coins render
    emblem when we have one; else decoded ticker letters; else '?'.

    Returns a dict `token_icon_lookup` keyed `<currency_hex>::<issuer>`
    pointing at the served-file path. Flagged tokens (ticker_collision
    OR non_standard_code) are excluded at the walker's SQL insert layer,
    so this lookup naturally has no rows for impostors — the letters
    fallback fires + the warning-lane amber ring paints over.

    Empty on Postgres-unreachable envs — the JS side treats an empty
    lookup as 'no emblems available' and falls straight through to
    letters, which is the correct honest-partial behavior."""
    lookup = {}
    if db.pg_available():
        try:
            with db.pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT currency_hex, issuer, stored_path "
                    "FROM token_icon WHERE fetch_status = 'ok'"
                )
                for cx, issuer, stored_path in cur.fetchall():
                    lookup[f"{cx}::{issuer}"] = "/static/" + stored_path
        except Exception:
            lookup = {}
    return {"token_icon_lookup": lookup}


@app.context_processor
def inject_live_stream_wss():
    """Live-stream WebSocket URLs for the browser-side stream widgets on
    /tokens, /whales, /pools, /wallet. Charlie ruling 2026-09-21 (Mon
    PM, item 1): browser live feed should come from OUR node, not
    xrplcluster. Migration in two steps:

    1. **Config plumbing (this commit)**: template context carries a
       primary URL (env `LIVE_STREAM_WSS_PRIMARY`, default
       `wss://xrplcluster.com` so behavior is unchanged until we point
       it) and a fallback URL + label. Templates use these instead of
       hardcoding xrplcluster.
    2. **Server-side WSS relay (owed)**: cloudflared tunnel gains
       `rpc.xrpldashboard.com` hostname → `ws://127.0.0.1:6007` (or a
       Render-side fan-out fed from the Lenovo stream). Once the
       server side lands, flip `LIVE_STREAM_WSS_PRIMARY` to
       `wss://rpc.xrpldashboard.com` in Render env. Clients migrate
       automatically on next page load. Client-side onerror falls
       back to `LIVE_STREAM_WSS_FALLBACK` (xrplcluster) with the
       amber banner state + `/api/walker-node-fallback` telemetry
       ping.
    """
    primary = os.environ.get(
        "LIVE_STREAM_WSS_PRIMARY", "wss://xrplcluster.com",
    )
    fallback = os.environ.get(
        "LIVE_STREAM_WSS_FALLBACK", "wss://xrplcluster.com",
    )

    def _host(url):
        try:
            return url.split("://", 1)[1].split("/", 1)[0]
        except Exception:
            return url

    return {
        "live_stream_wss_primary": primary,
        "live_stream_wss_primary_label": _host(primary),
        "live_stream_wss_fallback": fallback,
        "live_stream_wss_fallback_label": _host(fallback),
        "live_stream_wss_own_node": primary != fallback,
    }


# Allowlist of external origins our pages legitimately load. Keep narrow —
# every entry is a trust decision. jsdelivr serves vendored front-end deps
# (Geist fonts, Lenis, GSAP, CountUp) and is disclosed at /security; the
# self-host plan replaces it with /static/vendor/ (tracked as #93).
# Cloudflare Turnstile (added 2026-09-23): script-src for the widget
# loader (api.js), frame-src for the challenge iframe. Docs:
# https://developers.cloudflare.com/turnstile/get-started/content-security-policy/
_CSP_SCRIPT_SRC = "'self' 'unsafe-inline' https://cdn.jsdelivr.net https://challenges.cloudflare.com"
_CSP_STYLE_SRC = "'self' 'unsafe-inline' https://cdn.jsdelivr.net"
_CSP_FONT_SRC = "'self' https://cdn.jsdelivr.net data:"
_CSP_IMG_SRC = "'self' data:"
_CSP_FRAME_SRC = "https://challenges.cloudflare.com"
def _build_csp_connect_src():
    # Browsers connect to wss://xrplcluster.com by default. s2 and s1
    # are kept in the allowlist as automatic fallbacks so a cluster
    # outage can be mitigated without also pushing a CSP header
    # change. When LIVE_STREAM_WSS_PRIMARY / LIVE_STREAM_WSS_FALLBACK
    # point at our own-node relay (e.g. wss://rpc.xrpldashboard.com),
    # they get added here so live_stream.js can actually open the
    # connection.
    origins = [
        "'self'",
        "wss://xrplcluster.com",
        "wss://s2.ripple.com",
        "wss://s1.ripple.com",
    ]
    for env_key in ("LIVE_STREAM_WSS_PRIMARY", "LIVE_STREAM_WSS_FALLBACK"):
        url = os.environ.get(env_key, "").strip()
        if not url:
            continue
        origin = url.split("/", 3)
        if len(origin) >= 3:
            base = "/".join(origin[:3])
            if base not in origins:
                origins.append(base)
    return " ".join(origins)


_CSP_CONNECT_SRC = _build_csp_connect_src()

_CSP_VALUE = "; ".join([
    "default-src 'self'",
    f"script-src {_CSP_SCRIPT_SRC}",
    f"style-src {_CSP_STYLE_SRC}",
    f"img-src {_CSP_IMG_SRC}",
    f"font-src {_CSP_FONT_SRC}",
    f"connect-src {_CSP_CONNECT_SRC}",
    f"frame-src {_CSP_FRAME_SRC}",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "object-src 'none'",
])

_PERMISSIONS_POLICY_VALUE = ", ".join([
    "camera=()",
    "microphone=()",
    "geolocation=()",
    "payment=()",
    "usb=()",
    "magnetometer=()",
    "gyroscope=()",
    "accelerometer=()",
    "interest-cohort=()",
])


@app.after_request
def apply_security_headers(response):
    """Browser-enforced security headers on every response.

    Also stamps X-Commit (see _GIT_COMMIT) -- 12 chars, no secret, lets a
    curl from outside prove the running build before timing it.

    - X-Content-Type-Options: nosniff
        Stops the browser MIME-sniffing a response away from its declared
        Content-Type. Closes a class of "this image is actually JS" attacks.

    - X-Frame-Options: DENY (+ CSP frame-ancestors 'none')
        Disallows the site being framed. Mitigates clickjacking. We never
        embed our own pages in frames.

    - Referrer-Policy: strict-origin-when-cross-origin
        On same-origin nav, full referrer; cross-origin, origin only.
        Outbound links to XRPSCAN/Bithomp also carry rel="noreferrer".

    - Strict-Transport-Security (HSTS)
        Forces HTTPS for two years on every visitor's browser. Browsers
        ignore HSTS over HTTP, so this header is inert in local dev.

    - Content-Security-Policy
        Allowlists the exact external origins we load (jsdelivr only).
        'unsafe-inline' is required because templates carry large embedded
        <style> and <script> blocks; tightening to nonces is a future move.
        Even with 'unsafe-inline', CSP still blocks loading scripts/styles
        from non-allowlisted origins — i.e. an injected <script src="evil">
        is rejected, which is the highest-impact protection here.

    - Permissions-Policy
        Explicitly disables features we never use (camera, microphone,
        geolocation, payment, USB, motion sensors, FLoC interest-cohort).
        Even if compromised JS asks for them, the browser refuses.

    - Cross-Origin-Opener-Policy: same-origin
        Isolates our browsing context group from cross-origin popups so
        opener.window references can't leak across origins.

    - Cross-Origin-Embedder-Policy: credentialless
        Stricter than the default but more compatible than require-corp —
        cross-origin subresources (XRPSCAN links, xrpl.org docs) load
        without forcing them to send CORP headers, but with credentials
        stripped. Pairs with COOP to enable cross-origin isolation.

    - Cross-Origin-Resource-Policy: same-origin (with discovery-class exception)
        Stops cross-origin pages from embedding our resources as no-cors
        loads. Same-origin is the site-wide default; the agent-tier
        discovery surfaces (llms.txt, agents.json, openapi.json, the
        snapshots family, /docs, robots.txt, security.txt) AND the
        /claims/ family (index.json + every claim URI — citation
        payloads the receipts story rests on) are shared assets by
        design and get CORP: cross-origin plus Access-Control-Allow-
        Origin: * in the branch at the top of this hook so browser-
        side agent tooling can fetch them. Do NOT "fix" the discovery
        exception back to a wall — that premise is stale (the agent
        tier + claims URIs made these surfaces public read-only shared
        assets on purpose).

    - Content-Security-Policy-Report-Only (Trusted Types)
        Report-only enforcement of Trusted Types for sinks like innerHTML.
        Violations log to the browser console without breaking rendering.
        Promote to enforced (drop "-Report-Only") after a week of clean logs.
    """
    # Discovery-class exception (see CORP block in the docstring above).
    # Agent-tier surfaces + the /claims/ family are public read-only
    # shared assets by design; browser-side agent tooling needs to fetch
    # them from other origins. Direct assignment (not setdefault) so we
    # override the same-origin CORP default set below. COOP/COEP
    # untouched — irrelevant to fetch/XHR reads.
    _path = request.path or ""
    if (
        is_agent_tier_route(_path)
        or _path == "/claims/index.json"
        or _path.startswith("/claims/")
    ):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"

    # /analytics — Cache-Control: no-store. The page copy says "live";
    # machines should get live too. Prior state (2026-08-27) was no
    # explicit Cache-Control at all, which let intermediate caches
    # freeze the page for 2+ hours for non-browser fetchers while
    # browsers saw fresh via the WS refresh path. Explicit no-store
    # makes the "live" promise structural — absence-of-posture was
    # the disease; explicit posture is the cure. Origin's own 60s
    # in-process cache (see analytics() docstring) is orthogonal: it
    # smooths render cost under load; no-store only tells clients
    # and CDNs not to cache the response body.
    if _path == "/analytics":
        response.headers["Cache-Control"] = "no-store"

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Referrer-Policy", "strict-origin-when-cross-origin"
    )
    response.headers.setdefault(
        "Strict-Transport-Security",
        "max-age=63072000; includeSubDomains; preload",
    )
    response.headers.setdefault("Content-Security-Policy", _CSP_VALUE)
    response.headers.setdefault(
        "Permissions-Policy", _PERMISSIONS_POLICY_VALUE
    )
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault(
        "Cross-Origin-Embedder-Policy", "credentialless"
    )
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy-Report-Only",
        "require-trusted-types-for 'script'; "
        "trusted-types default 'allow-duplicates'",
    )
    response.headers["X-Commit"] = _GIT_COMMIT
    return response


# Paths excluded from page_view logging — assets, healthchecks, JSON APIs,
# the admin surface itself, and crawler probes. Anything not in this set
# (and returning HTML) gets one row in page_views per hit.
_PAGEVIEW_SKIP_PREFIXES = (
    "/static/",
    "/healthz",
    "/api/",
    "/admin/",
    "/og/",
    # Delta-polling endpoint — fires every 15s from the /analytics JS
    # interval; must not appear in page_views or it inflates RIGHT NOW
    # counts and clogs the Recent Visits feed.
    "/analytics/live",
    # CTA click trackers — logged separately via cta_clicks so they don't
    # double-count in page_views.
    "/click/",
    # Detail pages whose URL contains a user's address/token identifier.
    # The pages are public, but logging the exact address contradicts the
    # "no per-visitor tracking" pledge in /privacy and /about.
    "/wallet/",
    "/token/",
)
_PAGEVIEW_SKIP_EXACT = {
    "/favicon.ico", "/robots.txt", "/sitemap.xml",
    "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
}


def _visitor_hash(ip, ua):
    """Stable per-day fingerprint for unique-visitor counting. HMAC-SHA256
    with the server-side _VISITOR_HASH_KEY (== app.secret_key) so the
    stored hash can't be brute-forced back to an IP even if the DB leaks:
    without the key the IP-space search is meaningless. Truncated to 32
    hex (128 bits) — collision-resistant at our visitor volume, half the
    bytes of a full SHA256. Day-bucketed so one person = one unique per day."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    msg = f"{ip or '?'}|{ua or '?'}|{day}".encode("utf-8", "replace")
    return hmac.new(_VISITOR_HASH_KEY, msg, "sha256").hexdigest()[:32]


def _ip_day_hash(ip):
    """Per-(IP, day) fingerprint used ONLY for bot-burst session linking
    in /analytics. Same key, same truncation as _visitor_hash so the two
    can be compared in the bot-filter session join without leaking either
    back to an IP. Drops UA so a single client cycling through Chrome /
    Firefox / Safari user-agents inside a credential-probe burst collapses
    to one ip_day_hash row, not N."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    msg = f"{ip or '?'}|{day}".encode("utf-8", "replace")
    return hmac.new(_VISITOR_HASH_KEY, msg, "sha256").hexdigest()[:32]


# Internal-traffic exclusion: comma-separated client IPs whose page hits
# are dropped from page_views entirely. Configure via Render env. Empty
# (the default) keeps the prior behaviour — all hits logged. IPs are
# matched against ProxyFix-resolved request.remote_addr (== Cloudflare
# CF-Connecting-IP after the two-hop strip). Travel/mobile networks fall
# outside this set by design — exclusion is "while at the Mac mini's home
# network," not "any device Charlie ever uses."
_ANALYTICS_EXCLUDED_IPS = frozenset(
    ip.strip() for ip in os.environ.get("ANALYTICS_EXCLUDE_IPS", "").split(",")
    if ip.strip()
)


# AI training-only crawlers blocked per three-audience policy (2026-07-21):
# "AI retrieval crawlers (fetch-to-cite): NEVER blocked. AI training-only
# crawlers (bulk-ingest, no citation path): Charlie's discretion, per-crawler,
# documented." Every entry here must be explicitly approved and noted.
# See memory: feedback_three_audience_rule.md.
#
# Charlie ruling 2026-09-22 Tue 22:00 ET: meta-externalagent removed —
# Meta's declared AI crawler DOES surface content into Meta AI answers
# (fetch-to-cite path via Meta AI on Facebook/Instagram/WhatsApp), not
# training-only. Moved to crawler_identity_check with rDNS policy
# .crawl.facebook.com per Meta's crawler documentation. Fleet-blocked
# UAs (unstamped scrapers pretending to be desktop browsers) still 429
# via session_scraper_tracker.
_BLOCKED_UA_FRAGMENTS: tuple[str, ...] = ()


@app.before_request
def _block_ai_crawlers():
    """Fast-path 403 for AI training-only crawlers (no citation path). UA is
    unique enough that a substring match is safe; legitimate browsers and
    retrieval crawlers never include these tokens. Runs before page-view
    logging so denied requests aren't counted."""
    ua = (request.headers.get("User-Agent") or "").lower()
    for fragment in _BLOCKED_UA_FRAGMENTS:
        if fragment in ua:
            return "Forbidden", 403


@app.before_request
def _session_scraper_block():
    """Session-scoped scraper block (Charlie ruling 2026-09-21, item 5).
    In-memory per-worker tracker: one visitor_hash × ≥100 hits × ≤2
    distinct paths within 2h → 429 for 24h. False-positive guard:
    hashes that ever fetched a static asset (CSS/JS/font/image) in
    the window are exempt — real browsers fetch those; scrapers
    typically don't.

    Runs BEFORE `_agent_tier_fleet_block` so a session-tripped hash
    gets 429 even if its UA doesn't match a known fleet signature.
    Runs AFTER `_block_ai_crawlers` so an AI-training UA still 403s
    first.
    """
    try:
        from session_scraper_tracker import tracker
    except Exception:
        return
    ip = _client_ip()
    ua = (request.user_agent.string or "")[:300] or None
    vh = _visitor_hash(ip, ua)
    if tracker.observe(vh, request.path, user_agent=ua or ""):
        return Response(
            "",
            status=429,
            headers={
                "Retry-After": "86400",
                "X-Session-Scraper-Block": "1",
            },
        )


@app.before_request
def _agent_tier_fleet_block():
    """Fleet-block: when the request UA matches a known fleet fingerprint
    (per agent_tier_rate_limit.fleet_signature), return 429 + Retry-After
    regardless of route.

    Was gated on `is_agent_tier_route(request.path)` (Day 6 design) —
    that shape covered llms.txt, agents.json, snapshot well-knowns, and
    /docs but NOT /check. Sun 2026-09-20 morning AionBot before/after
    proved the miss: AionBot targets /check (684 hits over 5 days,
    all 200s) and never touched an agent-tier route. Same class as the
    prior mistake where the /whales inline block existed but the
    agent-tier hook only covered the machine surfaces — the new UA
    slipped through the ungoverned middle.

    Fleet signatures are narrow-positive-match against a known fingerprint,
    so the false-positive risk of firing on humans is minimal. If a
    future signature widens (e.g., a Chrome/142 fingerprint that
    overlaps with a common browser version), the fix is to narrow the
    signature — not to re-gate this hook.

    /whales retains its own inline block by design (older, more specific
    per-route logic). This hook is safe alongside it."""
    label = fleet_signature()
    if label:
        return Response(
            "",
            status=429,
            headers={
                "Retry-After": str(FLEET_BLOCK_RETRY_AFTER_SECONDS),
                "X-Fleet-Signature": label,
            },
        )


@app.before_request
def _crawler_identity_check():
    """Reverse-DNS forgery detection for named crawlers. Charlie ruling
    2026-09-22 Tue after 13 GPTBot-claiming requests probed for /.env
    and secret-config paths yesterday. Real crawlers publish rDNS
    domains; a UA claiming GPTBot from a non-.openai.com PTR is a
    forgery. Ships in log-only mode per the standing
    `request_path_filter_log_only_first` rule — emits
    CRAWLER_FORGERY_SHADOW lines for 24h; flip
    CRAWLER_FORGERY_ENFORCE=1 on Render after review.
    See crawler_identity_check.py for the semantics."""
    try:
        from crawler_identity_check import evaluate_request
        ua = request.user_agent.string if request.user_agent else None
        ip = _client_ip()
        if evaluate_request(ua, ip, path=request.path):
            return Response(
                "",
                status=403,
                headers={"X-Crawler-Identity": "forgery"},
            )
    except Exception:
        # Never let a crawler-identity failure break a request. The
        # shadow log is best-effort; the request continues.
        pass


@app.after_request
def _agent_tier_audit_header(response):
    """Day 6: identified AI-crawler responses on agent-tier routes get
    an X-XRPL-Dashboard-Audit-URL header pointing at /coverage — the
    doc's "warm citations" touch (docs/AGENT_TIER_DESIGN.md §Rate
    limiting + abuse posture). Anonymous responses don't get the
    header (no citation-graph value to expose). Non-agent-tier paths
    unchanged.

    Phase 2 (2026-08-02): piggyback ai_crawler_hits telemetry here.
    Same classification pass covers both surfaces — one call to
    classify_ai_crawler(), header on allowlisted UAs, row written for
    any bot-shaped UA (allowlisted OR UNLISTED). Normal browsers /
    empty UAs get None back and are skipped (that's what page_views
    counts). Failures never break the response."""
    if not is_agent_tier_route(request.path):
        return response
    ua = request.headers.get("User-Agent", "")
    ua_class = classify_ai_crawler(ua)
    if ua_class is None:
        return response
    if ua_class != "UNLISTED":
        response.headers[AUDIT_URL_HEADER_NAME] = f"{SITE_URL}{AUDIT_URL_PATH}"
    try:
        if db.pg_available():
            db.write_ai_crawler_hit(
                ts=int(time.time()),
                ua_class=ua_class,
                path=(request.path or "/")[:300],
                status=int(response.status_code),
            )
    except Exception:
        pass
    return response


# The /check surface whose lookup cost we are measuring, and the only paths
# where had_q is set. /check.json is included because it is the endpoint we
# steer machine clients to, so its lookup share needs measuring too.
_HAD_Q_PATHS = ("/check", "/check.json")


# Stage 0 provenance (2026-12-10, Charlie approved). Hosts that mean "this
# request came in through OUR Cloudflare zone". Derived from SITE_URL rather
# than typed, so a config change cannot leave a stale literal here.
#
# OBSERVATION ONLY. trusted_provenance is NOT a security boundary: Host is
# client-settable, so this measures traffic SHAPE, it authenticates nothing.
# The real check is Stage 1's zone-injected secret header, which is
# deliberately not built yet -- we decide after a week of this data.
#
# Why it is needed: measured 2026-12-10, xrpldashboard.onrender.com answers
# 200, and the zone logged ~6.4k GETs for Dec 2-5 while the origin logged
# 55,363 /check GETs alone. page_views had no host or cf_ray column, so that
# ~49k gap could not be attributed per request.
def _zone_hosts():
    from urllib.parse import urlparse as _up
    h = (_up(SITE_URL).hostname or "xrpldashboard.com").lower()
    bare = h[4:] if h.startswith("www.") else h
    return (bare, "www." + bare)


_ZONE_HOSTS = _zone_hosts()


def _provenance_fields():
    """(host, cf_ray, trusted_provenance) for the current request.

    The predicate itself lives in db.is_trusted_provenance so the tests
    exercise the real rule rather than a copy: cf_ray presence alone is NOT
    sufficient, because *.onrender.com sits behind Render's own Cloudflare
    account and returns a cf-ray too (measured 2026-12-10).
    """
    host = (request.host or "").strip().lower()[:120] or None
    cf_ray = (request.headers.get("CF-Ray") or "").strip()[:64] or None
    trusted = db.is_trusted_provenance(host, cf_ray, _ZONE_HOSTS)
    return host, cf_ray, trusted


@app.after_request
def _check_alternate_link(response):
    """Advertise the machine twin from the HTML page (2026-12-08).

    The Dec 2-4 fetcher drove 20,306 human pageviews at /check while making
    exactly 4 external /check.json calls -- it was scraping the HTML because
    nothing told it a JSON endpoint exists. A per-IP rate limit cannot reach
    it (thousands of IPs at ~3 requests each; the existing 60/min logged one
    429 all week), so the cheaper lever is to make the machine path
    discoverable and let a well-behaved client move itself.

    Set as a header rather than inside the route because /check has five
    return points (two JSON, two renders, one error path) and a header belongs
    on all of them.
    """
    try:
        if request.path == "/check":
            response.headers["Link"] = (
                '</check.json>; rel="alternate"; type="application/json"'
            )
    except Exception:
        # A missing header must never break a page render.
        pass
    return response


@app.after_request
def _log_page_view(response):
    """Best-effort page-view logger feeding /admin/stats. Inline insert
    via the cached writer connection — fast at our request volume, and
    swallows every exception so a Postgres hiccup never breaks a page.

    2026-09-09: moved from @before_request to @after_request so we can
    record `response.status_code`. Flask's error path converts unhandled
    view exceptions to InternalServerError (500) responses that DO
    trigger @after_request — so 500s land in page_views alongside 200s
    and we can answer "what fraction of requests to route X got 500?"
    from PG alone. This was the gap that made the /registry/taxonomy
    incident tonight require Render-log guesswork."""
    try:
        path = request.path or "/"
        if path in _PAGEVIEW_SKIP_EXACT:
            return response
        for prefix in _PAGEVIEW_SKIP_PREFIXES:
            if path.startswith(prefix):
                return response
        if request.method != "GET":
            return response
        if not db.pg_available():
            return response
        ip = _client_ip()
        if ip and ip in _ANALYTICS_EXCLUDED_IPS:
            return response
        ua = (request.user_agent.string or "")[:300] or None
        # Charlie ruling 2026-09-22 Tue AM: skip our own test_client
        # self-probes at ingest — they show up as `Werkzeug/<ver>` and
        # inflate signed-surface counts in the daily report (yesterday
        # 121 of 122 /.well-known/registry pulls were Werkzeug). Any
        # walker/canary using app.test_client() will match this
        # prefix; real reader UAs never start with "Werkzeug/".
        if ua and ua.startswith("Werkzeug/"):
            return response
        ref = (request.referrer or "")[:300] or None
        country = request.headers.get("CF-IPCountry") \
            or request.headers.get("X-Vercel-IP-Country") \
            or request.headers.get("X-Country-Code")
        # Region code (ISO 3166-2, "US-CA" style — country-dash-subdivision).
        # Primary source: self-hosted MaxMind GeoLite2 lookup on the client
        # IP. Local .mmdb file, sub-microsecond per call. Fetched at
        # container start from MaxMind keyed by MAXMIND_LICENSE_KEY.
        # Fallback: legacy CF-Region-Code / X-CF-Region-Code headers. Both
        # sources were parked (Managed Transform empirically dead on Free
        # plan; Worker deploy blocked by Custom Domain DNS conflict). Left
        # in-chain so if either ever comes back the writer still catches
        # them without a redeploy.
        region_code = geoip_state.lookup_region_code(ip) or (
            request.headers.get("CF-Region-Code")
            or request.headers.get("X-CF-Region-Code")
            or None
        )
        utm = request.args.get("utm_source")
        # Drop-on-store validation (Charlie ruling 2026-09-20): reject
        # utm_source values that don't match Google's own convention
        # `[A-Za-z0-9._~-]+`. XSS scanners and adversarial probes get
        # dropped BEFORE they reach the DB, so /analytics never renders
        # a scanner payload even if Jinja auto-escape were bypassed
        # somewhere downstream.
        if not _is_valid_utm_value(utm):
            utm = None
        else:
            utm = utm[:100]
        # 2026-09-25 (Charlie ruling): stamp our own monitor/canary traffic
        # is_bot=TRUE at ingest using the ONE self-probe definition
        # (public_analytics_filters.is_self_probe: UA fragment OR monitor
        # path such as /health). Readers exclude by the same definition;
        # the is_bot_writer re-stamps by the same lists. Real readers get
        # None and the writer classifies them later, exactly as before.
        _self_probe = _is_self_probe(ua, path)
        # Poll / auto-refresh tagging (2026-10-14). The homepage refetches
        # its own path every ~30s via fetch(); `path = request.path` drops
        # the query string, so each refresh used to land as an ordinary
        # pageview. 45,593 of 80,078 all-time "human" pageviews (56.9%)
        # were these. Detected from our own ?_live=1 marker first, then
        # Sec-Fetch-Dest (a navigation sends "document", fetch() sends
        # "empty"); an ABSENT header falls back to counting it, so older
        # clients and bots are unaffected.
        #
        # HARD RULE (Charlie 2026-10-14): this is tagged is_poll ONLY. It
        # never sets is_bot, never reduces the visitor's human status, and
        # never feeds a bot or crawler rule. An open tab is an engaged
        # reader, not a scraper. is_bot below is computed from _self_probe
        # alone, exactly as before.
        _poll_flag = _poll.is_poll_request(
            sec_fetch_dest=request.headers.get("Sec-Fetch-Dest"),
            live_marker=request.args.get(_poll.POLL_QUERY_MARKER),
        )
        # had_q (2026-12-08): on the /check surface only, did this request
        # actually carry a lookup? TRUE/FALSE there, None everywhere else so
        # the column stays meaningful rather than mostly-FALSE noise.
        #
        # bool() of the stripped value -- the VALUE IS NEVER STORED, only
        # whether one was present. /check's POST body is a hard privacy
        # contract with /privacy section 2b and is not read here at all; this
        # looks at the GET arg only, and keeps just the boolean.
        #
        # HARD RULE: had_q is NOT a bot signal. It never sets is_bot, never
        # reduces a visitor's human status, and must never feed a bot or
        # crawler rule -- opening /check without pasting is a reader.
        _had_q = None
        if path in _HAD_Q_PATHS:
            _had_q = bool((request.args.get("q") or "").strip())
        _host, _cf_ray, _trusted = _provenance_fields()
        db.log_page_view(
            path=path[:300],
            visitor_hash=_visitor_hash(ip, ua),
            referrer=ref,
            user_agent=ua,
            country=country,
            region_code=region_code,
            utm_source=utm,
            ip_day_hash=_ip_day_hash(ip),
            status=int(response.status_code) if response is not None else None,
            is_bot=True if _self_probe else None,
            is_poll=_poll_flag,
            had_q=_had_q,
            host=_host,
            cf_ray=_cf_ray,
            trusted_provenance=_trusted,
        )
    except Exception:
        # Logging must never break a page render.
        pass
    return response


# ── Route status log (Charlie item 11, 2026-09-25) ──────────────────────────
# Fail-safe terminal-status capture INDEPENDENT of _log_page_view's skip-lists,
# GET-only gate, and Werkzeug filter. Two hooks:
#   • _route_status_after: every response (all methods, all paths).
#   • _route_status_teardown: the exception path — a view that raises before
#     Flask builds a response never reaches @after_request; teardown always
#     fires. We only log HERE when an exception is present AND after_request
#     did not already record this request (guarded by a per-request flag) so
#     we don't double-count normal 500 responses.
# HARD RULE (Charlie): a logging failure must NEVER alter the response. Every
# path swallows exceptions and returns the response unchanged.
import time as _time_route_status


@app.after_request
def _route_status_after(response):
    try:
        g._route_status_logged = True
        db.log_route_status(
            ts=_time_route_status.time(),
            path=request.path,
            method=request.method,
            status=(response.status_code if response is not None else None),
            via="after_request",
        )
    except Exception:
        # Availability logging must never break a response.
        pass
    return response


@app.teardown_request
def _route_status_teardown(exc):
    # Only the exception path matters here; normal responses are already
    # captured by _route_status_after. If after_request ran, skip.
    if exc is None:
        return
    try:
        if getattr(g, "_route_status_logged", False):
            return
        db.log_route_status(
            ts=_time_route_status.time(),
            path=(request.path if request else None),
            method=(request.method if request else None),
            status=500,  # unhandled exception → Flask will emit 500
            via="teardown_exception",
            exc_type=type(exc).__name__,
        )
    except Exception:
        pass


@app.context_processor
def inject_turnstile():
    """Expose the public Turnstile site key + enabled flag to every
    template so contact forms can render the widget without every route
    handler having to pass them. Secret is NOT exposed (never was; that's
    kept in turnstile_verify._SECRET and only used server-side)."""
    return {
        "turnstile_enabled": turnstile_verify.TURNSTILE_ENABLED,
        "turnstile_site_key": turnstile_verify.TURNSTILE_SITE_KEY,
    }


@app.context_processor
def inject_whale_thresholds():
    """Expose whale threshold + window constants to every template, so
    editorial copy describing them ("100,000 XRP", "last 7 days",
    "30-day window", "last 1,000 account_tx entries") renders from a
    single source of truth instead of mirroring the constants as literals.
    Codifies the hardcoded-numbers-mirror-constants anti-pattern fix at
    the global injection level."""
    from wallet_data import (
        WHALE_WINDOW_DAYS, LOOKBACK_DAYS,
        MAX_TX_PAGES, TX_PAGE_LIMIT,
    )
    return {
        "whale_xrp_threshold": WHALE_XRP_THRESHOLD,
        "whale_window_days": WHALE_WINDOW_DAYS,
        "lookback_days": LOOKBACK_DAYS,
        "max_tx_pages": MAX_TX_PAGES,
        "tx_page_limit": TX_PAGE_LIMIT,
    }


@app.context_processor
def inject_liveness():
    """Make a slim ledger-heartbeat dict available to every template via
    {{ liveness }}. Drives the pulsing chip in the shared nav. Pull is cheap
    (cached 20s in network_pulse) and degrades silently if the node is down."""
    try:
        p = fetch_pulse_cached()
    except Exception:
        return {"liveness": None}
    if not p or p.get("error"):
        return {"liveness": None}
    return {"liveness": {
        "ledger_index": p.get("ledger_index"),
        "last_close_age_seconds": max(0, p.get("last_close_age_seconds") or 0),
        "status": p.get("status"),
        "status_text": p.get("status_text"),
        "fetched_at_unix": int(time.time()),
    }}


def _recent_whale_events(limit=3):
    """Latest N whale events, formatted via _resolve_event.

    Dual-read: prefers Postgres when DATABASE_URL is set, falls back to
    the committed SQLite snapshot otherwise (or when Postgres errors).
    Returns [] when no source is available."""
    rows = None
    if db.pg_available():
        try:
            rows = db.read_recent_events(
                limit, tagged_floor_drops=TAGGED_XRP_FLOOR_DROPS,
            )
        except Exception:
            rows = None  # fall through to SQLite
    if rows is None:
        if not os.path.exists(EVENTS_DB_PATH):
            return []
        try:
            conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT tx_hash, ledger_index, ts, type, from_addr, to_addr, "
                    "amount_drops, currency, issuer, raw_json FROM events "
                    "WHERE type != 'trustset' "
                    "  AND (type != 'tagged' "
                    "       OR amount_drops IS NULL "
                    "       OR amount_drops >= ?) "
                    "ORDER BY ts DESC LIMIT ?",
                    (TAGGED_XRP_FLOOR_DROPS, limit),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
    named = _load_named_accounts_dict()
    tokens = _load_token_names_dict()
    # Layer PG account_labels for the addresses on this page. File-based
    # named_accounts always wins (first-party Ripple-escrow verification);
    # PG fills the long tail (XRPSCAN-curated exchanges + derived AMM/MPT
    # issuers). Failure is swallowed — card renders fine with file-only.
    if db.pg_available():
        page_addrs = set()
        for r in rows:
            if r[4]:
                page_addrs.add(r[4])
            if r[5]:
                page_addrs.add(r[5])
        page_addrs.difference_update(named.keys())
        if page_addrs:
            try:
                for addr, info in db.read_account_labels(list(page_addrs)).items():
                    named[addr] = {
                        "name": info.get("name"),
                        "category": info.get("category"),
                        "_source": info.get("source"),
                        "_extra": info.get("extra"),
                    }
            except Exception:
                pass
    # 2026-09-10 Part C item 3: TOKEN axis tier lookup, one query per call.
    _tier_lookup, _ = _cached_tier_lookup_map()
    return [_resolve_event(r, named, tokens, tier_lookup=_tier_lookup) for r in rows]


def _whales_snapshot_label():
    """Friendly date of the latest event in events.db.
    Used to label snapshot-mode panels honestly. Returns None on missing/empty.

    Audit #16 (2026-09-27): _recent_whale_events prefers Postgres (live
    feed, each row carries its own age). The sqlite date is only honest
    when the sqlite snapshot is actually what rendered, so return None
    whenever Postgres is available."""
    if db.pg_available():
        return None
    if not os.path.exists(EVENTS_DB_PATH):
        return None
    try:
        conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT MAX(ts) FROM events").fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        dt = datetime.fromtimestamp(int(row[0]), tz=timezone.utc)
        return f"{dt.strftime('%B')} {dt.day}, {dt.year}"
    except Exception:
        return None


def _format_age_seconds(age):
    """Friendly 'X ago' label from a non-negative integer seconds delta.
    Returns None when age is None or negative (clock skew)."""
    if age is None or age < 0:
        return None
    if age < 60:
        return f"{age}s ago"
    if age < 3600:
        return f"{age // 60}m ago"
    if age < 86400:
        return f"{age // 3600}h ago"
    return f"{age // 86400}d ago"


def _events_db_age_seconds():
    """Seconds since the most recent row in events. Prefers Postgres when
    DATABASE_URL is set so the badge reflects what users actually see in
    prod; falls back to local events.db. None on missing/empty/error."""
    if db.pg_available():
        try:
            latest = db.read_max_event_ts()
            if latest is not None:
                return max(0, int(time.time()) - latest)
        except Exception:
            pass
    if not os.path.exists(EVENTS_DB_PATH):
        return None
    try:
        conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT MAX(ts) FROM events").fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        return max(0, int(time.time()) - int(row[0]))
    except Exception:
        return None


@ttl_cache(seconds=60)
def _volumes_db_age_seconds():
    """Seconds since the most recent hourly bucket in token_volume. Prefers
    Postgres; falls back to local volumes.db. None on missing/empty/error."""
    if db.pg_available():
        try:
            latest_bucket = db.read_max_token_bucket()
            if latest_bucket is not None:
                return max(0, int(time.time()) - latest_bucket * 3600)
        except Exception:
            pass
    if not os.path.exists(VOLUMES_DB_PATH):
        return None
    try:
        conn = sqlite3.connect(f"file:{VOLUMES_DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT MAX(hour_bucket) FROM token_volume"
            ).fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        latest_ts = int(row[0]) * 3600
        return max(0, int(time.time()) - latest_ts)
    except Exception:
        return None


_VERIFIED_BRANDS_CACHE = {"data": None, "ts": 0.0}


def _verified_brands():
    """Return dict[currency_hex] -> set of TOML-attested issuers.

    Source of truth is token_names.json's verified_via field: any entry
    pointing to an xrp-ledger.toml (or xrpscan@ provenance) marks its
    issuer as canonical for that currency_hex. Null-canonical brands
    (composite key '<hex>:') register an empty issuer set — every XRPL
    issuer of that currency_hex then fails membership and flags as a
    brand-protection violation. Cached for 5 min — the file mutates
    rarely. Mirror of rank_amms.load_verified_brands()."""
    now = time.time()
    cached = _VERIFIED_BRANDS_CACHE
    if cached["data"] is not None and now - cached["ts"] < 300:
        return cached["data"]
    brands = {}
    raw = _safe_load_json(TOKEN_NAMES_PATH) or {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        ver = entry.get("verified_via") or ""
        if not any(tier in ver for tier in ("xrp-ledger.toml", "xrpscan@")):
            continue
        try:
            cur_hex, iss = key.split(":", 1)
        except ValueError:
            continue
        cur_hex = cur_hex.strip()
        iss = iss.strip()
        if not cur_hex:
            continue
        brands.setdefault(cur_hex, set())
        if iss:
            brands[cur_hex].add(iss)
    cached["data"] = brands
    cached["ts"] = now
    return brands


def _annotate_source_tags(rows):
    """Stamp the Option A SHORT source tag on each pool side, plus a joined
    row-level `source_tag` the template renders beside the pair.

    Option A (owner ruling 2026-11-21): an untiered name must not render
    BARE, because a bare name is indistinguishable from a reviewed one.
    `/tokens` already embeds the short tag in its display string via
    _load_token_names_dict(); `/pools` rendered its pair bare until now, so
    one name was labelled on one surface and unlabelled on another.

    SHORT tags only. This is a row context, and the full sentence overflows a
    ~38-char phone row -- see the note in _load_token_names_dict(). The
    token's own page carries the full sentence instead.

    token_label.source_bucket() already returns None for a TIERED entry (its
    tier speaks for it, and stacking a source label would double-label) and
    for a suppressed one (never rendered), so this labels exactly the
    unreviewed names and nothing else.

    Idempotent -- safe to call repeatedly, and the token_names dict is read
    at most once per call rather than per row.
    """
    names = None
    for r in rows:
        if "source_tag" in r:
            continue
        tags = []
        fulls = []
        for side_key in ("asset_a", "asset_b"):
            side = r.get(side_key)
            if not isinstance(side, dict):
                continue
            if names is None:
                names = _load_token_names_dict()
            entry = names.get((side.get("currency"), side.get("issuer")))
            tag = token_label.source_label(entry, short=True) if entry else None
            full = token_label.source_label(entry, short=False) if entry else None
            side["source_tag"] = tag
            if tag and tag not in tags:
                tags.append(tag)
            if full and full not in fulls:
                fulls.append(full)
        r["source_tag"] = " · ".join(tags) if tags else None
        # The tooltip carries the FULL approved wording for the same
        # bucket, so no new reader-visible sentence is invented here.
        r["source_label_full"] = " · ".join(fulls) if fulls else None
    return rows


def _annotate_unverified_brands(rows):
    """Stamp unverified_brand on asset_a/asset_b for ranked-pool rows whose
    display label comes from decode_currency() (hex → ASCII) rather than
    a peg-table lookup. If a side's currency_hex is a TOML-attested brand
    but its issuer isn't on the per-brand allowlist, the label is a
    leaky-abstraction spoof — set unverified_brand=True and surface the
    canonical issuer list (truncated for tooltip display) so the template
    can render an attribution warning without hardcoding addresses.
    Idempotent — safe to call repeatedly."""
    brands = _verified_brands()
    if not brands:
        return rows
    for r in rows:
        for side_key in ("asset_a", "asset_b"):
            side = r.get(side_key)
            if not isinstance(side, dict) or "unverified_brand" in side:
                continue
            cur = side.get("currency")
            iss = side.get("issuer")
            unverified = bool(
                cur and iss and cur in brands and iss not in brands[cur]
            )
            side["unverified_brand"] = unverified
            if unverified:
                canonical = brands[cur]
                side["is_null_canonical"] = not canonical
                side["canonical_issuers"] = ", ".join(
                    f"{a[:6]}…{a[-4:]}" for a in sorted(canonical)
                )
    return rows


_ranked_amm_snapshot_cache = {"snap": None, "result": None, "checked_mono": 0.0}
_RANKED_AMM_SNAPSHOT_PROBE_INTERVAL_S = 60  # how often we pay for the cheap MAX(snapshot_ts) probe


def _ranked_amm_snapshot():
    """Single source of truth for AMM ranking data on /pools and the
    homepage AMM card. Prefers Postgres (the Mac-hosted ranker dual-writes
    its snapshot there so prod sees the same data the file does), falls
    back to the local JSON files.

    Returns (rows, meta) where rows is a list of dicts in the shape of
    amm_ranked.json entries, and meta has keys: indexed_count,
    started_at, finished_at, snapshot_ts, source ('postgres'|'file').

    2026-10-27 egress audit: this was a plain `@ttl_cache(seconds=60)`,
    meaning every gunicorn worker re-pulled the full ~30k-row/12-column
    amm_ranked_pools table every 60s regardless of whether the data had
    changed -- rank_amms only swaps a new snapshot in roughly hourly, so
    ~59 of every 60 refreshes were re-fetching byte-identical rows.
    pg_stat_statements showed this call pattern at one call per ~2 min
    aggregate across workers. Fix: probe MAX(snapshot_ts) (one row, cheap)
    at most every _RANKED_AMM_SNAPSHOT_PROBE_INTERVAL_S seconds, and only
    pay for the full db.read_amm_ranked_pools() read when that value
    actually changed -- same snapshot-gated pattern as
    db.read_amm_account_set() and db.read_amm_index_entries_cached()."""
    c = _ranked_amm_snapshot_cache
    now = time.monotonic()
    if (c["result"] is not None
            and now - c["checked_mono"] < _RANKED_AMM_SNAPSHOT_PROBE_INTERVAL_S):
        return c["result"]
    c["checked_mono"] = now
    if db.pg_available():
        try:
            snap = db.read_amm_snapshot_ts()
        except Exception:
            snap = None
        if snap is not None and snap == c["snap"] and c["result"] is not None:
            return c["result"]
        try:
            rows = db.read_amm_ranked_pools()
        except Exception:
            rows = []
        if rows:
            try:
                hb = db.read_heartbeat("amm_ranker") or {}
            except Exception:
                hb = {}
            extra = hb.get("extra") if isinstance(hb, dict) else None
            extra = extra if isinstance(extra, dict) else {}
            try:
                snap_ts = db.read_amm_snapshot_ts()
            except Exception:
                snap_ts = None
            result = (_annotate_source_tags(_annotate_unverified_brands(rows)), {
                "indexed_count": extra.get("indexed_count") or len(rows),
                "started_at": extra.get("started_at"),
                "finished_at": extra.get("finished_at"),
                "snapshot_ts": snap_ts,
                "source": "postgres",
                # GAP-5: rank_amms records own-node vs labeled public
                # fallback for the reads behind this snapshot. Absent on
                # pre-GAP-5 heartbeats → treated as sovereign (banner
                # fires only on a positive fallback signal).
                "sourcing": extra.get("sourcing") or "sovereign",
            })
            # Must actually land in the cache, or every call re-probes AND
            # re-reads -- this exact omission was caught by this branch's
            # own test suite before landing (2026-10-27).
            c["snap"], c["result"] = snap, result
            return result
    rows = _safe_load_json(AMM_RANKED_PATH) or []
    index = _safe_load_json(AMM_INDEX_PATH) or []
    state = _safe_load_json(AMM_RANK_STATE_PATH) or {}
    snap_ts = None
    try:
        if os.path.exists(AMM_RANKED_PATH):
            snap_ts = int(os.path.getmtime(AMM_RANKED_PATH))
    except Exception:
        snap_ts = None
    return _annotate_source_tags(_annotate_unverified_brands(rows)), {
        "indexed_count": len(index) if isinstance(index, list) else 0,
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "snapshot_ts": snap_ts,
        "source": "file",
    }


# Imported here, ABOVE the age-helper below, with the gate constant left as
# a plain assignment further down.
#
# tests/test_small_fixes_2026_11_13.py execs a SLICE of this file's source,
# bounded by locating the age-helper's definition line and the gate
# constant's assignment line by string search. Two things therefore matter
# and neither is obvious:
#   1. the gate constant must be ASSIGNED on its own line, not aliased at the
#      end of an import -- an alias puts the searched name at the end of a
#      statement, so the slice cuts that statement in half (SyntaxError).
#   2. no comment ABOVE the helper may quote either boundary marker
#      verbatim, or the search matches the prose instead of the code and the
#      slice starts mid-sentence.
# Both of those were live failures in this file on 2026-11-28, the second
# caused by an earlier version of this very comment. Hence the deliberately
# indirect wording here.
from supply_block import ESCROW_CENSUS_STALE_AFTER_SECONDS  # noqa: E402


def _amm_snapshot_age_seconds(meta: dict | None) -> int | None:
    """Seconds since the AMM ranking FINISHED, or None if unknown.

    `finished_at` is an ISO-8601 stamp written by rank_amms when the pass
    completes. `snapshot_ts` is a unix touch time (postgres MAX, or the
    artifact's mtime on the file path) and moves whenever the row or file
    is rewritten, which is why it reported a 20h-old ranking as an hour
    old on /pools. Prefer the finish; degrade to the touch time rather
    than showing nothing.
    """
    if not isinstance(meta, dict):
        return None
    fin = meta.get("finished_at")
    if fin:
        try:
            txt = str(fin).replace("Z", "+00:00")
            dt_fin = datetime.fromisoformat(txt)
            if dt_fin.tzinfo is None:
                dt_fin = dt_fin.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            return max(0, int((now - dt_fin).total_seconds()))
        except Exception:  # noqa: BLE001 -- malformed stamp, try the fallback
            pass
    snap_ts = meta.get("snapshot_ts")
    if snap_ts:
        try:
            return max(0, int(time.time()) - int(snap_ts))
        except Exception:  # noqa: BLE001
            return None
    return None


# 2026-11-28: was a local 3600 (60 min), sized for the hourly walker this
# job used to be. Now THE shared constant from supply_block, so the page
# gate, the API redaction gate and the freshness canary cannot disagree --
# see supply_block.ESCROW_CENSUS_STALE_AFTER_SECONDS for why that matters.
# 26h = daily cadence + ~2h grace; at 60 min a daily census would read as
# stale for 23 of every 24 hours and the API would redact almost always.
_XRP_ESCROW_STALE_AFTER = ESCROW_CENSUS_STALE_AFTER_SECONDS
_XRP_AMM_STALE_AFTER = 7200     # 2 h (rank_amms cadence is 1h; stay 2× in lockstep with the plist)


def _build_xrp_distribution(ranked_full, amm_xrp_total=None):
    """Build the XRP supply-distribution payload shared by the index
    render (constellation viz) and the /api/xrp-distribution endpoint.

    Charlie ruling 2026-09-24 15:37 ET (Interpretation B) + 16:08 ET
    (cadence c): the block reads from xrp_supply_block (populated by
    supply_fast_walker at 60s cadence and supply_escrow_walker at 15-min
    cadence). The HEADLINE `escrowed_xrp` = all escrow objects on the
    ledger; a sibling `escrow_ripple_xrp` (sub-line) = Ripple's monthly-
    release cohort. Each side carries its OWN ledger_index + age so the
    template can render per-figure "ledger #N · updated Ns ago".

    Legacy fallback: if `xrp_supply_block` is not populated yet (fresh
    deploy, walker downtime), fall back to the prior escrow_supply +
    total_supply path so the block still renders. Every bucket carries
    an age_seconds and is_stale flag."""
    try:
        from supply_block import read_supply_block as _read_sb
        sb = _read_sb()
    except Exception:
        sb = None

    # ── HEADLINE + Ripple sub-line: prefer xrp_supply_block; fall back
    # to legacy escrow_supply if the walker hasn't populated yet.
    sb_escrow = (sb or {}).get("escrow_all")
    sb_ripple = (sb or {}).get("escrow_ripple")
    if sb_escrow is not None:
        escrowed_xrp = float(sb_escrow["total_xrp"])
        escrow_age = float(sb_escrow["age_seconds"])
        escrow_ledger_index = int(sb_escrow["ledger_index"])
        escrow_object_count = int(sb_escrow["object_count"])
        escrow_account_count = int(sb_escrow["account_count"])
    else:
        try:
            from escrow_supply import fetch_escrow_locked_from_db
            esc = fetch_escrow_locked_from_db()
        except Exception:
            esc = None
        escrowed_xrp = float(esc.get("total_xrp") or 0) if esc else 0.0
        escrow_age = float(esc.get("cached_age_seconds")) if esc and esc.get(
            "cached_age_seconds") is not None else None
        escrow_ledger_index = None
        escrow_object_count = (esc.get("object_count") if esc else 0) or 0
        escrow_account_count = None
    escrow_ripple_xrp = float(sb_ripple["total_xrp"]) if sb_ripple else None
    escrow_ripple_object_count = (int(sb_ripple["object_count"])
                                   if sb_ripple else None)

    # 2026-11-13: the homepage escrow PILL now publishes the live Ripple
    # monthly-release cohort from escrows_snapshot (escrow_walker, 30 min,
    # own node) instead of xrp_supply_block's escrow side, which has been
    # frozen since supply_escrow_walker was paused on 2026-10-14. Only the
    # headline moves: `escrowed_xrp` below still carries the LEDGER-WIDE
    # escrow_all_* figure that the constellation and the distribution
    # percentages are computed from, and the pill labels the two separately.
    try:
        from escrow_snapshot import fetch_escrow_snapshot_cached as _fes
        escrow_live = (_fes() or {}).get("headline")
    except Exception:
        escrow_live = None

    amm_xrp = 0.0
    amm_snap_ts = None
    try:
        if amm_xrp_total is not None:
            # 2026-10-24: the homepage passes the SQL-aggregated XRP side
            # (db.read_amm_homepage_stats); only the 1-row snapshot_ts is
            # read here. Previously this re-pulled the full ranked table.
            amm_xrp = float(amm_xrp_total)
            amm_snap_ts = db.read_amm_snapshot_ts()
        else:
            _rows, meta = _ranked_amm_snapshot()
            amm_snap_ts = meta.get("snapshot_ts") if isinstance(meta, dict) else None
            for p in ranked_full or []:
                a = p.get("asset_a") or {}
                b = p.get("asset_b") or {}
                if a.get("currency") == "XRP":
                    amm_xrp += float(p.get("amount_a") or 0)
                elif b.get("currency") == "XRP":
                    amm_xrp += float(p.get("amount_b") or 0)
    except Exception:
        pass
    amm_age = (time.time() - amm_snap_ts) if amm_snap_ts else None

    # ── TOTAL: prefer xrp_supply_block; fall back to total_supply_cached.
    sb_total = (sb or {}).get("total")
    if sb_total is not None:
        total_xrp = float(sb_total["xrp"])
        total_age = float(sb_total["age_seconds"])
        total_is_fallback = False
        total_ledger_index = int(sb_total["ledger_index"])
    else:
        try:
            tot = fetch_total_supply_cached()
        except Exception:
            tot = None
        total_xrp = float(tot.get("total_xrp") or 0) if tot else 0.0
        if total_xrp <= 0:
            total_xrp = XRP_DESIGN_SUPPLY_FALLBACK
        total_age = float(tot.get("cached_age_seconds")) if tot and tot.get(
            "cached_age_seconds") is not None else None
        total_is_fallback = bool(tot.get("is_fallback")) if tot else True
        total_ledger_index = None

    locked = escrowed_xrp + amm_xrp
    wallets_xrp = max(0.0, total_xrp - locked)

    burned_since_genesis_xrp = None
    if not total_is_fallback and total_xrp > 0:
        diff = XRP_DESIGN_SUPPLY_FALLBACK - total_xrp
        if diff > 0:
            burned_since_genesis_xrp = diff

    # Derived-basin age tracks the STALER of its two inputs — an honest
    # answer to "when was this reading taken." If either input is
    # missing, we can't honestly stamp the derivation.
    ages = [a for a in (escrow_age, amm_age) if a is not None]
    wallets_age = max(ages) if ages else None

    escrow_stale = escrow_age is not None and escrow_age > _XRP_ESCROW_STALE_AFTER
    amm_stale = amm_age is not None and amm_age > _XRP_AMM_STALE_AFTER
    wallets_stale = escrow_stale or amm_stale

    # 2026-10-14: absolute as-of stamp for the escrow figure.
    # supply_escrow_walker is being paused pending the incremental redesign
    # (its full hourly state-tree walk fell from 90.9 to 23.7 pages/s and
    # stopped finishing inside its hard cap). A purely RELATIVE age degrades
    # into meaninglessness once refresh stops -- "6h ago" quietly becomes
    # "73h ago" and then just a number counting up. An absolute instant stays
    # honest no matter how long the pause lasts.
    # Derived from the age we already have: sb_escrow carries only
    # age_seconds, and plumbing a new field through
    # supply_block.read_supply_block() would be a much larger change for the
    # same result.
    escrow_as_of_utc = (
        datetime.fromtimestamp(time.time() - escrow_age, timezone.utc)
        .strftime("%Y-%m-%d %H:%M UTC")
        if escrow_age is not None
        else None
    )

    # Reader-visible census stamp, always carrying the DATE (Charlie ruling
    # 2026-11-28). The census refreshes once a day at 06:30 ET, so by the
    # following morning this string is ~24h old: "1:16 PM ET" alone would
    # read as today and be wrong with total confidence. always_date=True
    # rather than the age-based rule, because a daily figure is never
    # unambiguous without its date even when freshly written.
    escrow_census_as_of = None
    if escrow_age is not None:
        try:
            from escrow_headline import format_as_of_stamp as _fmt_as_of
            escrow_census_as_of = _fmt_as_of(
                escrow_ledger_index, time.time() - escrow_age,
                always_date=True,
            )
        except Exception:
            escrow_census_as_of = None

    return {
        "total_xrp": total_xrp,
        "escrowed_xrp": escrowed_xrp,
        "amm_xrp": amm_xrp,
        "wallets_xrp": wallets_xrp,
        "escrowed_pct": (escrowed_xrp / total_xrp) * 100,
        "amm_pct": (amm_xrp / total_xrp) * 100,
        "wallets_pct": (wallets_xrp / total_xrp) * 100,
        "escrow_object_count": escrow_object_count,
        "escrow_account_count": escrow_account_count,
        "escrow_ripple_xrp": escrow_ripple_xrp,
        "escrow_ripple_object_count": escrow_ripple_object_count,
        "escrow_live": escrow_live,
        "escrow_age_seconds": escrow_age,
        "escrow_ledger_index": escrow_ledger_index,
        "amm_age_seconds": amm_age,
        "wallets_age_seconds": wallets_age,
        "total_age_seconds": total_age,
        "total_ledger_index": total_ledger_index,
        "total_is_fallback": total_is_fallback,
        "burned_since_genesis_xrp": burned_since_genesis_xrp,
        "escrow_stale": escrow_stale,
        "escrow_as_of_utc": escrow_as_of_utc,
        "escrow_census_as_of": escrow_census_as_of,
        "amm_stale": amm_stale,
        "wallets_stale": wallets_stale,
        "server_time": int(time.time()),
    }


def _pools_snapshot_label():
    """Friendly date the AMM ranking last completed. Tries local rank/scan
    state first (Mac), then falls back to the ranker's heartbeat in Postgres
    (Render)."""
    candidates = []
    for path, key in (
        (AMM_RANK_STATE_PATH, "finished_at"),
        (AMM_RANK_STATE_PATH, "started_at"),
        (SCAN_STATE_PATH, "finished_at"),
        (SCAN_STATE_PATH, "started_at"),
    ):
        try:
            d = _safe_load_json(path) or {}
            iso = d.get(key)
            if iso:
                candidates.append(iso)
        except Exception:
            continue
    try:
        hb = db.read_heartbeat("amm_ranker") or {}
        extra = hb.get("extra") if isinstance(hb, dict) else None
        if isinstance(extra, dict):
            for key in ("finished_at", "started_at"):
                iso = extra.get(key)
                if iso:
                    candidates.append(iso)
    except Exception:
        pass
    for iso in candidates:
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            return f"{dt.strftime('%B')} {dt.day}, {dt.year}"
        except Exception:
            continue
    return None


def _top_tokens_recent(limit=5, hours_back=24 * 7):
    """Top N tokens by trade count over the last `hours_back` hours.
    Mirrors the /tokens route but trimmed for the homepage preview.

    Dual-read: prefers Postgres when DATABASE_URL is set, falls back to
    the local volumes.db. On Render the worker and web are separate
    containers so local volumes.db is empty there — PG is the only source
    that crosses the gap."""
    rows = None
    if db.pg_available():
        try:
            agg = db.read_token_volume_aggregates(hours_back=hours_back,
                                                  limit=limit)
            rows = [(cur, iss, trades) for cur, iss, trades, _hours in agg]
        except Exception:
            rows = None
    if rows is None:
        if not os.path.exists(VOLUMES_DB_PATH):
            return []
        try:
            conn = sqlite3.connect(f"file:{VOLUMES_DB_PATH}?mode=ro", uri=True)
            try:
                cutoff = int(time.time() // 3600) - hours_back
                rows = conn.execute(
                    "SELECT currency, issuer, SUM(trade_count) AS trades "
                    "FROM token_volume WHERE hour_bucket >= ? "
                    "GROUP BY currency, issuer ORDER BY trades DESC LIMIT ?",
                    (cutoff, limit),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
    tokens_meta = _load_token_names_dict()
    pg_labels = {}
    if db.pg_available():
        try:
            pg_labels = db.read_account_labels({iss for _c, iss, _t in rows if iss})
        except Exception:
            pg_labels = {}
    out = []
    seen_issuers: dict[str, str] = {}
    from token_naming import resolve_display as _resolve_disp
    for cur, iss, trades in rows:
        meta = tokens_meta.get((cur, iss)) or {}
        if meta:
            display = (meta.get("display_labelled")
                           or meta.get("currency_display") or cur)
        else:
            decoded = _decode_currency_hex(cur)
            display = decoded or (cur[:8] + "…" if cur and len(cur) > 8 else (cur or "?"))
        # Overlay ticker-collision guard so /tokens list shows the same
        # "USDT (rXXX… — not Tether)" qualifier /token detail does.
        # Only overrides display when a real collision exists; canonical
        # or non-listed tickers pass through unchanged.
        _col = _resolve_disp(cur, iss)
        if _col.get("collision"):
            display = _col["display"]
        lbl = pg_labels.get(iss) or {}
        attested_domain = None
        if lbl.get("source") == "toml":
            attested_domain = (lbl.get("extra") or {}).get("domain")
        sibling_of = seen_issuers.get(iss) if iss else None
        if iss and iss not in seen_issuers:
            seen_issuers[iss] = display
        out.append({
            "display": display,
            "issuer": iss,
            "issuer_short": _short_addr(iss),
            "issuer_label": lbl.get("name"),
            "issuer_attested_domain": attested_domain,
            "sibling_of": sibling_of,
            "trades": trades,
        })
    return out


# ── request-time price chip inside a pre-rendered body ──────────────────
#
# homepage_summary_walker bakes a whole rendered body into Postgres and `/`
# serves it for up to 30 minutes. That froze the chip's "as of" stamp into
# the cached HTML: measured on 2026-12-01, plain `/` served a chip stamped
# 20:15 UTC at 20:18:20 UTC -- 200 seconds old, presented as current, with
# cf-cache-status DYNAMIC proving no edge cache was involved. The price has
# a 60s TTL and the body has a 30-minute one; the shorter must win.
#
# _xrp_chip.html wraps itself in <!--XRPCHIP:variant--> comments, so the one
# region that must be request-time can be swapped without re-rendering the
# expensive page around it. HTML comments survive the Postgres round-trip
# and cost a visitor nothing.
# When rendering the chip fails, we still owe the visitor an honest chip.
# This is the "XRP price unavailable" state as STATIC markup, carrying no
# price and no timestamp, so it cannot itself go stale. It deliberately
# duplicates the shape of _xrp_chip.html's failure branch rather than
# calling the template engine, because the only way we reach this constant
# is the template engine having just failed.
#
# No hover text: a hover is built from a Decision, and if we could build one
# we would not be here. Silence beats a guessed explanation.
_XRPCHIP_STATIC_UNAVAILABLE = (
    '<!--XRPCHIP:{variant}-->'
    '<{tag} class="{cls} xrp-chip-unavailable"'
    ' style="border-color: rgba(245, 158, 11, 0.55); color: #f59e0b;"'
    ' title="No XRP/USD price could be verified.">'
    'XRP price unavailable'
    '</{tag}>'
    '<!--/XRPCHIP:{variant}-->'
)


def _static_unavailable_chip(variant):
    """The failure chip, with its markers, so a later refresh can replace it."""
    if variant == "mobile":
        return _XRPCHIP_STATIC_UNAVAILABLE.format(
            variant=variant, tag="div", cls="mobile-utility-chip")
    return _XRPCHIP_STATIC_UNAVAILABLE.format(
        variant=variant, tag="span", cls="xrp-chip")


def _refresh_xrp_chip(html):
    """Swap the baked price chip in a cached body for a freshly rendered one.

    On a RENDER FAILURE the marked region is replaced with the static
    "XRP price unavailable" chip and the cached body is still served
    (Charlie, 2026-12-01). The previous version abandoned the cache and paid
    for a full live render, which put the homepage's hottest path at the
    mercy of the price code: a template or oracle fault turned every request
    into a ~1-9s render. Withholding the price costs a visitor one number;
    re-rendering the whole page costs them the page.

    Still returns None when there are no markers at all -- a body
    pre-rendered before markers shipped has a baked chip we cannot locate,
    so there is nothing to substitute INTO and serving it would publish a
    stale price as current.
    """
    # Both LOCAL imports. app.py has neither `re` nor `logging` at module
    # level -- every other use is function-local. Relying on them here meant
    # the except branch raised NameError instead of logging, so the fail-safe
    # path was itself unsafe. Caught by the render-failure test, not by
    # ast.parse(), which cannot see an unresolved name.
    import logging as _logging
    import re as _re
    if not html or "<!--XRPCHIP:" not in html:
        # No markers: a body pre-rendered before this change shipped. It
        # carries a baked chip we cannot locate, so it is not servable.
        return None
    pattern = _re.compile(
        r"<!--XRPCHIP:(desktop|mobile)-->.*?<!--/XRPCHIP:\1-->", _re.S)
    try:
        ctx = inject_xrp_usd()
        out, n = pattern.subn(
            lambda m: render_template("_xrp_chip.html",
                                     chip_variant=m.group(1), **ctx),
            html)
        if not n:
            return None
        return out
    except Exception:
        _logging.getLogger(__name__).warning(
            "chip refresh failed on cached homepage body; substituting the "
            "unavailable chip and serving the cached page", exc_info=True)
        try:
            out, n = pattern.subn(
                lambda m: _static_unavailable_chip(m.group(1)), html)
            return out if n else None
        except Exception:
            # The regex itself failing is not a thing we can work around.
            _logging.getLogger(__name__).error(
                "chip substitution failed; abandoning the cached body",
                exc_info=True)
            return None


@app.route("/")
def index():
    """The public landing page. Mosaic of every subsystem so visitors
    immediately see the full scope of the dashboard, not just AMM pools."""
    # Charlie ruling 2026-09-22 Tue AM: homepage cold-render was ~4.8s
    # (cold gunicorn worker aggregating several PG + XRPL summaries at
    # request time). homepage_summary_walker pre-renders the body
    # every 5 min PER LOCALE (Brazil is our #2 audience — one cached
    # English body served to a `pt` reader would be a wrong-language
    # regression); route reads by resolved locale. Serve sub-ms if
    # fresh (<30 min); fall through to inline render otherwise.
    # Cache-bypass render (Charlie item 3, 2026-09-25): ?nocache=1 (or the
    # SWR rebuild thread-local) forces the live render, skipping the
    # pre-rendered homepage_summary row. Lets us always fetch a truly-fresh
    # page to compare against the cached one, and is the render path the
    # invalidation/rebuild uses. Mirrors the _CACHE_REBUILD_LOCAL.bypass
    # pattern already used by /whales and /analytics.
    _hp_bypass = (
        getattr(_CACHE_REBUILD_LOCAL, "bypass", False)
        or request.args.get("nocache") == "1"
    )
    try:
        from i18n import select_locale
        loc = select_locale()
        body_html, age_s, gen_ms = (
            (None, None, None) if _hp_bypass
            else db.read_homepage_summary(loc)
        )
        if body_html and age_s is not None and age_s < 30 * 60:
            # The body may be up to 30 minutes old; the CHIP may not be.
            # Re-render just that region at request time. A None result
            # means we could not, so fall through to the live render rather
            # than serve a stale price as current.
            fresh_html = _refresh_xrp_chip(body_html)
            if fresh_html is not None:
                from flask import make_response
                resp = make_response(fresh_html)
                resp.headers["Content-Type"] = "text/html; charset=utf-8"
                resp.headers["X-Homepage-Cache"] = (
                    f"homepage_summary locale={loc} age={int(age_s)}s "
                    f"gen_ms={gen_ms} chip=request-time"
                )
                return resp
    except Exception:
        pass

    pulse = fetch_pulse_cached()
    # Render-time heartbeat for the hidden cached-meta hook that drives the
    # 30s [data-live] panel refresh in templates/index.html. Visible label
    # was removed (was claiming cache-age from a now-removed scan call);
    # backlog item tracks adding an honest freshness indicator.
    _now = datetime.now(timezone.utc)
    timestamp_str = _now.strftime("%Y-%m-%d %H:%M:%S UTC")
    timestamp_iso = _now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cached_age = 0.0

    # Pull from the full ranked index so the homepage's headline AMM stat
    # and Top-pools card match what /pools shows. Without this the homepage
    # used the curated ~19-pool snapshot and visibly disagreed with /pools.
    # 2026-10-24 (Neon egress): the four headline numbers + top-5 come from
    # ONE SQL aggregate (db.read_amm_homepage_stats) instead of pulling all
    # ~30,300 ranked rows (12.8 MB) into this process per render -- the
    # homepage_summary_walker renders `/` 288x/day, 10.5 GB/day for a sum.
    # Same definitions as before (see read_amm_homepage_stats docstring).
    # Falls back to the full snapshot path when PG is unavailable or empty.
    _hp = db.read_amm_homepage_stats(top_n=5) if db.pg_available() else None
    if _hp:
        ranked_pool_count = _hp["pool_count"]
        ranked_total_tvl_usd = _hp["total_tvl_usd"]
        priced_pool_count = _hp["priced_pool_count"]
        ranked_top5 = _annotate_source_tags(_annotate_unverified_brands(_hp["top"]))
        _amm_xrp_total = _hp["amm_xrp"]
        ranked_full = None  # not materialised; _build_xrp_distribution takes the sum
    else:
        ranked_full, _ranked_meta = _ranked_amm_snapshot()
        ranked_full = sorted(
            ranked_full,
            key=lambda r: (
                0 if (r.get("tvl_usd") or 0) > 0 else 1,
                -(r.get("tvl_usd") or 0),
            ),
        )
        ranked_pool_count = len(ranked_full)
        ranked_total_tvl_usd = sum(
            (r.get("tvl_usd") or 0)
            for r in ranked_full
            if r.get("tvl_status") in ("exact", "estimated")
        )
        # Pools whose TVL we can actually price (XRP-side or stablecoin-side
        # reference). The aggregate above silently excludes anything else, so
        # the homepage must disclose the split to stay truth-first.
        priced_pool_count = sum(
            1 for r in ranked_full
            if r.get("tvl_status") in ("exact", "estimated")
            and (r.get("tvl_usd") or 0) > 0
        )
        ranked_top5 = [r for r in ranked_full if (r.get("tvl_usd") or 0) > 0][:5]
        _amm_xrp_total = None

    try:
        # 2026-09-03: switched from fetch_cold_storage_cached (live RPC to
        # public XRPL, ~214/hr walker_node_fallback) to DB-backed read
        # populated by cold_storage_walker every 15 min via LAN rippled.
        from cold_storage import fetch_cold_storage_from_db
        cold = fetch_cold_storage_from_db()
    except Exception:
        cold = None

    # "Where is XRP?" supply constellation — three on-ledger buckets:
    #   - escrowed:  sum of EscrowCreate objects owned by Ripple's ~20
    #                monthly-release accounts (escrow_supply.py). >99%
    #                of all XRP escrow on the ledger; the small non-
    #                Ripple remainder sits inside "Held by wallets."
    #   - amm:       XRP-side of every AMM pool's reserves
    #   - wallets:   100B design supply − the two locked buckets above.
    # The design supply is a known constant; the live total drifts down
    # by ~0.02%/year via transaction-fee burns, well below display rounding.
    xrp_distribution = _build_xrp_distribution(ranked_full, amm_xrp_total=_amm_xrp_total)

    # New-accounts block (docs/NEW_ACCOUNTS_BLOCK_DESIGN_2026-09-25.md):
    # counts from our own-node stream capture, FORWARD-ONLY since
    # new_accounts_walker.TRACKING_SINCE. None hides the block; the
    # pre-render walker picks this up like every other block here.
    try:
        import new_accounts_walker as _naw
        new_accounts = db.read_new_accounts_summary_safe()
        new_accounts_tracking_since = _naw.TRACKING_SINCE
        # Audit #19 (2026-09-27): a "last 7 days" chip over fewer than 7
        # days of data overstates the window. Until 7 full days exist,
        # the chip says "since <tracking date>" instead.
        _since_dt = datetime.strptime(_naw.TRACKING_SINCE, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        new_accounts_7d_window_full = (datetime.now(timezone.utc) - _since_dt).days >= 7
    except Exception:  # noqa: BLE001
        new_accounts, new_accounts_tracking_since = None, None
        new_accounts_7d_window_full = True

    return render_template(
        "index.html",
        new_accounts=new_accounts,
        new_accounts_tracking_since=new_accounts_tracking_since,
        new_accounts_7d_window_full=new_accounts_7d_window_full,
        timestamp_str=timestamp_str,
        timestamp_iso=timestamp_iso,
        cached_age=cached_age,
        pulse=pulse,
        ranked_top5=ranked_top5,
        ranked_pool_count=ranked_pool_count,
        priced_pool_count=priced_pool_count,
        ranked_total_tvl_usd=ranked_total_tvl_usd,
        recent_whales=_recent_whale_events(limit=3),
        whales_snapshot_at=_whales_snapshot_label(),
        top_tokens=_top_tokens_recent(limit=5),
        cold_storage=cold,
        xrp_distribution=xrp_distribution,
        changes_strip=_latest_changes_strip(),
        # 2027-01-01 TVL correction: a one-line pointer beside the TVL
        # figure, linking to the full note on /pools. Same self-expiring
        # list, so both surfaces drop off together rather than one
        # outliving the other.
        pools_corrections=_visible_pools_corrections(),
    )


@app.route("/lookup")
def lookup():
    """Legacy AMM-pool finder. The homepage form was retired during the
    landing-page redesign — anyone hitting /lookup directly gets sent to
    the pool browser, which subsumes the use case."""
    return redirect(url_for("pools"), code=302)


def _compute_tvl_shares(pools, top_n=5):
    """Compute donut-chart segments: top N pools + 'Other' bucket, with
    cumulative percentage offsets so each SVG arc starts where the previous
    one ended."""
    if not pools:
        return []
    total = sum(p["total_tvl_usd"] for p in pools)
    if total <= 0:
        return []
    palette = ["#22d3ee", "#3b82f6", "#a855f7", "#ec4899", "#f59e0b", "#5a6680"]
    shares = []
    cum = 0.0
    for i, p in enumerate(pools[:top_n]):
        share = p["total_tvl_usd"] / total
        shares.append({
            "label": p["pair"],
            "tvl": p["total_tvl_usd"],
            "pct": round(share * 100, 2),
            "color": palette[i],
            "offset_pct": round(cum * 100, 2),
        })
        cum += share
    other_total = sum(p["total_tvl_usd"] for p in pools[top_n:])
    if other_total > 0:
        shares.append({
            "label": "Other",
            "tvl": other_total,
            "pct": round((other_total / total) * 100, 2),
            "color": palette[-1],
            "offset_pct": round(cum * 100, 2),
        })
    return shares


def _tier_pools(pools):
    """Split pools into Featured / Top-by-TVL / Other based on whether the
    token's issuer is in named_accounts.json. The pool list as returned
    by scan_all_pools_cached() is already sorted by total_tvl_usd desc."""
    from amm_scan_pools import KNOWN_TOKENS
    named = _load_named_accounts_dict()
    name_to_token = {t["name"]: t for t in KNOWN_TOKENS}

    enriched = []
    for p in pools:
        parts = p["pair"].split("/")
        token_name = parts[1] if len(parts) == 2 else p["pair"]
        token = name_to_token.get(token_name) or {}
        issuer = token.get("issuer")
        named_entry = named.get(issuer) if issuer else None
        ep = dict(p)
        ep["token_name"] = token_name
        ep["token_category"] = token.get("category")
        ep["token_issuer"] = issuer
        ep["named_label"] = (named_entry or {}).get("name")
        ep["is_featured"] = bool(named_entry)
        enriched.append(ep)

    featured = [p for p in enriched if p["is_featured"]]
    rest = [p for p in enriched if not p["is_featured"]]
    top = rest[:10]
    other = rest[10:]
    return featured, top, other, enriched


@app.route("/v2")
def v2_preview():
    """Legacy preview route. The v2 design was promoted to / so /v2 just
    redirects to keep old links working."""
    return redirect(url_for("index"), code=301)


def _safe_load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def _safe_count_table(db_path, table):
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return None


def _file_age_seconds(path):
    if not os.path.exists(path):
        return None
    return max(0, int(datetime.now().timestamp() - os.path.getmtime(path)))


def _tail_lines(path, n=8):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = min(size, 8192)
            f.seek(size - block)
            data = f.read().decode("utf-8", errors="replace")
        return data.splitlines()[-n:]
    except Exception:
        return []


def _humanize_seconds(s):
    if s is None:
        return "—"
    # Clamp clock-skew negatives. Workers on a host whose clock is ahead
    # of the Flask host will produce timestamps "in the future" — that's
    # not a freshness problem, it's a clock-skew artifact. Show as "0s".
    if s < 0:
        s = 0
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h {m}m"


def _iso_to_age_seconds(iso_str):
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return None


def _max_event_ts_localfirst():
    """Latest events.ts honoring the same local-first preference the
    substrate row counts use: read local SQLite when present (authoritative
    on the Mac), otherwise fall back to the mirrored Neon table. Without
    this, a temporarily unreachable Neon would leave Card 5 falsely "idle"
    even while local writes are landing every minute.
    """
    if os.path.exists(EVENTS_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT MAX(ts) FROM events").fetchone()
                if row and row[0] is not None:
                    return int(row[0])
            finally:
                conn.close()
        except Exception:
            pass
    try:
        return db.read_max_event_ts()
    except Exception:
        return None


def _health_degrade_state():
    """Read every freshness signal once and derive scan/stream/mirror
    liveness + the overall degrade flag.

    PG + local-file reads only — no XRPL RPC — so `/healthz` and
    `/api/health` can call this without burning the pulse helper on every
    monitor poll. `/health` calls the same function for its UI booleans,
    which guarantees the human page and the machine endpoints can never
    report different degrade states for the same request.
    """
    now = int(time.time())

    pg_hb = db.read_heartbeat_prefix("xrpl_stream")
    pg_hb_age = max(0, now - pg_hb["ts"]) if pg_hb else None

    last_event_ts = _max_event_ts_localfirst()
    pg_events_age = max(0, now - last_event_ts) if last_event_ts else None

    ranker_hb = db.read_heartbeat("amm_ranker")
    ranker_hb_age = max(0, now - ranker_hb["ts"]) if ranker_hb else None

    scan_state = _safe_load_json(SCAN_STATE_PATH) or {}
    stream_state = _safe_load_json(STREAM_STATE_PATH) or {}
    ranker_extra = (ranker_hb.get("extra") if isinstance(ranker_hb, dict) else None) or {}
    scan_finished = scan_state.get("finished_at") or ranker_extra.get("finished_at")
    scan_log_age = _file_age_seconds(SCAN_LOG_PATH)
    stream_log_age = _file_age_seconds(STREAM_LOG_PATH)

    scan_alive_local = scan_finished is None and (scan_log_age or 999) < 300
    ranker_alive_remote = ranker_hb_age is not None and ranker_hb_age < 21600
    scan_alive = scan_alive_local or ranker_alive_remote

    stream_alive_local = (stream_log_age or 999) < 600
    stream_alive_remote = pg_hb_age is not None and pg_hb_age < 900
    stream_alive = stream_alive_local or stream_alive_remote

    mirror_threshold = int(os.environ.get("MIRROR_DEGRADED_AGE_SEC", "18000"))
    mirror_alive = ranker_hb_age is not None and ranker_hb_age < mirror_threshold

    overall = "ok" if scan_alive and stream_alive and mirror_alive else "degraded"
    status_code = 503 if overall == "degraded" else 200

    return {
        "overall": overall,
        "status_code": status_code,
        "scan_alive": scan_alive,
        "stream_alive": stream_alive,
        "mirror_alive": mirror_alive,
        "pg_hb": pg_hb,
        "pg_hb_age": pg_hb_age,
        "last_event_ts": last_event_ts,
        "pg_events_age": pg_events_age,
        "ranker_hb": ranker_hb,
        "ranker_hb_age": ranker_hb_age,
        "scan_state": scan_state,
        "stream_state": stream_state,
        "scan_finished": scan_finished,
        "scan_log_age": scan_log_age,
        "stream_log_age": stream_log_age,
        "mirror_threshold": mirror_threshold,
    }


def _stored_data_state(pg_events_age):
    """Card 5 ("Stored data") freshness state.

    Anchors on `pg_events_age` (last events row's ts vs now) — Card 3
    watches the stream heartbeat, Card 5 watches whether the stream's
    output is actually landing on disk. Distinct signals: a stream whose
    WebSocket is alive but whose DB writes are silently failing would
    leave Card 3 green and grow `pg_events_age` indefinitely.

    Thresholds calibrated against 7-day write cadence in events.db
    (avg gap 88s, max legitimate quiet-period gap ~40m): 1h ok comfortably
    above normal idle, 6h matches the ranker-alive ceiling used elsewhere.
    """
    if pg_events_age is None:
        return "idle"
    if pg_events_age < 3600:
        return "ok"
    if pg_events_age < 21600:
        return "warn"
    return "err"


@app.route("/health")
def health():
    """Operational status page for the background workers.

    Public on purpose — the project's trust positioning says we publish
    real metrics about real infrastructure. Anyone can see whether the
    bootstrap scan is making progress, whether the live watcher is
    catching transactions, and how much data has accumulated.
    """
    # Cross-machine truth: workers on the Mac dual-write heartbeats + ranked
    # snapshots to Neon, so prod (Render) — which has none of the Mac's JSON
    # files — can still report real state. The shared `_health_degrade_state`
    # helper performs every freshness read once so /health (human UI) and
    # /healthz (monitor JSON) can never disagree about the degrade verdict.
    state = _health_degrade_state()
    scan_state = state["scan_state"]
    stream_state = state["stream_state"]
    pg_hb = state["pg_hb"]
    pg_hb_age = state["pg_hb_age"]
    pg_hb_extra = (pg_hb.get("extra") if isinstance(pg_hb, dict) else None) or {}
    last_event_ts = state["last_event_ts"]
    pg_events_age = state["pg_events_age"]
    ranker_hb = state["ranker_hb"]
    ranker_hb_age = state["ranker_hb_age"]
    ranker_hb_extra = (ranker_hb.get("extra") if isinstance(ranker_hb, dict) else None) or {}
    scan_finished = state["scan_finished"]
    scan_log_age = state["scan_log_age"]
    stream_log_age = state["stream_log_age"]
    scan_alive = state["scan_alive"]
    stream_alive = state["stream_alive"]
    mirror_alive = state["mirror_alive"]
    mirror_threshold = state["mirror_threshold"]
    overall = state["overall"]
    status_code = state["status_code"]
    mirror_last_success_age = ranker_hb_age

    scan_started = scan_state.get("started_at") or ranker_hb_extra.get("started_at")
    scan_uptime = _iso_to_age_seconds(scan_started)
    scan_pages = scan_state.get("pages", 0)
    scan_rate = round(scan_pages / scan_uptime, 2) if scan_uptime else None

    stream_started = stream_state.get("started_at") or pg_hb_extra.get("started_at")
    stream_uptime = _iso_to_age_seconds(stream_started)

    amm_index = _safe_load_json(AMM_INDEX_PATH) or []
    amms_in_index = len(amm_index) if isinstance(amm_index, list) and amm_index \
        else ranker_hb_extra.get("indexed_count")

    # Bootstrap-scan freshness: amm_index.json is the full-crawl snapshot that
    # xrpl_stream.py extends incrementally. The bootstrap re-scan isn't on a
    # launchd timer (intentional — it's a multi-hour walk of the entire ledger
    # AMM space), so stream-driven discovery is the canonical path. Surfacing
    # the index file's age lets visitors see when the last full reconciliation
    # ran, so silent stream-filter drops would become visible as the gap grows.
    bootstrap_age_sec = _file_age_seconds(AMM_INDEX_PATH)

    # On hosts without local bootstrap-scanner state (Render), the tech block
    # used to show pages/objects/scan-rate as 0/—, which read as a stuck
    # worker even though the ranker cron was keeping a 29k-pool catalogue
    # fresh (2026-05-13 audit). When mode == "ranker", the template surfaces
    # ranker cadence instead of scanner counters. com.charliebruce.xrpldashboard.rank_amms
    # runs every 3600s (verified via `launchctl print`).
    scan_mode = "scanner" if scan_state else "ranker"
    ranker_next_in = (
        max(0, 3600 - ranker_hb_age) if ranker_hb_age is not None else None
    )

    # Pool tracker is "finished" (catalogue available) whenever the ranker
    # has produced a snapshot — even if this host has no local scan state.
    pool_finished = scan_finished is not None or (
        ranker_hb is not None and (amms_in_index or 0) > 0
    )
    # Catalogue exists but the worker hasn't touched it recently. The page
    # used to render this as a healthy "ready" badge with an "all systems
    # normal" banner, which lies if the ranker has been silent for hours.
    pool_stale = pool_finished and not scan_alive

    stored_state = _stored_data_state(pg_events_age)

    pulse = fetch_pulse_cached()

    rendered = render_template(
        "health.html",
        overall=overall,
        pulse=pulse,
        scan={
            "alive": scan_alive,
            "finished": pool_finished,
            "stale": pool_stale,
            "mode": scan_mode,
            "uptime": _humanize_seconds(scan_uptime),
            "pages": scan_pages,
            "objects_scanned": scan_state.get("raw_objects_scanned", 0),
            "rate": scan_rate,
            "ledger_index": scan_state.get("ledger_index"),
            "log_age": _humanize_seconds(scan_log_age if scan_log_age is not None else ranker_hb_age),
            "ranker_age": _humanize_seconds(ranker_hb_age) if ranker_hb_age is not None else None,
            "ranker_next_in": _humanize_seconds(ranker_next_in) if ranker_next_in else None,
            "amms_in_index": amms_in_index,
            "snapshot_at": _pools_snapshot_label(),
            "bootstrap_age": _humanize_seconds(bootstrap_age_sec),
            "bootstrap_age_sec": bootstrap_age_sec,
        },
        stream={
            "alive": stream_alive,
            "uptime": _humanize_seconds(stream_uptime),
            "txns_seen": stream_state.get("txns_seen") or (pg_hb.get("txns_seen") if pg_hb else 0) or 0,
            "amm_creates": stream_state.get("amm_creates_seen") or pg_hb_extra.get("amm_creates_seen", 0) or 0,
            "whale_events": stream_state.get("whale_events_seen") or pg_hb_extra.get("whale_events_seen", 0) or 0,
            "token_events": stream_state.get("token_events_seen") or pg_hb_extra.get("token_events_seen", 0) or 0,
            "new_tokens": stream_state.get("new_tokens_seen") or pg_hb_extra.get("new_tokens_seen", 0) or 0,
            "last_ledger": stream_state.get("last_ledger_index") or (pg_hb.get("last_ledger") if pg_hb else None),
            "log_age": _humanize_seconds(
                pg_events_age if pg_events_age is not None
                else (stream_log_age if stream_log_age is not None else pg_hb_age)
            ),
            "seen_tokens_count": len(stream_state.get("seen_tokens", []) or []),
        },
        mirror={
            "alive": mirror_alive,
            "last_success_age": _humanize_seconds(mirror_last_success_age) if mirror_last_success_age is not None else None,
            "last_success_age_sec": mirror_last_success_age,
            "threshold": _humanize_seconds(mirror_threshold),
            "threshold_sec": mirror_threshold,
        },
        substrate={
            # Prefer local SQLite (authoritative on the Mac). On Render the
            # files don't exist, so fall back to the mirrored Neon tables —
            # otherwise the page renders "—" and looks broken.
            "events_rows": (
                _safe_count_table(EVENTS_DB_PATH, "events")
                if os.path.exists(EVENTS_DB_PATH)
                else (db.count_table("events") if db.pg_available() else None)
            ),
            "volumes_rows": (
                _safe_count_table(VOLUMES_DB_PATH, "token_volume")
                if os.path.exists(VOLUMES_DB_PATH)
                else (db.count_table("token_volume") if db.pg_available() else None)
            ),
            # Row counts alone are cumulative — they only grow, so a frozen
            # write path leaves the card visually identical. `stored_state`
            # is anchored on `pg_events_age` so a stream that's silently
            # failing to land rows downgrades this card even while Card 3
            # (stream heartbeat) still reads alive.
            "stored_state": stored_state,
            "events_age": _humanize_seconds(pg_events_age),
            "events_age_sec": pg_events_age,
        },
        recent_log=_tail_lines(STREAM_LOG_PATH, n=8),
    )
    # 2026-09-11 Charlie ruling: /health (human page) always returns 200 —
    # external monitors (UptimeRobot, etc.) shouldn't page on our own
    # backup/degrade windows. The visible page still surfaces the degrade
    # state; the machine endpoints (/healthz, /api/health) retain their
    # native status_code (503 on degrade) so INTERNAL monitors like
    # BetterStack can still page correctly. Signal degrade in headers
    # for scripts + surface it in the HTML for humans.
    from flask import make_response
    resp = make_response(rendered, 200)
    if state.get("overall") == "degraded":
        resp.headers["X-Health-Overall"] = "degraded"
        resp.headers["X-Health-Note"] = (
            "returned HTTP 200 by policy; see /healthz for machine "
            "status (503 on degrade); page body shows degrade detail"
        )
    else:
        resp.headers["X-Health-Overall"] = "ok"
    return resp


@ttl_cache(seconds=60)
def _load_named_accounts_dict():
    return _safe_load_json(NAMED_ACCOUNTS_PATH) or {}


@ttl_cache(seconds=300)
def _watch_everything_accounts():
    """Accounts explicitly opted into "watch everything" — exempt from the
    /whales amount tier so EVERY tx they touch surfaces regardless of size
    (Charlie 2026-09-27). Default: EMPTY — no account is exempt, so the tier
    gate applies to all `tagged` rows. Opt-in is a named_accounts.json entry
    with "watch_everything": true (first-party, hand-curated only; a
    self-described/toml label can never set it). Returns a set of addresses.
    """
    out = set()
    named = _load_named_accounts_dict()
    if isinstance(named, dict):
        for addr, info in named.items():
            if isinstance(info, dict) and info.get("watch_everything") is True:
                out.add(addr)
    return out


@ttl_cache(seconds=3600)
def _load_continent_map():
    """ISO-3166 alpha-2 → continent (UN M49 5-region + Antarctica).
    Cloudflare special codes (T1 Tor, ? no header) are handled by the
    caller — this map only covers real ISO codes."""
    raw = _safe_load_json(ISO_CONTINENT_PATH) or {}
    return {k: v for k, v in raw.items() if len(k) == 2 and k.isupper()}


def _continent_aggregate(country_rows):
    """Fold a (country, views, uniques) breakdown into a continent
    breakdown. `country_rows` is what read_country_breakdown returns
    with a high limit (so the aggregate covers ALL origins, not just
    the top-10 table). Tor exit nodes (T1) and rows with no CF header
    (?) are bucketed as 'Unknown' — they're real people but their
    physical continent is unknowable from the data we have. Returned
    list is sorted by uniques desc."""
    cmap = _load_continent_map()
    agg = {}
    for country, views, uniques in country_rows:
        continent = cmap.get(country) if country else None
        if not continent:
            continent = "Unknown"
        entry = agg.setdefault(continent, {"views": 0, "uniques": 0})
        entry["views"] += int(views or 0)
        entry["uniques"] += int(uniques or 0)
    return sorted(
        [(c, v["views"], v["uniques"]) for c, v in agg.items()],
        key=lambda r: -r[2],
    )


@ttl_cache(seconds=300)
def _load_d1_hero_snapshot():
    """Spec-locked D1 v5 hero data (Fable's numbers table).

    Regenerated by scripts/gen_d1_hero_snapshot.py from Charlie's paired
    scratch/ files after each spec version. Prod reads this instead of
    live-computing so the render matches the review numbers exactly. The
    30-day walker re-anchor triggers the next regen against fresh volume
    aggregates.
    """
    return _safe_load_json(D1_HERO_SNAPSHOT_PATH) or {}


@ttl_cache(seconds=60)
def _load_token_names_dict():
    """Build {(currency_hex, issuer): entry} for fast lookup.

    Suppression and trust labelling are delegated to token_label, which is
    pure and unit-tested. Entries tagged `TODO_curation_pass` are still
    excluded (unchanged), and so are entries carrying an explicit
    `suppressed` reason.

    WHY THIS CHANGED (2026-10-16). This function previously excluded ONLY
    `verified_via == "TODO_curation_pass"`. An entry with NO `verified_via`
    field at all fell straight through and rendered — the opposite of the
    policy the old docstring quoted. 14 freshly-walked MPT entries had no
    `verified_via`, so committing them as data would have published 5
    Ripple-RLUSD lookalikes, 2 XRP lookalikes and 5 self-declared test
    tokens under curated-looking names.

    Each surviving entry gets `_trust_label` attached: the exact string a
    surface appends to the display name, or None for "render as before".
    Computed once here rather than at every call site so no surface can forget
    it. Untagged entries get None, which keeps the ~286 entries that have
    no `tier` behaving exactly as they do today — this change is scoped to
    the 14 reviewed entries.
    """
    raw = _safe_load_json(TOKEN_NAMES_PATH) or {}
    out = {}
    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        should_render, label = token_label.render_decision(entry)
        if not should_render:
            continue
        entry["_trust_label"] = label
        # The ONE string every surface renders. currency_display stays
        # pristine: _resolve_display_label_to_hex matches on it to resolve
        # shareable /token/<ticker>/<issuer> URLs.
        # SHORT TAGS IN EVERY LIST/ROW CONTEXT (2026-11-22). All nine consumers
        # of this field are lists or rows -- /tokens rows, the 30d hero, trades,
        # whale/trustline event rows, the inferred-label lookup, labels.json and
        # the wallet issuance list -- and three emit it as a JSON "display"/
        # "label" field. A provenance SENTENCE there both overflows (wallet and
        # event rows measured 40 chars against a ~38-char phone row) and changes
        # a machine-readable field. The full sentence belongs only on a token's
        # own page and in a key, neither of which reads this field.
        entry["display_labelled"] = token_label.display_labelled(entry, short=True)
        out[(entry.get("currency_hex"), entry.get("issuer"))] = entry
    return out


def _short_addr(addr):
    if not addr:
        return None
    return f"{addr[:6]}…{addr[-4:]}" if len(addr) > 14 else addr


def _format_xrp_price(p):
    """Render an XRP-per-token price as a short string across the full
    magnitude range we see on /tokens (5e-8 dust → 56,000+ for wrapped BTC).
    Returns None when price is missing so the template can branch on it."""
    if p is None:
        return None
    try:
        pf = float(p)
    except (TypeError, ValueError):
        return None
    if pf >= 1000:
        return f"{pf:,.0f}"
    if pf >= 1:
        return f"{pf:,.4f}".rstrip("0").rstrip(".")
    if pf >= 0.0001:
        return f"{pf:.6f}".rstrip("0").rstrip(".")
    # Below 0.0001 XRP — scientific avoids a long string of leading zeros.
    return f"{pf:.3g}"


def _disambiguate_labels(parties):
    """Given [(label, addr), ...], append a 6-char address tail to any
    label that appears more than once in the row — so Binance → Binance
    (hot → cold) reads as Binance · …xxxxxx → Binance · …yyyyyy instead
    of an apparent self-send. Generalizes to any N-party row. Returns
    the adjusted label list in input order; unlabeled entries pass
    through untouched."""
    counts = {}
    for lbl, _addr in parties:
        if lbl:
            counts[lbl] = counts.get(lbl, 0) + 1
    out = []
    for lbl, addr in parties:
        if lbl and counts.get(lbl, 0) > 1 and addr and len(addr) >= 6:
            out.append(f"{lbl} · …{addr[-6:]}")
        else:
            out.append(lbl)
    return out


def _decode_currency_hex(hex_str):
    """Delegates to token_naming.decode_currency — single source of truth
    across /tokens, /token detail, /whales, /check, /wallet. Returns the
    ASCII name on clean decode or None for short-code/junk paths so the
    caller can render its own fallback (truncated hex or "?")."""
    from token_naming import decode_currency
    if not hex_str or len(hex_str) != 40:
        return None
    d = decode_currency(hex_str)
    return d["display"] if d["kind"] == "decoded" else None


def _format_xrp(drops):
    if drops is None:
        return None
    return f"{drops / 1_000_000:,.2f} XRP"


def _format_token_amount(value, currency_display):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return f"? {currency_display}"
    if v >= 1000:
        return f"{v:,.2f} {currency_display}"
    if v >= 1:
        return f"{v:,.4f} {currency_display}"
    return f"{v:.8f} {currency_display}"


def _resolve_event(row, named_accounts, token_names, tier_lookup=None):
    """Turn a sqlite events row into a dict ready for the template.

    Falls back to raw_json when the dedicated columns are sparse — handles
    cases like RLUSD payments where the tx field is `DeliverMax`, not
    `Amount`, so the writer left currency/issuer NULL.

    tier_lookup (Part C item 3, TOKEN axis): optional dict from
    shared_tier_verifier.resolve_all_map() keyed by "CURRENCY|ISSUER" ->
    canonical tier string. When present, event dict gains `token_tier`
    + `token_tier_display` for the transferred token so /whales can
    render a tier badge with the same vocabulary as /tokens. Callers
    build the dict once per request outside the loop.
    """
    (tx_hash, ledger_index, ts, etype, from_addr, to_addr,
     amount_drops, currency, issuer, raw_json) = row

    raw = {}
    try:
        raw = json.loads(raw_json) if raw_json else {}
    except Exception:
        pass
    tx = raw.get("transaction") or raw.get("tx_json") or {}
    delivered = (raw.get("meta") or {}).get("delivered_amount")

    amount_obj = delivered if delivered is not None else (
        tx.get("Amount") or tx.get("DeliverMax")
    )

    amount_display = None
    if isinstance(amount_obj, str):
        try:
            amount_display = _format_xrp(int(amount_obj))
        except ValueError:
            pass
    elif isinstance(amount_obj, dict):
        cur = amount_obj.get("currency")
        iss = amount_obj.get("issuer")
        val = amount_obj.get("value")
        token = token_names.get((cur, iss))
        # NEW-1 (2026-09-06): ticker-collision guard on the whales row.
        # A trustline set on "USDT" from a non-Tether issuer no longer
        # shows a bare "USDT" — it renders "USDT (rXXX… — not Tether)"
        # so a reader scanning the whales list can't miss the collision.
        from token_naming import resolve_display as _rd
        _col = _rd(cur, iss)
        if _col.get("collision"):
            cur_disp = _col["display"]
        else:
            cur_disp = (token or {}).get("display_labelled") or (
                    token or {}).get("currency_display") or (
                (cur[:6] + "…") if cur and len(cur) > 6 else cur
            ) or "?"
        amount_display = _format_token_amount(val, cur_disp)
        currency = currency or cur
        issuer = issuer or iss
    elif amount_drops is not None:
        amount_display = _format_xrp(amount_drops)

    if etype == "trustset" and amount_display is None:
        token = token_names.get((currency, issuer)) if (currency and issuer) else None
        # Same collision guard on trustline-open rows — the trustline
        # kind is exactly where a scam collision hurts most (the row
        # says "opened trustline → USDT" and the user has to know
        # the issuer isn't Tether).
        from token_naming import resolve_display as _rd
        _col = _rd(currency, issuer) if (currency and issuer) else {"collision": None, "display": None}
        if _col.get("collision"):
            cur_disp = _col["display"]
        else:
            cur_disp = (token or {}).get("display_labelled") or (
                    token or {}).get("currency_display") or (
                (currency[:6] + "…") if currency and len(currency) > 6 else currency
            ) or "?"
        amount_display = f"trustline → {cur_disp}"

    # tx_type surfacing (2026-09-06, ship for the "TAGGED USDT · —" case).
    # Extract the actual XRPL TransactionType from raw_json so the badge can
    # say "CheckCreate" vs "Payment" vs "AMMDeposit" etc. — a tagged row on a
    # Check no longer looks like a broken Payment. For non-Payment types
    # whose "amount" isn't a Payment.Amount, extract the promise-shaped
    # field (SendMax for Checks, LimitAmount for TrustSets) so the row
    # explains itself instead of rendering "—".
    tx_type = tx.get("TransactionType") if isinstance(tx, dict) else None
    if amount_display is None and tx_type == "CheckCreate":
        send_max = tx.get("SendMax")
        if isinstance(send_max, str):
            try:
                amount_display = f"up to {_format_xrp(int(send_max))} (Check)"
            except ValueError:
                pass
        elif isinstance(send_max, dict):
            cur = send_max.get("currency")
            iss = send_max.get("issuer")
            val = send_max.get("value")
            token = token_names.get((cur, iss))
            cur_disp = (token or {}).get("display_labelled") or (
                    token or {}).get("currency_display") or (
                (cur[:6] + "…") if cur and len(cur) > 6 else cur
            ) or "?"
            amount_display = f"up to {_format_token_amount(val, cur_disp)} (Check)"

    if amount_display is None:
        amount_display = "—"

    def _label(addr):
        info = named_accounts.get(addr) if addr else None
        return (info or {}).get("name")

    def _attested_domain(addr):
        info = named_accounts.get(addr) if addr else None
        if not info or info.get("_source") != "toml":
            return None
        extra = info.get("_extra") or {}
        return extra.get("domain")

    age_seconds = max(0, int(time.time() - ts))
    type_labels = {
        "large_xfer": "whale",
        "tagged":     "tagged",
        "trustset":   "trustline",
    }
    # Reader-facing pill category. 'tagged' is DB shorthand for "named
    # account touched this tx"; 'watchlist' is what a first-time visitor
    # can parse. Kept as its own field so /whales' existing badge (which
    # still renders type_display) is untouched by this homepage change.
    row_type_pill = {
        "large_xfer": "whale",
        "tagged":     "watchlist",
    }.get(etype)

    from_label_raw = _label(from_addr)
    to_label_raw = _label(to_addr)
    from_label, to_label = _disambiguate_labels([
        (from_label_raw, from_addr),
        (to_label_raw, to_addr),
    ])

    # Label provenance (Charlie 2026-09-27): a toml/self-attested label is
    # NOT a first-party fact — the account owner published it. Surface the
    # existing self-described vocabulary (same as /wallet + /tokens) so a
    # reader sees "self-described · source: <domain> toml" instead of a plain
    # name. Only the toml source maps to self-described; curated file entries
    # and xrpscan reference labels keep their own tiering elsewhere.
    def _label_provenance(addr):
        info = named_accounts.get(addr) if addr else None
        if not isinstance(info, dict):
            return None, None
        src = info.get("_source")
        if src == "toml":
            dom = (info.get("_extra") or {}).get("domain")
            return "self-described", (f"{dom} toml" if dom else "toml")
        return None, None
    from_label_tier, from_label_source = _label_provenance(from_addr)
    to_label_tier, to_label_source = _label_provenance(to_addr)

    # Third-party attributed wallets (owner ruling 2026-10-10). These are
    # attributed by an explorer's curation or a research site's
    # reconciliation — neither our curation nor the subject's own
    # attestation — and named in NO filing. So the third party's NAMES are
    # never published: the row keeps its bare short address and carries the
    # group's attribution string, which is the whole evidentiary claim.
    # Same table the /institutional card reads, so the two surfaces cannot
    # drift apart.
    from_attribution, from_attribution_url = \
        institutional_treasuries.attribution_for(from_addr)
    to_attribution, to_attribution_url = \
        institutional_treasuries.attribution_for(to_addr)

    # 2026-09-10 Part C item 3 (TOKEN axis): tier of the transferred
    # token, if this event has a token (bare XRP transfers have None).
    # tier_lookup contains canonical + ASCII-alias keys per
    # shared_tier_verifier.resolve_all_map, so either currency form works.
    _token_tier = None
    _token_tier_display = None
    if tier_lookup and currency and issuer:
        _cx_up = currency.upper() if currency else ""
        _raw = (tier_lookup.get(f"{_cx_up}|{issuer}")
                or tier_lookup.get(f"{currency}|{issuer}"))
        if _raw and _raw != shared_tier_verifier.TIER_UNKNOWN:
            _token_tier = _raw
            _token_tier_display = shared_tier_verifier.title_case_tier(_raw)

    # 2026-09-10 Part C item 4 (ADDRESS axis): sender + receiver badges
    # from check_data.address_badge — named-account name, address tier
    # (higher of own-standing + best-token-tier), OFAC sanctions flag,
    # attested domain. Fast: cached OFAC + cached tier_lookup + in-memory
    # named_accounts. No per-request network I/O.
    from check_data import address_badge as _addr_badge
    _from_badge = _addr_badge(from_addr, named_accounts=named_accounts,
                              tier_lookup=tier_lookup) if from_addr else {}
    _to_badge = _addr_badge(to_addr, named_accounts=named_accounts,
                            tier_lookup=tier_lookup) if to_addr else {}

    return {
        "tx_hash": tx_hash,
        "tx_hash_short": (tx_hash[:10] + "…") if tx_hash else "?",
        "ledger": ledger_index,
        "age": _humanize_seconds(age_seconds),
        "type": etype,
        "type_display": type_labels.get(etype, etype),
        # tx_type = XRPL TransactionType extracted from raw_json at render
        # time; rendered as a small pill next to the type_display badge so
        # a "TAGGED" row also shows "CheckCreate" / "Payment" / "AMMDeposit"
        # etc. Independent of the site's own event-class taxonomy above.
        "tx_type": tx_type,
        "from_addr": from_addr,
        "from_addr_short": _short_addr(from_addr),
        "from_label": from_label,
        "from_label_tier": from_label_tier,
        "from_label_source": from_label_source,
        "from_attribution": from_attribution,
        "from_attribution_url": from_attribution_url,
        "from_attested_domain": _attested_domain(from_addr),
        "to_addr": to_addr,
        "to_addr_short": _short_addr(to_addr),
        "to_label": to_label,
        "to_label_tier": to_label_tier,
        "to_label_source": to_label_source,
        "to_attribution": to_attribution,
        "to_attribution_url": to_attribution_url,
        "to_attested_domain": _attested_domain(to_addr),
        "amount_display": amount_display,
        "row_type_pill": row_type_pill,
        "xrpscan_url": f"https://xrpscan.com/tx/{tx_hash}" if tx_hash else None,
        # Part C item 3 (TOKEN axis): tier for the transferred token
        # (None if no token — e.g., bare XRP transfer or unknown pair).
        "token_tier": _token_tier,
        "token_tier_display": _token_tier_display,
        # Part C item 4 (ADDRESS axis): sender + receiver badges — same
        # vocabulary as /token + /check for the same subject. Sanctions
        # flag cross-cuts the tier (sanctioned addresses render red
        # regardless of tier). Sender/receiver name already exposed via
        # from_label/to_label above (retained for backcompat).
        "from_address_tier": _from_badge.get("address_tier"),
        "from_address_tier_display": _from_badge.get("address_tier_display"),
        "from_ofac_sanctioned": _from_badge.get("ofac_sanctioned", False),
        "to_address_tier": _to_badge.get("address_tier"),
        "to_address_tier_display": _to_badge.get("address_tier_display"),
        "to_ofac_sanctioned": _to_badge.get("ofac_sanctioned", False),
    }


@app.route("/whales")
def whales():
    """Public stream of large XRP moves and watchlisted-account activity.

    Source: events.db (xrpl_stream.py whale_handler). Read-only sqlite
    open so the live writer is never blocked.
    """
    filter_type = (request.args.get("type") or "").strip().lower()
    valid_types = {"large_xfer", "tagged", "trustset"}
    if filter_type not in valid_types:
        filter_type = ""

    # Tier filter — SQL pre-filter only knows about `amount_drops`. Tagged
    # events whose Amount is a token live with amount_drops=NULL, so they
    # slip past the SQL gate and get sized in Python below via price_oracle.
    tier_map = {
        "1m":   ("≥1M XRP",   1_000_000 * 1_000_000),
        "100k": ("≥100K XRP",   100_000 * 1_000_000),
        "50k":  ("≥50K XRP",     50_000 * 1_000_000),
    }
    # Default tier = 100k to match the page's meta description and the audience's
    # intuition of "whale" (a 1M-XRP default surfaced ≥1M only, leaving the
    # 100K-1M band invisible unless explicitly opted into via ?tier=100k —
    # which contradicted the "every payment over 100,000 XRP" meta copy).
    tier = (request.args.get("tier") or "100k").strip().lower()
    if tier not in tier_map:
        tier = "100k"
    tier_label, tier_drops = tier_map[tier]

    # TEMPORARY FLEET BLOCK — revert when CF Managed Challenge is live on /whales.
    # Fingerprint: IL country + Chrome/142 UA = rotating residential proxy fleet
    # confirmed 2026-07-22 (2,036 unique IPs, single UA string, 3am-7am IDT cron).
    # Retry-After: 86400 tells well-behaved scrapers to back off 24h; evidence of
    # compliance lands in whales_cache_daily.blocked each morning.
    _req_country = request.headers.get("CF-IPCountry", "")
    _req_ua = request.headers.get("User-Agent", "")
    if _req_country == "IL" and "Chrome/142" in _req_ua:
        with _WHALES_CACHE_LOCK:
            _WHALES_CACHE_STATS["blocked"] += 1
        _maybe_flush_whales_receipts(force=True)
        return Response("", status=429, headers={"Retry-After": "86400"})

    # 60s in-process cache — closed 12-bucket key space, see module-level
    # _WHALES_CACHE comment. Lookup happens after normalization so the key
    # is guaranteed to be one of the 12 legit tuples regardless of what
    # the client sent. Hit path returns the cached response body directly;
    # miss path continues into the render logic below and caches at return.
    _whales_cache_key = (tier, filter_type)
    _whales_now = time.time()
    _whales_serve_stale = False
    _cached_body = None
    if not getattr(_CACHE_REBUILD_LOCAL, "bypass", False):
        with _WHALES_CACHE_LOCK:
            _cached_entry = _WHALES_CACHE.get(_whales_cache_key)
            if _cached_entry:
                _cached_body = _cached_entry[1]
                if _cached_entry[0] > _whales_now:
                    _WHALES_CACHE_STATS["hits"] += 1
                # Charlie ruling 2026-09-21 (item 4): stretch the SWR
                # stale ceiling to 30 min so 5-19s cold-miss rebuilds
                # don't happen on every second visitor. Prior behavior
                # returned the stale body only within the 60s TTL,
                # which meant a slow rebuild + slow next visitor. Now
                # any body ≤ CEILING_S old serves instantly.
                elif (_whales_now - _cached_entry[0]) < _WHALES_CACHE_STALE_CEILING_S:
                    _WHALES_CACHE_STATS["stale_serves"] += 1
                    _whales_serve_stale = True
                else:
                    # Body older than the ceiling — treat as no cache.
                    _cached_body = None
    if _cached_body is not None:
        if _whales_serve_stale:
            _trigger_whales_rebuild(tier, filter_type)
        _maybe_flush_whales_receipts(force=False)
        return _cached_body

    # Charlie ruling 2026-09-21 Mon PM (item /whales performance):
    # walker-written PG summary is the sub-ms cold-render path.
    # After the in-process L1 misses, read whales_summary.cells for
    # this cell. Fresh (<STALE_CEILING) → serve directly (also seat
    # into L1 so subsequent hits in this process stay sub-ms).
    # >30 min stale → serve with a "refresh running behind" banner
    # prepended (see WARN_BANNER). Row missing entirely → fall
    # through to inline render (the "warming up" first-ever miss).
    if not getattr(_CACHE_REBUILD_LOCAL, "bypass", False):
        try:
            pg_body, age_s = db.read_whales_summary_cell(tier, filter_type)
        except Exception:
            pg_body, age_s = None, None
        if pg_body:
            if age_s is not None and age_s > _WHALES_CACHE_STALE_CEILING_S:
                # Row is very old — walker likely hasn't run in a while.
                # Serve with a banner rather than trying to inline-render
                # a page that already timed out for the last caller.
                banner = (
                    "<div style=\"background:#3b2612;color:#fbbf24;"
                    "padding:.6em 1em;text-align:center;font-family:"
                    "system-ui,sans-serif;font-size:.85rem;border-bottom:"
                    "1px solid rgba(251,191,36,.4);\">"
                    "⚠ /whales summary is "
                    + str(int(age_s // 60))
                    + " min behind — walker refresh running behind. "
                    "Numbers below are last-good; see /health for walker status."
                    "</div>"
                )
                pg_body = banner + pg_body
            # Seat into L1 with a 5-min forward TTL so this worker
            # doesn't hit PG on every request.
            _seat_ts = _whales_now
            with _WHALES_CACHE_LOCK:
                _WHALES_CACHE[_whales_cache_key] = (
                    _seat_ts + _WHALES_CACHE_TTL_S,
                    pg_body,
                    0,
                )
                _WHALES_CACHE_STATS["hits"] += 1
            _maybe_flush_whales_receipts(force=False)
            return pg_body
        # No PG summary row yet → serve a lightweight warming-up
        # placeholder rather than a 5-19s inline render that will
        # time out on Render. Walker runs every 5 min; the first
        # non-empty response after this arrives once the walker
        # writes.
        warming = (
            "<!doctype html><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>whales · warming up</title>"
            "<div style='max-width:34rem;margin:6rem auto;"
            "padding:2rem;color:#e6e9f2;font-family:system-ui,sans-serif;"
            "background:#141832;border-radius:12px;text-align:center;"
            "line-height:1.6;'>"
            "<h1 style='margin:0 0 .6rem;font-size:1.4rem;'>whales · warming up</h1>"
            "<p style='color:#8090b0;margin:0;'>The whales summary walker is "
            "computing this tier's aggregates. Refresh in ~30 seconds. "
            "See <a href='/health' style='color:#22d3ee;'>/health</a> for status.</p>"
            "</div>"
        )
        _maybe_flush_whales_receipts(force=False)
        return warming

    _whales_render_start = time.perf_counter()

    # Default view = value movement. Trustset events have no Amount and are
    # signal, not movement — they read as noise alongside ≥1M XRP transfers.
    # Users opt in to them via the "trustlines" pill (filter_type='trustset'),
    # which short-circuits the tier gate (trustset rows have amount_drops=NULL
    # and would otherwise be excluded by it).
    if filter_type == "trustset":
        clauses = ["type = 'trustset'"]
        params = []
    else:
        # XRP-denominated tagged events have amount_drops populated and can be
        # gated cheaply in SQL alongside large_xfer. Token-denominated tagged
        # events have amount_drops=NULL and slip through to be priced in Python.
        clauses = [
            "((type = 'tagged' AND amount_drops IS NULL) "
            "OR amount_drops >= ?)"
        ]
        params = [tier_drops]
        if filter_type:
            clauses.append("type = ?")
            params.append(filter_type)
    where_clause = "WHERE " + " AND ".join(clauses)

    events = []
    radar_blips = []
    type_counts = {"large_xfer": 0, "tagged": 0, "trustset": 0, "_total": 0}
    rows = None

    # Prefer Postgres (worker dual-writes); fall back to the local/committed
    # SQLite snapshot on any error or when DATABASE_URL is unset.
    if db.pg_available():
        try:
            type_counts = db.read_whale_type_counts(tier_drops)
            rows = db.read_whale_events(tier_drops, filter_type or None)
        except Exception:
            rows = None
            type_counts = {"large_xfer": 0, "tagged": 0, "trustset": 0, "_total": 0}

    if rows is None and os.path.exists(EVENTS_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
            try:
                for r in conn.execute(
                    "SELECT type, COUNT(*) FROM events "
                    "WHERE type = 'trustset' "
                    "   OR (type = 'tagged' AND amount_drops IS NULL) "
                    "   OR amount_drops >= ? "
                    "GROUP BY type",
                    (tier_drops,),
                ):
                    if r[0] in type_counts:
                        type_counts[r[0]] = r[1]
                    # _total = the count shown on the default "All" tile, which
                    # mirrors the default-view row list — value movement only.
                    if r[0] != "trustset":
                        type_counts["_total"] += r[1]
                rows = conn.execute(
                    f"SELECT tx_hash, ledger_index, ts, type, from_addr, to_addr, "
                    f"amount_drops, currency, issuer, raw_json FROM events "
                    f"{where_clause} ORDER BY ts DESC LIMIT 100",
                    params,
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            rows = None

    if rows:
        named = _load_named_accounts_dict()
        tokens = _load_token_names_dict()
        # Layer PG `account_labels` on top of the file-based named_accounts.
        # File entries (xrp-ledger.toml-verified Ripple escrows etc.) always
        # win — they're first-party verified. PG fills the long tail:
        # curated xrpscan paste-ins, plus derived:amm / derived:mpt labels
        # generated from on-chain state. Failure here is swallowed; the
        # page renders fine with file-only labels if PG hiccups.
        if db.pg_available():
            page_addrs = set()
            for _r in rows:
                if _r[4]:
                    page_addrs.add(_r[4])
                if _r[5]:
                    page_addrs.add(_r[5])
            page_addrs.difference_update(named.keys())
            if page_addrs:
                try:
                    pg_labels = db.read_account_labels(list(page_addrs))
                    for addr, info in pg_labels.items():
                        named[addr] = {
                            "name": info.get("name"),
                            "category": info.get("category"),
                            "_source": info.get("source"),
                        }
                except Exception:
                    pass
        # Apply the user's tier threshold to `tagged` events too (previously
        # they bypassed all size gating, which let sub-penny dust from named
        # wallets surface alongside 1M-XRP transfers). For XRP-denominated
        # tagged events we can decide from amount_drops alone; for token
        # amounts we price-convert via the AMM-backed oracle. Unknown prices
        # are kept so we don't silently hide a possibly-large move.
        tier_xrp = tier_drops / 1_000_000
        # Charlie 2026-09-27: the whales feed shows ONLY transactions at or
        # above the selected tier. `tagged` (watchlist) events must clear the
        # SAME amount threshold as everything else — they no longer bypass it.
        # The only exemption is an explicit "watch everything" account (see
        # _watch_everything_accounts; default empty, so every account is gated
        # today). Bug this closes: a labeled donation wallet
        # (r3YBCMcF7pp… aibull.fun) received 34k micro-donations — 33.5k were
        # token-denominated tagged events that priced to None and, under the
        # old "keep unless priced-and-below" rule, ALL slipped through and
        # flooded /whales. New rule: a tagged row is kept only when we can
        # PROVE it is >= tier (XRP drops >= tier, or a priced token >= tier).
        # Unpriced / unknown-amount tagged rows are EXCLUDED (can't prove big).
        watch_all = _watch_everything_accounts()
        filtered_rows = []
        for r in rows:
            etype = r[3]
            if etype != "tagged":
                filtered_rows.append(r)
                continue
            # Explicit "watch everything" account: exempt from the amount gate.
            if watch_all and (r[4] in watch_all or r[5] in watch_all):
                filtered_rows.append(r)
                continue
            drops = r[6]
            if isinstance(drops, int) and drops > 0:
                # XRP-denominated tagged row: gate exactly on drops (same as
                # every other row). Below tier -> excluded.
                if drops >= tier_drops:
                    filtered_rows.append(r)
                continue
            # Token-denominated (or NULL/zero-drops) tagged event: pull
            # Amount/delivered from raw_json and price to XRP.
            raw_json = r[9]
            amount_obj = None
            if raw_json:
                try:
                    raw = json.loads(raw_json)
                    tx = raw.get("transaction") or raw.get("tx_json") or {}
                    amount_obj = (raw.get("meta") or {}).get("delivered_amount") or \
                                 tx.get("Amount") or tx.get("DeliverMax")
                except Exception:
                    amount_obj = None
            xrp_value = None
            if amount_obj is not None:
                try:
                    xrp_value = price_oracle.value_amount_xrp(amount_obj)
                except Exception:
                    xrp_value = None
            # Keep ONLY when we can prove it clears the tier. Unpriced /
            # unknown -> excluded (previously kept, which was the leak).
            if xrp_value is not None and xrp_value >= tier_xrp:
                filtered_rows.append(r)
            # else: below tier, or unprovable -> drop.
        rows = filtered_rows
        # 2026-09-10 Part C item 3: TOKEN axis tier lookup, one query per render.
        _tier_lookup, _ = _cached_tier_lookup_map()
        events = [_resolve_event(r, named, tokens, tier_lookup=_tier_lookup) for r in rows]
        # Radar blips: log-scale magnitudes from raw rows (amount_drops
        # at index 6) so 1M XRP ≈ 0.3 and 100M+ ≈ 1.0.
        for r in rows[:30]:
            drops = r[6]
            if not isinstance(drops, int) or drops <= 0:
                continue
            xrp = drops / 1_000_000.0
            mag = max(0.2, min(1.0, (math.log10(xrp + 10) - 5.0) / 3.0 + 0.4))
            radar_blips.append({"mag": round(mag, 3), "kind": r[3] or "large_xfer"})

    # Cap historical blips: more than ~8 makes the radar look constantly active
    # on page load (each blip spawns 1100ms apart, so 8 = ~9s of animation).
    radar_blips = radar_blips[:8]

    # Real readings for the two HUD corners (replace the old fake
    # bearing/range/contacts text). Always reflect the canonical 100K-XRP
    # whale floor so the numbers don't shift with UI tier filters.
    radar_floor_drops = WHALE_XRP_THRESHOLD * 1_000_000
    radar_stats = {"last_24h": 0, "last_amount_drops": None}
    if db.pg_available():
        try:
            radar_stats = db.read_whale_radar_stats(radar_floor_drops)
        except Exception:
            radar_stats = {"last_24h": 0, "last_amount_drops": None}
    if radar_stats["last_24h"] == 0 and radar_stats["last_amount_drops"] is None \
            and os.path.exists(EVENTS_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
            try:
                cutoff_ts = time.time() - 24 * 3600
                row = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE type = 'large_xfer' "
                    "AND amount_drops >= ? AND ts >= ?",
                    (radar_floor_drops, cutoff_ts),
                ).fetchone()
                if row:
                    radar_stats["last_24h"] = int(row[0] or 0)
                row = conn.execute(
                    "SELECT amount_drops FROM events WHERE type = 'large_xfer' "
                    "AND amount_drops >= ? ORDER BY ts DESC LIMIT 1",
                    (radar_floor_drops,),
                ).fetchone()
                if row and row[0]:
                    radar_stats["last_amount_drops"] = int(row[0])
            finally:
                conn.close()
        except Exception:
            pass

    last_drops = radar_stats.get("last_amount_drops")
    if last_drops:
        xrp = last_drops / 1_000_000.0
        if xrp >= 1_000_000:
            radar_stats["last_label"] = f"{xrp / 1_000_000:.1f}M XRP"
        elif xrp >= 1_000:
            radar_stats["last_label"] = f"{xrp / 1_000:.0f}K XRP"
        else:
            radar_stats["last_label"] = f"{xrp:,.0f} XRP"
    else:
        radar_stats["last_label"] = "—"

    _whales_body = render_template(
        "whales.html",
        events=events,
        filter_type=filter_type,
        tier=tier,
        tier_label=tier_label,
        tier_drops=tier_drops,
        type_counts=type_counts,
        threshold_xrp=WHALE_XRP_THRESHOLD,
        named_accounts_count=len(_load_named_accounts_dict()),
        radar_blips=radar_blips,
        radar_stats=radar_stats,
        data_age_label=_format_age_seconds(_events_db_age_seconds()),
    )
    _whales_gen_ms = int(
        (time.perf_counter() - _whales_render_start) * 1000
    )
    with _WHALES_CACHE_LOCK:
        _WHALES_CACHE[_whales_cache_key] = (
            _whales_now + _WHALES_CACHE_TTL_S,
            _whales_body,
            _whales_gen_ms,
        )
        _WHALES_CACHE_STATS["misses"] += 1
        _hits_total = _WHALES_CACHE_STATS["hits"]
        _misses_total = _WHALES_CACHE_STATS["misses"]
    app.logger.info(
        "whales_cache: hit=%d miss=%d gen_ms=%d key=%s",
        _hits_total, _misses_total, _whales_gen_ms, _whales_cache_key,
    )
    _maybe_flush_whales_receipts(force=True)
    return _whales_body


def _build_hero_enriched_30d(tokens_meta):
    """The /tokens hero's 30-day source list: the 1,500-row aggregate shaped
    into enriched-style dicts. Raises on fetch failure so the caller can
    fall back exactly as the inline code did."""
    hero_rows_30d = _cached_token_volume_aggregates(hours_back=24 * 30, limit=1500
    )
    hero_enriched = []
    for cur, iss, trades, hours_active in hero_rows_30d:
        meta = tokens_meta.get((cur, iss)) or {}
        if meta:
            display = (meta.get("display_labelled")
                   or meta.get("currency_display") or cur)
            category = meta.get("category")
            labeled = True
        else:
            category = None
            labeled = False
        if iss == AXELAR_BRIDGE_ISSUER:
            category = "wrapped_bridge"
            labeled = True
        if labeled and (category is None or category == "no_category"):
            category = "unlabeled"
        hero_enriched.append({
            "display": display if meta else (
                _decode_currency_hex(cur)
                or (cur[:8] + "…" if cur and len(cur) > 8 else (cur or "?"))
            ),
            "category": category,
            "labeled": labeled,
            "trades": trades,
        })
    return hero_enriched


def _compute_hero_30d(hero_enriched, hero_snapshot):
    """PURE. Zone A category bars, the Unlabeled bar with the floor nested
    inside it, Zone B LP, tier summary, RWA caption -- from a list of
    enriched-shaped dicts. Lifted verbatim from the /tokens route on
    2026-10-19 so the normal path can be cached and the error path can
    reuse the same code with the request's own list."""
    # D1 v5 hero — Zone A. 7 named-category bars. Order shown top-down.
    # `other` = labeled tokens that don't fit a named bucket (see coerce
    # step above); NOT the same as `Unlabeled` (which has no identity at
    # all). Both are rendered but visually + linguistically separated.
    cat_order = [
        ("stablecoin",     "stablecoins",        "34,197,94"),   # green
        ("native_utility", "utility",            "34,211,238"),  # cyan
        ("memecoin",       "memecoins",          "236,72,153"),  # pink
        ("wrapped_major",  "wrapped majors",     "245,158,11"),  # amber
        ("bridge",         "bridge tokens",      "168,85,247"),  # violet
        ("fiat",           "fiat tokens",        "16,185,129"),  # emerald
        ("other",          "other named tokens", "148,163,184"), # slate
    ]
    cat_groups = {key: [] for key, _, _ in cat_order}
    unlabeled_members = []
    for t in hero_enriched:
        if t["category"] in cat_groups:
            cat_groups[t["category"]].append(t)
        elif not t["labeled"]:
            unlabeled_members.append(t)
    # Total across everything visible (named + unlabeled) — this is the
    # denominator for Zone A share_pct so bars sum to <=100% including
    # the Unlabeled bar. Uses 30d aggregate to match Fable's v3 §3 table.
    zone_a_total = sum(t["trades"] or 0 for t in hero_enriched) or 1

    def _build_bar(key, label, rgb, members, tier_bar_note=None):
        cat_total = sum(t["trades"] or 0 for t in members)
        if cat_total == 0:
            return None
        members_sorted = sorted(
            members, key=lambda t: t["trades"] or 0, reverse=True
        )
        top = members_sorted[:5]
        rest_total = sum(t["trades"] or 0 for t in members_sorted[5:])
        segments = [
            {"label": t["display"], "trades": t["trades"] or 0,
             "share_in_cat": round(((t["trades"] or 0) / cat_total) * 100, 1)}
            for t in top
        ]
        if rest_total > 0:
            segments.append({
                "label": f"+{len(members_sorted) - 5} more"
                         if len(members_sorted) > 5 else "other",
                "trades": rest_total,
                "share_in_cat": round((rest_total / cat_total) * 100, 1),
            })
        return {
            "key": key,
            "label": label,
            "rgb": rgb,
            "trades": cat_total,
            "share_pct": round((cat_total / zone_a_total) * 100, 2),
            "token_count": len(members),
            "segments": segments,
            "tier_note": tier_bar_note,
        }

    category_bars = []
    for key, label, rgb in cat_order:
        bar = _build_bar(key, label, rgb, cat_groups[key])
        if bar:
            category_bars.append(bar)

    # Unlabeled bar — visually + textually distinct from "other named
    # tokens". Different rgb (muted grey, no fill saturation) and its own
    # explainer copy in the template. This is the tokens with NO identity;
    # named-but-uncategorized ("other") is on the opposite side of the
    # attestation story.
    unlabeled_bar = _build_bar(
        "unlabeled", "unlabeled",
        "100,116,139",  # slate-500 dimmer than "other"
        unlabeled_members,
    )

    # Zone B — spec-locked LP TVL bar. Sized in USD, not trades — mixed
    # unit label is intentional (see Fable's Zone B constraint). Concen-
    # tration hover is required (v5 §3a) because one pool holds 81% of
    # the bar.
    lp_zone_raw = hero_snapshot.get("lp_zone") or {}
    zone_b_lp = {
        "total_usd": lp_zone_raw.get("total_tvl_usd", 0),
        "pool_count": lp_zone_raw.get("pool_count", 0),
        "pools": lp_zone_raw.get("pools", []),
        "top_pool_pair": None,
        "top_pool_share_pct": None,
    }
    if zone_b_lp["pools"]:
        top_pool = zone_b_lp["pools"][0]
        zone_b_lp["top_pool_pair"] = top_pool.get("pair")
        zone_b_lp["top_pool_share_pct"] = top_pool.get("share_pct")

    # Attestation summary strip — spec-locked from v3 §4a via v5 hero
    # snapshot. Displayed as three counts in the hero: verified pill
    # (green), self-described pill (grey), bare (DOMAIN_ONLY + ANONYMOUS
    # merged per Charlie's editorial: never label lower tiers as verified).
    # 2026-09-10 Part C: counts now come from the LIVE registry
    # (token_category_current) via shared_tier_verifier — the frozen July
    # snapshot said VERIFIED=1 while the registry actually had ~87. Hero
    # snapshot remains the fallback (DB out) and still supplies total_pairs.
    _live_tier_counts, _live_tier_counts_source = (
        shared_tier_verifier.live_tier_counts()
    )
    tier_counts = _live_tier_counts
    # 2026-09-10 Charlie ruling: canonical 5-tier vocab is lowercase-hyphen
    # (verified / self-described / labeled / bare / unknown). `mechanical`
    # and `sanctioned` are row-level FLAGS on separate columns, not tier
    # values. Hero pills: verified + self-described + labeled + bare;
    # bare pill merges `bare` + `unknown` (unknown = lookup failure).
    tier_summary = {
        "verified": int(tier_counts.get("verified", 0)),
        "self_described": int(tier_counts.get("self-described", 0)),
        "labeled": int(tier_counts.get("labeled", 0)),
        "bare": int(tier_counts.get("bare", 0))
                + int(tier_counts.get("unknown", 0)),
        "total_pairs": int(
            (hero_snapshot.get("tiers") or {}).get("total_pairs", 0)
        ),
        "counts_source": _live_tier_counts_source,
    }
    rwa_caption = hero_snapshot.get("rwa_caption") or {"named_count": 0}
    floor_pct = ((hero_snapshot.get("floor") or {}).get("pct")) or 20.5

    # Floor-inside-the-bar (Gate 3 v2): the 20.5% floor is a subset story
    # rendered INSIDE the Unlabeled bar, not as a separate caption. Two
    # visitor-facing numbers (91.83% Unlabeled vs 20.5% floor) read as
    # contradictory when placed side-by-side; nesting resolves it. The
    # inner segment width represents floor_pct as a share of the Unlabeled
    # bar itself, so the visual math is honest: floor is a subset of
    # Unlabeled, not a competing total.
    if unlabeled_bar and unlabeled_bar["share_pct"] > 0:
        # Postgres SUM() returns Decimal; coerce so /(float) doesn't TypeError.
        _bar_share = float(unlabeled_bar["share_pct"])
        _floor = float(floor_pct)
        unlabeled_bar["floor_seg_share_of_bar"] = round(
            min(_floor / _bar_share * 100, 100), 2
        )
        unlabeled_bar["floor_pct"] = _floor
    return {
        "category_bars": category_bars,
        "unlabeled_bar": unlabeled_bar,
        "zone_b_lp": zone_b_lp,
        "tier_summary": tier_summary,
        "rwa_caption": rwa_caption,
        "floor_pct": floor_pct,
    }


@ttl_cache(seconds=300)
def _cached_hero_30d():
    """The whole computed hero, cached 5 min per process.

    Server-Timing sub-stage enrich.hero was the largest cost on /tokens in
    the live BEFORE probes (531-1734 ms): ~530 ms of pure compute over the
    1,500-row 30-day aggregate on every request, plus the aggregate refetch
    on each cold worker. The hero is request-INDEPENDENT -- a fixed 30-day
    window regardless of the range selector -- so the finished outputs can
    be shared. Callers never mutate them (grep-verified; the only post-hero
    mutation in the route is label_lookup, which is per-request and built
    from `enriched`, not from these). 300 s because the data is hourly.
    Raises on fetch failure; the route then recomputes from `enriched`."""
    return _compute_hero_30d(_build_hero_enriched_30d(_load_token_names_dict()),
                             _load_d1_hero_snapshot())


# ── /tokens precomputed summary (2026-10-19) ────────────────────────────
# House pattern from /nfts: scripts/tokens_summary_walker.py computes every
# heavy, request-independent input of /tokens into one row every 300 s.
# The route does a single PK read. Three states:
#   ok       row age <= _TOKENS_SUMMARY_STALE_S : render from the row
#   stale    older                               : STILL render from the row
#            (last-known-good) and say so -- degrading to the live path under
#            load would turn "walker behind" into "site slow"
#   warming  no row / PG down                    : today's live path
_TOKENS_SUMMARY_STALE_S = 1800   # 6 missed 300 s cadences, same as /nfts


def _tokens_summary_state(include_labels=False):
    """(summary_row_or_None, cache_state, age_seconds_or_None)."""
    row = db.read_tokens_summary(include_labels=include_labels) if db.pg_available() else None
    if not row or row.get("computed_at") is None:
        return None, "warming", None
    age = max(0.0, time.time() - row["computed_at"].timestamp())
    return row, ("stale" if age > _TOKENS_SUMMARY_STALE_S else "ok"), age


def _decode_pair_keys(d):
    """JSONB cannot key on tuples; the walker stores 'cur|iss'. Reverse it."""
    out = {}
    for k, v in (d or {}).items():
        cur, _, iss = k.partition("|")
        out[(cur, iss)] = v
    return out


def _build_inferred_label_lookup(inferred_map, tier_lookup, names_by_key=None):
    """PURE. The live-grid label entries for every toml-inferred category
    pair. Lifted verbatim from the /tokens route on 2026-10-19 so the walker
    and the /tokens/labels.json endpoint share one implementation.
    Keys are 'cur|iss'; attestation is self-described unless the tier lookup
    independently confirms a canonical-TOML verification."""
    out = {}
    for (cur, iss), inf in inferred_map.items():
        key = f"{cur}|{iss}"
        _tier_raw = tier_lookup.get(key)
        # SHORT TAG (2026-11-22). `inferred_map` holds CATEGORY-inferred
        # dicts, not token_names entries, so inf.get("display_labelled")
        # was ALWAYS absent and this silently fell through to the bare
        # name -- /tokens/labels.json served "ARMY" while /tokens served
        # "ARMY · informal source". Join to token_names here so the one
        # chokepoint is consulted. labels.json is a lookup for the
        # live-trade canvas (a list context) and a machine-readable
        # field, so the TAG, never the sentence.
        _entry = (names_by_key or {}).get((cur, iss))
        _labelled = (token_label.display_labelled(_entry, short=True)
                     if isinstance(_entry, dict) else None)
        out[key] = {
            "display": (_labelled or inf.get("display_labelled")
                        or inf.get("currency_display") or cur),
            "category": inf.get("category") or "other",
            "category_source": inf.get("source") or "toml",
            "attestation": "verified" if _tier_raw == "verified" else "self-described",
        }
    return out


@app.route("/tokens/labels.json")
def tokens_labels_json():
    """The ~1.3 MB inferred-label lookup the live-trade canvas needs to name
    any token that pulses. Until 2026-10-19 this was inlined into every
    /tokens response (85% of a 1.5 MB page). Now it is served here with a
    5-minute public Cache-Control so Cloudflare absorbs it, and an ETag so
    revalidation costs nothing. The page inlines only the ~50 visible rows;
    the canvas fetches this and merges, page entries winning on conflict
    (curator wins) -- identical semantics to the old inline merge."""
    summary, state, _age = _tokens_summary_state(include_labels=True)
    body = summary.get("label_lookup_json") if summary else None
    if not body:
        # warming: build live from the same pure function the walker uses
        tier_lookup, _ = _cached_tier_lookup_map()
        body = json.dumps(_build_inferred_label_lookup(
            _cached_token_category_inferred_map(), tier_lookup,
            _load_token_names_dict()), separators=(",", ":"))
    import hashlib
    etag = '"' + hashlib.sha256(body.encode("utf-8")).hexdigest()[:20] + '"'
    if request.headers.get("If-None-Match") == etag:
        resp = make_response("", 304)
    else:
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    resp.headers["X-Tokens-Summary-State"] = state
    return resp


@app.route("/tokens")
def tokens():
    """Token activity ranked by recent on-ledger trade count.

    Server-Timing: rows / maps / enrich / render / total (ms) and
    X-Response-Bytes, so one curl from outside shows where Render spends
    the request. Added 2026-10-19 after a cache PR cut Postgres connects
    14->6-8 yet moved outside TTFB not at all: the profile had been taken
    from the Mac, where connect latency dominates, not from Render.

    Source: volumes.db (xrpl_stream.py token_event_handler). Counts every
    Payment carrying a token amount + every AMMDeposit / AMMWithdraw,
    bucketed hourly. XRP-equivalent volume is a 0.0 placeholder until
    token_prices.py exists — for now we rank on raw trade count, which is
    already a useful "what's people are touching" signal.
    """
    # 2026-09-11: added the "warnings" filter chip beside 24h/7d/all.
    # When active, we swap the query to the token_volume × token_facts
    # join in db.read_token_warning_aggregates (ticker_collision OR
    # non_standard_code, ranked by 24h trades). The template treats
    # `range_key` as the chip's active state — same round-trip UX.
    valid_ranges = {"24h": 24, "7d": 24 * 7, "all": None, "warnings": 24}
    range_key = (request.args.get("range") or "24h").strip().lower()
    if range_key not in valid_ranges:
        range_key = "24h"
    hours_back = valid_ranges[range_key]

    _st = {"t0": time.perf_counter()}
    _summary, cache_state, _summary_age = _tokens_summary_state()
    _rk_col = {"24h": "aggregates_24h", "7d": "aggregates_7d", "all": "aggregates_all"}.get(range_key)
    _sub = {}            # sub-stage name -> ms, emitted alongside the stage totals
    _last = [time.perf_counter()]
    def _mark(name):
        now = time.perf_counter(); _sub[name] = _sub.get(name, 0.0) + (now - _last[0]) * 1000; _last[0] = now
    rows = None
    earliest_bucket = None
    latest_bucket = None
    total_buckets = 0

    # Prefer Postgres (worker dual-writes); fall back to local volumes.db.
    if db.pg_available():
        try:
            if range_key == "warnings":
                rows = db.read_token_warning_aggregates(
                    hours_back=24, limit=50
                )
            else:
                rows = (_summary.get(_rk_col) if (_summary and _rk_col) else None)
                if rows is None:
                    rows = _cached_token_volume_aggregates(
                        hours_back=hours_back, limit=50
                    )
            _mark("rows.agg")
            stats = tuple(_summary["bucket_stats"]) if (_summary and _summary.get("bucket_stats")) else _cached_token_volume_bucket_stats()
            _mark("rows.stats")
            earliest_bucket, latest_bucket, total_buckets = (
                stats[0], stats[1], stats[2]
            )
        except Exception:
            rows = None
            earliest_bucket = latest_bucket = None
            total_buckets = 0

    if rows is None and os.path.exists(VOLUMES_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{VOLUMES_DB_PATH}?mode=ro", uri=True)
            try:
                where = ""
                params = []
                if hours_back is not None:
                    cutoff = int(time.time() // 3600) - hours_back
                    where = "WHERE hour_bucket >= ?"
                    params.append(cutoff)
                rows = conn.execute(
                    f"SELECT currency, issuer, "
                    f"       SUM(trade_count) AS trades, "
                    f"       COUNT(*) AS hours_active "
                    f"FROM token_volume {where} "
                    f"GROUP BY currency, issuer "
                    f"ORDER BY trades DESC LIMIT 50",
                    params,
                ).fetchall()
                stats = conn.execute(
                    "SELECT MIN(hour_bucket), MAX(hour_bucket), "
                    "COUNT(DISTINCT hour_bucket) FROM token_volume"
                ).fetchone()
                earliest_bucket, latest_bucket, total_buckets = (
                    stats[0], stats[1], stats[2]
                )
            finally:
                conn.close()
        except Exception:
            rows = []

    if rows is None:
        rows = []

    tokens_meta = _load_token_names_dict()
    hero_snapshot = _load_d1_hero_snapshot()
    # 2026-09-10 Part C: tier_lookup now overlays LIVE token_category_current
    # onto the hero snapshot map (DB wins on conflict). Falls back to
    # snapshot-only if DB is unavailable. Values are canonical lowercase-hyphen
    # (`verified` / `self-described` / `labeled` / `bare` / `unknown`) per
    # Charlie's 09-10 vocab ruling — downstream checks below compare against
    # the lowercase-hyphen constants.
    _mark("rows.files")
    _st["rows"] = time.perf_counter()
    if _summary and _summary.get("tier_lookup") is not None:
        tier_lookup, _tier_lookup_source = _summary["tier_lookup"], "summary"
    else:
        tier_lookup, _tier_lookup_source = _cached_tier_lookup_map()
    # Single read of the per-token XRP price snapshot — rendered as a sub-line
    # on each row. Absent rows render "—" in the template; per token_prices.py,
    # the absence IS the signal (no XRP pool above the 1,000-XRP dust floor),
    # not a placeholder to backfill.
    if _summary and _summary.get("price_map") is not None:
        price_map = _decode_pair_keys(_summary["price_map"])
    else:
        price_map = _cached_token_prices_map() if db.pg_available() else {}
    _st["maps"] = time.perf_counter()
    _last[0] = _st["maps"]
    from token_naming import resolve_display as _tk_resolve
    enriched = []
    for cur, iss, trades, hours_active in rows:
        meta = tokens_meta.get((cur, iss)) or {}
        if meta:
            display = (meta.get("display_labelled")
                           or meta.get("currency_display") or cur)
            category = meta.get("category")
            labeled = True
        else:
            decoded = _decode_currency_hex(cur)
            display = decoded or (cur[:8] + "…" if cur and len(cur) > 8 else (cur or "?"))
            category = None
            labeled = False
        # NEW-1 (2026-09-06) hotfix: /tokens' label_lookup_json feeds the
        # live falling-visual JS. Without this overlay a labeled "USDT"
        # from a non-canonical issuer falls into the visual bare — the
        # exact case Charlie caught. Applies same collision guard the
        # /tokens list already does at line ~2164 (identical pattern).
        _col = _tk_resolve(cur, iss)
        if _col.get("collision"):
            display = _col["display"]
        # BROAD Axelar reading (D1 v5 §2): every currency the Axelar gateway
        # issues counts as wrapped_bridge, not just tokens hand-tagged in
        # token_names.json (only 1 of 9 currently is). Taxonomy v1
        # (2026-09-06): renamed 'bridge' → 'wrapped_bridge'.
        if iss == AXELAR_BRIDGE_ISSUER:
            category = "wrapped_bridge"
            labeled = True
        # Labeled-but-no-category tokens land in 'unlabeled' per v1
        # taxonomy — 'other' is retired, confession not category.
        if labeled and (category is None or category == "no_category"):
            category = "unlabeled"
        # v3 §7 attestation shape — verified / self-described / (bare).
        # DOMAIN_ONLY + ANONYMOUS both display bare per Charlie's editorial
        # rule (never say "verified" for lower tiers).
        # 2026-09-10 vocab: canonical lowercase-hyphen tier values.
        # verified/self-described/labeled get badges; bare/unknown = no badge.
        tier_raw = tier_lookup.get(f"{cur}|{iss}")
        if tier_raw == "verified":
            attestation = "verified"
        elif tier_raw == "self-described":
            attestation = "self-described"
        elif tier_raw == "labeled":
            attestation = "labeled"
        else:
            attestation = None
        price = price_map.get((cur, iss))
        enriched.append({
            "rank": len(enriched) + 1,
            "currency_raw": cur,
            "issuer": iss,
            "issuer_short": _short_addr(iss),
            "display": display,
            "category": category,
            "labeled": labeled,
            "attestation": attestation,
            "trades": trades,
            "hours_active": hours_active,
            "xrp_price": price,
            "xrp_price_str": _format_xrp_price(price),
        })

    # Sibling-issuer accent — a single issuer can mint multiple tokens
    # (e.g. r3qWgp…Kp4R issues both RPR and ASC). Without a visual cue,
    # two adjacent rows with the same truncated address read as unrelated.
    # Assign a left-border color to every row whose issuer appears more
    # than once in the visible list; cycle through a small palette so
    # multiple sibling groups stay distinguishable. Palette avoids the
    # category-badge colors so the two signals don't visually collide.
    _SIBLING_PALETTE = ["#c084fc", "#14b8a6", "#f97316", "#6366f1"]
    _issuer_counts = Counter(t["issuer"] for t in enriched)
    _multi_issuers = sorted(iss for iss, c in _issuer_counts.items() if c > 1)
    _sibling_color = {iss: _SIBLING_PALETTE[i % len(_SIBLING_PALETTE)]
                      for i, iss in enumerate(_multi_issuers)}
    for t in enriched:
        t["sibling_color"] = _sibling_color.get(t["issuer"])

    earliest_iso = None
    if earliest_bucket is not None:
        earliest_iso = datetime.fromtimestamp(
            earliest_bucket * 3600, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
    latest_iso = None
    if latest_bucket is not None:
        latest_iso = datetime.fromtimestamp(
            latest_bucket * 3600, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")

    # Category bars hero — group enriched tokens by category, compute share
    # of total trade count per category, and expose top-N segments per bar.
    # Order intentionally fixed so the hero layout is stable across page
    # loads. "other" is unlabeled tokens (no curated category).
    # Bars cover labeled categories only. Unlabeled tokens dominate raw
    # trade volume on XRPL (memecoins issued by unknown accounts, etc.) and
    # would visually flatten every labeled category to invisible slivers.
    # The full list below the hero still includes unlabeled rows.
    # D1 v5 hero uses a fixed 30-day window regardless of the page-level
    # range selector — the hero tells a stable 30d composition story,
    # while the range selector still drives the sortable list below.
    # A separate wide-limit pull is needed because the range-selector
    # pull caps at 50 rows and misses long-tail Zone A share.
    hero_enriched = enriched
    _mark("enrich.loop")
    _hero = _summary.get("hero") if _summary else None
    if _hero is None and db.pg_available():
        try:
            _hero = _cached_hero_30d()
        except Exception:
            _hero = None
    if _hero is None:
        # Original fallback: no Postgres, or the 30-day fetch failed --
        # build the hero from the request's own top-50 list.
        _hero = _compute_hero_30d(hero_enriched, hero_snapshot)
    category_bars = _hero["category_bars"]
    unlabeled_bar = _hero["unlabeled_bar"]
    zone_b_lp = _hero["zone_b_lp"]
    tier_summary = _hero["tier_summary"]
    rwa_caption = _hero["rwa_caption"]
    floor_pct = _hero["floor_pct"]
    _mark("enrich.hero")
    # Honeycomb hero — top labeled tokens laid out as a pointy-top hex grid.
    # Each cell key (currency_raw|issuer) is matched against live WS trades
    # to pulse in real time. Pure CSS/SVG positioning, server-rendered so
    # the layout is identical no-JS or first paint.
    HEX_COLS = 8
    HEX_ROWS = 4
    HEX_S = 32  # hex "size" (center → vertex distance), pointy-top
    sqrt3 = 3 ** 0.5
    col_w = HEX_S * sqrt3
    row_h = HEX_S * 1.5
    pad_x = HEX_S * sqrt3 / 2
    pad_y = HEX_S
    hex_cells = []
    labeled_pool = [t for t in enriched if t["labeled"]]
    # Force float — Postgres SUM() returns Decimal, which mixes badly with
    # float arithmetic in the Jinja template (TypeError → 500).
    max_trades = float(
        max((t["trades"] or 0) for t in labeled_pool)
    ) if labeled_pool else 1.0
    for idx, t in enumerate(labeled_pool[: HEX_COLS * HEX_ROWS]):
        row = idx // HEX_COLS
        col = idx % HEX_COLS
        cx = pad_x + col * col_w + (col_w / 2 if row % 2 else 0)
        cy = pad_y + row * row_h
        trades_int = int(t["trades"] or 0)
        baseline = trades_int / max_trades if max_trades else 0.0
        hex_cells.append({
            "key": f"{t['currency_raw']}|{t['issuer']}",
            "display": t["display"],
            "category": t["category"] or "other",
            "trades": trades_int,
            "currency_raw": t["currency_raw"],
            "issuer": t["issuer"],
            "cx": round(cx, 2),
            "cy": round(cy, 2),
            "baseline": round(baseline, 3),
        })
    hex_view_w = round(pad_x * 2 + (HEX_COLS - 1) * col_w + col_w / 2, 2)
    hex_view_h = round(pad_y * 2 + (HEX_ROWS - 1) * row_h, 2)

    # Lookup table for the live trade-tape JS: every labeled token (not just
    # top 32) so the tape can resolve display name + category color for any
    # incoming WS trade. Plain JSON, embedded inline in the page.
    # 2026-09-06 (B of A+B): label_lookup entries now carry category_source
    # ∈ {"curator","toml","other"}. Curator wins on conflict (hand-verified
    # data > inferred), and the JS renders inferred tokens with a dashed
    # pulse ring so the reader can tell "we know" from "we guessed."
    label_lookup = {}
    for t in enriched:
        # 2026-09-09 tier-lane redesign: the live grid routes each pulse to
        # a lane by VERIFICATION TIER, so we ship an entry for any token
        # that is EITHER curator-labeled OR carries an attestation tier.
        # A canonically-verified issuer with no curated name still belongs
        # in the verified lane (trust axis ≠ name axis — the whole point of
        # the redesign); without this it would fall to the bare lane.
        if not t["labeled"] and not t["attestation"]:
            continue
        label_lookup[f"{t['currency_raw']}|{t['issuer']}"] = {
            "display": t["display"],
            "category": (t["category"] or "unlabeled") if t["labeled"] else "unlabeled",
            # Only real curator labels get category_source "curator" (drives
            # the dashed inferred-ring logic client-side). Tier-only entries
            # have no category claim, so no source and no ring.
            "category_source": "curator" if t["labeled"] else None,
            # t["attestation"] is tier-derived above (verified /
            # self-described / None); None → bare tier.
            "attestation": t["attestation"] or "bare",
        }
    # Merge inferred (toml-published) categories for pairs NOT already
    # covered by curator. Curator wins on conflict.
    _mark("enrich.hex")
    # The toml-inferred labels (~7,300 pairs, ~1.3 MB as JSON) are no longer
    # merged here. The page inlines only the visible rows above; the canvas
    # fetches /tokens/labels.json (walker-built, Cloudflare-cacheable) and
    # merges it client-side with page entries winning -- the same
    # "curator wins on conflict" rule the old inline merge applied.
    _mark("enrich.inferred")
    label_lookup_json = json.dumps(label_lookup, separators=(",", ":"))

    # NEW-1 hotfix 2026-09-06: ship a JS-friendly subset of
    # ticker_canonical_issuers.json to the client so the live falling
    # visual's JS decoder can apply the same collision guard as the
    # server (see token_naming.resolve_display). Only ticker → note +
    # canonical_issuers[] needs to reach the client; brand/_doc stay
    # on disk. Fail-open: if the file is missing/corrupt, ship {} and
    # the JS resolver treats every decoded ticker as non-colliding.
    _ticker_client = {}
    try:
        from token_naming import _load_ticker_map as _load_tm
        for t, entry in _load_tm().items():
            # 2026-09-11 Circle-USDC ruling: propagate the three-state
            # audited flag AND rewrite `note` to neutral when unaudited,
            # so the falling-visual client-side JS renders the same
            # wording as the server (see token_naming.resolve_display).
            canonical = sorted(entry.get("canonical_issuers") or [])
            audited = entry.get("audited", bool(canonical))
            if audited:
                note = entry.get("note") or f"not {t}"
            else:
                brand_label = entry.get("brand") or t
                note = f"issuer not on our verified list for {brand_label}"
            _ticker_client[t] = {
                "note": note,
                "canonical_issuers": canonical,
                "audited": audited,
            }
    except Exception:
        _ticker_client = {}
    ticker_canonical_json = json.dumps(_ticker_client, separators=(",", ":"))

    # 2026-09-11 stretch 2b: rolling Warnings feed side panel. Per-hour
    # activity rows for warning-flagged tokens over the last 3 hours,
    # up to 15 rows, most-recent-first. Panel is server-rendered on
    # page-load only — no polling client, no new endpoint, no new
    # canary surface. Empty list on any DB error so the panel is simply
    # absent rather than the page failing.
    warnings_feed = []
    if db.pg_available():
        try:
            _mark("enrich.ticker")
            _wf_rows = _summary["warnings_recent"] if (_summary and _summary.get("warnings_recent") is not None) else _cached_token_warnings_recent(hours_back=3, limit=15)
            _mark("enrich.warnings")
            _now_hour = int(time.time() // 3600)
            for hour_bucket, cur, iss, trades, is_col, is_ns in _wf_rows:
                meta = tokens_meta.get((cur, iss)) or {}
                if meta:
                    display = (meta.get("display_labelled")
                           or meta.get("currency_display") or cur)
                else:
                    decoded = _decode_currency_hex(cur)
                    display = decoded or (cur[:8] + "…" if cur and len(cur) > 8 else (cur or "?"))
                _col = _tk_resolve(cur, iss)
                if _col.get("collision"):
                    display = _col["display"]
                hours_ago = max(0, _now_hour - int(hour_bucket))
                if hours_ago == 0:
                    age_label = "this hour"
                elif hours_ago == 1:
                    age_label = "1h ago"
                else:
                    age_label = f"{hours_ago}h ago"
                flag_label = "ticker" if is_col else "non-standard code"
                warnings_feed.append({
                    "currency_raw": cur,
                    "issuer": iss,
                    "issuer_short": _short_addr(iss),
                    "display": display,
                    "trades": trades,
                    "age_label": age_label,
                    "flag_label": flag_label,
                })
        except Exception:
            warnings_feed = []

    _mark("enrich.tail")
    _st["enrich"] = time.perf_counter()
    # 2026-11-28: the ranking is ordered by tf.trades_30d, and token_facts
    # has no writer -- every row carries one bulk-load timestamp of
    # 2026-09-07. Derived from the data so it self-corrects the day a
    # writer lands; None when unreadable, and the template omits it rather
    # than printing a guess.
    try:
        import token_facts_asof as _tfa
        _facts_ranking_stamp = _tfa.ranking_stamp()
    except Exception:
        _facts_ranking_stamp = None

    html = render_template(
        "tokens.html",
        tokens=enriched,
        facts_ranking_stamp=_facts_ranking_stamp,
        warnings_feed=warnings_feed,
        earliest_iso=earliest_iso,
        latest_iso=latest_iso,
        total_buckets=total_buckets,
        labeled_count=sum(1 for t in enriched if t["labeled"]),
        range_key=range_key,
        category_bars=category_bars,
        unlabeled_bar=unlabeled_bar,
        zone_b_lp=zone_b_lp,
        tier_summary=tier_summary,
        rwa_caption=rwa_caption,
        floor_pct=floor_pct,
        hex_cells=hex_cells,
        hex_view_w=hex_view_w,
        hex_view_h=hex_view_h,
        hex_size=HEX_S,
        label_lookup_json=label_lookup_json,
        ticker_canonical_json=ticker_canonical_json,
        data_age_label=_format_age_seconds(
            (max(0, int(time.time()) - int(_summary["latest_bucket"]) * 3600))
            if (_summary and _summary.get("latest_bucket")) else _volumes_db_age_seconds()),
        tokens_cache_state=cache_state,
        tokens_summary_age_label=_format_age_seconds(_summary_age) if _summary_age is not None else None,
    )
    _st["render"] = time.perf_counter()
    resp = make_response(html)
    _ms = lambda a, b: f"{(_st[b] - _st[a]) * 1000:.0f}"
    resp.headers["Server-Timing"] = (
        f"rows;dur={_ms('t0','rows')}, maps;dur={_ms('rows','maps')}, "
        f"enrich;dur={_ms('maps','enrich')}, render;dur={_ms('enrich','render')}, "
        f"total;dur={_ms('t0','render')}"
        + "".join(f", {k};dur={v:.0f}" for k, v in _sub.items())
    )
    resp.headers["X-Response-Bytes"] = str(len(html.encode("utf-8")))
    resp.headers["X-Tokens-Summary-State"] = cache_state
    return resp


# /nfts cache — 5-min TTL keeps ledger queries cheap under crawler traffic.
# Single-entry, closed-key (no query params on this route). SWR twin of the
# /whales pattern (_WHALES_REBUILD_LOCK, app.py:707-708): on TTL expiry, serve
# the stale body immediately and fire ONE background rebuild. Prior plain-cache
# path paid the full render synchronously on the first miss per worker after
# any deploy or TTL boundary — sampled 22.6s cold-render 2026-08-17.
_NFTS_CACHE = {"body": None, "at": 0.0}
_NFTS_CACHE_TTL_S = 300
# Single-slot cache so a plain bool guard is enough; dict wrapper keeps
# stable identity across the closure. See _ANALYTICS_REBUILD_STATE.
_NFTS_REBUILD_LOCK = threading.Lock()
_NFTS_REBUILD_STATE = {"in_flight": False}


def _trigger_nfts_rebuild():
    """SWR twin of _trigger_analytics_rebuild — see that docstring. Bypasses
    the read-path short-circuit via _CACHE_REBUILD_LOCAL so the rebuild
    actually re-renders instead of taking the stale-serve branch itself."""
    with _NFTS_REBUILD_LOCK:
        if _NFTS_REBUILD_STATE["in_flight"]:
            return
        _NFTS_REBUILD_STATE["in_flight"] = True

    def _run():
        try:
            _CACHE_REBUILD_LOCAL.bypass = True
            with app.test_request_context("/nfts"):
                nfts()
        except Exception:
            pass
        finally:
            _CACHE_REBUILD_LOCAL.bypass = False
            with _NFTS_REBUILD_LOCK:
                _NFTS_REBUILD_STATE["in_flight"] = False

    threading.Thread(
        target=_run, daemon=True, name="nfts-swr-rebuild"
    ).start()

# NFT historical backfill coverage numbers, frozen 2026-08-10 gap audit
# (2026-04-01 → head at ~21:44 UTC). All four constants move together — a
# fresh sampling round must update all four in lockstep (audit-trail:
# project_xrpldashboard_nft_backfill_gap_audit_2026-08-10.md).
#
# The 95.6% denominator is the FULL range (RANGE_TOTAL). The apparent
# range/observed gap (~764K ledgers) splits into two classes:
#   • LEGITIMATELY_EMPTY — no NFT transactions occurred at all (consensus
#     data, nothing to capture; counted as covered).
#   • RESIDUAL_HOLES — public-Clio 503 responses our walker persisted past
#     during backfill (recoverable NFT activity we did not persist; counted
#     as missed). Class split derived from stratified sampling: 16.1%
#     hole-rate in small-delta gaps, 35.7% in large-delta gaps, weighted
#     to ~4.4% of the range → ~95.6% coverage.
#
# Surfaced on /nfts + /methodology per SELLABLE_REQUIRES_SOVEREIGN_SOURCE
# doctrine (docs/X402_RAILS_DARK_SCOPING.md).
_NFT_BACKFILL_RANGE_TOTAL_EST         = 2_958_523
_NFT_BACKFILL_OBSERVED_EST            = 2_194_433
_NFT_BACKFILL_LEGITIMATELY_EMPTY_EST  =   635_090  # range_total - observed - residual
_NFT_BACKFILL_RESIDUAL_HOLES_EST      =   129_000
_NFT_BACKFILL_COVERAGE_PCT            = 95.6


@app.route("/nfts")
def nfts():
    """XLS-20 NFT activity on the XRPL — free forever, honestly source-labeled.

    Live data reads from our own rippled forward-walker (own-node source).
    Historical backfill (2026-04-01 → head) was read from Ripple's public
    Clio archive (third-party source) — labeled at point of display, kept
    free-tier permanently under SELLABLE_REQUIRES_SOVEREIGN_SOURCE.

    Cached 5min in-process (SWR L1). The underlying data is a single
    pre-computed row (nft_activity_summary, id=1) written by
    nft_activity_walker --mode summary — a sub-ms PK read, NOT the four
    live aggregates over ~2.2M rows this route used to run on every cold
    render. Never touches the XRPL node from this route."""
    now_mono = time.monotonic()
    if not getattr(_CACHE_REBUILD_LOCAL, "bypass", False):
        _cached_body = _NFTS_CACHE["body"]
        if _cached_body is not None:
            _cached_age = now_mono - _NFTS_CACHE["at"]
            if _cached_age < _NFTS_CACHE_TTL_S:
                _r = make_response(_cached_body)
                _r.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
                return _r
            # SWR: expired but body exists — serve now, rebuild in bg.
            _trigger_nfts_rebuild()
            _r = make_response(_cached_body)
            _r.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
            return _r

    # Defaults — the page still renders honestly (dashes / zero rows) if PG
    # is unavailable or the summary walker hasn't populated the row yet.
    # Nothing crashes. cache_state drives an optional "warming up"/"stale"
    # banner in the template.
    totals = {"total_events": 0}
    counts_24h = {}
    counts_7d = {}
    counts_all = {}
    top_issuers = []
    range_start_ledger = 103_252_853  # 2026-04-01 UTC floor, from nft_walker_state.backfill_target
    range_end_ledger = 103_252_853
    range_start_date = "2026-04-01"
    range_end_date = "—"
    freshness_seconds = None
    freshness_label = None
    cache_state = "warming"  # 'ok' | 'stale' | 'warming'

    # Read the single pre-computed summary row (nft_activity_summary, id=1),
    # populated by nft_activity_walker --mode summary every 300s. This route
    # used to run four heavy aggregates over the ~2.2M-row nft_activity table
    # inline — on a cold gunicorn worker (post-deploy / worker-recycle / TTL
    # boundary) that was a synchronous full-table scan, sampled 7.94s and
    # timed out under crawler bursts. Now it's a sub-ms primary-key lookup.
    # Freshness is derived here from latest_close_time so "freshest event"
    # stays accurate between summary recomputes; cache_state flags a summary
    # walker that has stopped stamping (row older than the stale ceiling).
    _SUMMARY_STALE_CEILING_S = 1800  # 30 min = 6 missed 300s summary cadences
    summary = db.read_nft_activity_summary()
    if summary is not None:
        totals["total_events"] = int(summary.get("total_events") or 0)
        if summary.get("range_start_ledger") is not None:
            range_start_ledger = int(summary["range_start_ledger"])
        if summary.get("range_end_ledger") is not None:
            range_end_ledger = int(summary["range_end_ledger"])
        if summary.get("range_start_date"):
            range_start_date = summary["range_start_date"].strftime("%Y-%m-%d")
        if summary.get("range_end_date"):
            range_end_date = summary["range_end_date"].strftime("%Y-%m-%d")
        _lct = summary.get("latest_close_time")
        if _lct is not None:
            freshness_seconds = max(0, int(time.time() - _lct.timestamp()))
            freshness_label = _format_age_seconds(freshness_seconds)
        # JSONB → dict/list already; coerce counts to int defensively.
        counts_24h = {k: int(v) for k, v in (summary.get("counts_24h") or {}).items()}
        counts_7d = {k: int(v) for k, v in (summary.get("counts_7d") or {}).items()}
        counts_all = {k: int(v) for k, v in (summary.get("counts_all") or {}).items()}
        top_issuers = [(r[0], int(r[1])) for r in (summary.get("top_issuers") or [])]

        _computed_at = summary.get("computed_at")
        _summary_age = (
            (time.time() - _computed_at.timestamp())
            if _computed_at is not None else None
        )
        if _summary_age is not None and _summary_age > _SUMMARY_STALE_CEILING_S:
            cache_state = "stale"  # last-known-good, but the walker is behind
        else:
            cache_state = "ok"

    # GAP-6 (2026-09-25): the forward-walker (activity mode) stamps
    # `sourcing=<flag>` into its walker_health message. Own node is the
    # code default; a public rippled is the labeled fallback and the
    # banner discloses it when the LAST forward pass had to cascade.
    # Backfill history is separately and permanently labeled third-party
    # in the source table below — this banner is about the live path.
    try:
        _fw = db.read_walker_health("nft_activity_activity")
    except Exception:
        _fw = None
    page_sourcing = _walker_page_sourcing(_fw)

    body = render_template(
        "nfts.html",
        page_sourcing=page_sourcing,
        totals=totals,
        counts_24h=counts_24h,
        counts_7d=counts_7d,
        counts_all=counts_all,
        top_issuers=top_issuers,
        range_start_ledger=range_start_ledger,
        range_end_ledger=range_end_ledger,
        range_start_date=range_start_date,
        range_end_date=range_end_date,
        freshness_seconds=freshness_seconds,
        freshness_label=freshness_label,
        cache_state=cache_state,
        gap_audit={
            "range_total_est":        _NFT_BACKFILL_RANGE_TOTAL_EST,
            "observed_est":           _NFT_BACKFILL_OBSERVED_EST,
            "legitimately_empty_est": _NFT_BACKFILL_LEGITIMATELY_EMPTY_EST,
            "residual_holes_est":     _NFT_BACKFILL_RESIDUAL_HOLES_EST,
            "coverage_pct":           _NFT_BACKFILL_COVERAGE_PCT,
        },
    )
    _NFTS_CACHE["body"] = body
    _NFTS_CACHE["at"] = now_mono
    resp = make_response(body)
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/about")
def about():
    """Public-facing 'what is this' page. Mission, principles, methodology,
    funding model. Copy lives in the template — review before launch."""
    # Live count of TOML-attested accounts. Was hard-coded "28+" — the
    # number doesn't drift on its own as we onboard more, so it has to
    # read from the source of truth at render time.
    attested_count = None
    try:
        with open(os.path.join(HERE, "named_accounts.json")) as f:
            attested_count = len(json.load(f))
    except Exception:
        pass
    # One fetch, both figures. about.html used to hard-code "13 pending
    # protocol amendments (10 in flight, 3 in their 14-day countdown)" while
    # this route was already computing the live in-flight count and ignoring
    # it -- by 2027-01-01 the real values were 7 and 0.
    amendments_in_flight = None
    amendments_in_countdown = None
    try:
        _amd_state = fetch_amendments_state_cached()
        amendments_in_flight = _amd_state.get("in_flight_count")
        amendments_in_countdown = len(_amd_state.get("majorities") or [])
    except Exception:
        pass
    rwa_family_count = None
    try:
        if db.pg_available():
            with db.pg_connect() as conn:
                with conn.cursor() as cur:
                    # Count both 'verified' (strict two-way TOML) and
                    # 'labeled' (curator-labeled with citation) — /about's
                    # tally represents the attested-families surface, not
                    # only the strict verified band.
                    cur.execute(
                        "SELECT COUNT(*) FROM rwa_family "
                        "WHERE attestation_level IN ('verified','labeled')"
                    )
                    rwa_family_count = cur.fetchone()[0]
    except Exception:
        pass
    return render_template(
        "about.html",
        attested_count=attested_count,
        amendments_in_flight=amendments_in_flight,
        amendments_in_countdown=amendments_in_countdown,
        rwa_family_count=rwa_family_count,
    )


@app.route("/rlusd")
def rlusd():
    """Cross-chain treasury watch for Ripple's RLUSD stablecoin.

    Live cross-chain feed: Ethereum totalSupply via public JSON-RPC,
    XRPL issuer obligations via Ripple's public node. The page polls
    /api/rlusd/state and falls back to a preview animation if the feed
    is unavailable.

    Three-branch SSR preflight: try the live cross-chain cache first;
    if it's missing or partial, fall back to Postgres' last-good mirror
    (rlusd_live dual-writes on every successful refresh); only when both
    are empty does the page render its graceful empty state. Visitors
    get a freshness chip — "Live · updated Ns ago" or "Last updated · X
    ago · reconnecting" — and the JS poller continues from there."""
    initial = None
    cached_at = None
    fresh = False

    # Branch 1: live fetch. Validate non-null supplies so a partial RPC
    # blip can't pass a truthy gate and leak eth.supply=None into the
    # page as a literal "$0".
    try:
        from rlusd_live import fetch_state
        candidate = fetch_state()
        if (candidate
                and candidate.get("eth", {}).get("supply") is not None
                and candidate.get("xrpl", {}).get("supply") is not None):
            initial = candidate
            cached_at = candidate.get("fetched_at") or int(time.time())
            fresh = True
    except Exception:
        pass

    # Branch 2: PG last-good fallback. Same completeness check as Branch 1
    # — the writer gates on it too, but the stricter read keeps us honest
    # against any future code path that ever persists partial state.
    if initial is None:
        try:
            from db import read_rlusd_state_cache
            cached_payload, cached_ts = read_rlusd_state_cache()
            if (cached_payload
                    and cached_payload.get("eth", {}).get("supply") is not None
                    and cached_payload.get("xrpl", {}).get("supply") is not None):
                initial = cached_payload
                cached_at = cached_ts
                fresh = False
        except Exception:
            pass

    # Branch 3: PG empty too — initial stays None, template renders the
    # graceful empty state (dashes + JS-driven preview animation).

    age_seconds = None
    if cached_at:
        age_seconds = max(0, int(time.time() - cached_at))

    import rlusd_live
    refresh_interval_minutes = max(1, rlusd_live.REFRESH_INTERVAL // 60)

    # Cross-check label surface. Same derivation the MCP tool
    # get_rlusd_flow_24h uses (mcp_tools_value_flows._derive_flow_cross_check),
    # so the on-page label and the machine-readable envelope report the
    # same three-state verdict — one source of truth, two surfaces.
    # None on any failure so the template omits the label rather than lie.
    try:
        from mcp_tools_value_flows import derive_rlusd_flow_cross_check_for_display
        cross_check = derive_rlusd_flow_cross_check_for_display()
    except Exception:
        cross_check = None

    return render_template(
        "rlusd.html",
        initial=initial,
        cached_at=cached_at,
        age_seconds=age_seconds,
        fresh=fresh,
        refresh_interval_minutes=refresh_interval_minutes,
        cross_check=cross_check,
    )


@app.route("/api/rlusd/state")
@limiter.limit("30 per minute")
def api_rlusd_state():
    """Combined Ethereum + XRPL RLUSD treasury state.

    Returns supply totals from both chains plus recent mint/burn events,
    TTL-cached server-side so client polling stays cheap."""
    from rlusd_live import fetch_state
    return fetch_state()


@app.route("/rwa")
def rwa():
    """Institutional RWA on XRPL — verified issuer families with on-chain
    liquidity. Two tiers: (A) TOML-attested MPT issuers (no trust-line
    liquidity yet), (B) AMM pools whose counterparty issuer matches a
    verified-brand allowlist. Plus an open exclusion list naming what we
    chose NOT to surface and why — the truth-first credibility multiplier."""
    families = []
    mpt_attested = []
    curation_last_updated = None
    if db.pg_available():
        try:
            with db.pg_connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT f.family_slug, f.family_name, f.description,
                               f.external_url, f.attestation_level,
                               f.attestation_citation,
                               f.attestation_verified_at,
                               COALESCE(
                                 array_agg(p.pool_address)
                                   FILTER (WHERE p.pool_address IS NOT NULL),
                                 '{}'
                               ) AS pool_addresses
                          FROM rwa_family f
                     LEFT JOIN rwa_pool_attribution p
                            ON f.family_slug = p.family_slug
                      GROUP BY f.family_slug, f.family_name, f.description,
                               f.external_url, f.attestation_level,
                               f.attestation_citation, f.attestation_verified_at
                      ORDER BY array_length(array_agg(p.pool_address), 1)
                                 DESC NULLS LAST,
                               f.family_name
                    """)
                    for row in cur.fetchall():
                        families.append({
                            "slug": row[0],
                            "name": row[1],
                            "description": row[2],
                            "external_url": row[3],
                            "attestation_level": row[4],
                            "attestation_citation": row[5],
                            "attestation_verified_at": (
                                row[6].strftime("%Y-%m-%d")
                                if row[6] else None
                            ),
                            "pool_addresses": list(row[7] or []),
                            "pool_details": [],
                            "total_tvl_usd": 0.0,
                            "tokens": [],
                        })
                    cur.execute("""
                        SELECT address, name, extra
                          FROM account_labels
                         WHERE source = 'toml' AND category = 'mpt_issuer'
                      ORDER BY name
                    """)
                    for row in cur.fetchall():
                        extra = row[2] if isinstance(row[2], dict) else {}
                        mpt_attested.append({
                            "address": row[0],
                            "name": row[1],
                            "domain": extra.get("domain"),
                        })
                    cur.execute(
                        "SELECT MAX(created_at) FROM rwa_pool_attribution"
                    )
                    _row = cur.fetchone()
                    curation_last_updated = (
                        _row[0].strftime("%Y-%m-%d")
                        if _row and _row[0] else None
                    )
        except Exception:
            curation_last_updated = None

    try:
        ranked_rows, ranked_meta = _ranked_amm_snapshot()
    except Exception:
        ranked_rows, ranked_meta = [], {}
    by_address = {
        r.get("amm_account"): r
        for r in (ranked_rows or [])
        if r.get("amm_account")
    }

    for family in families:
        tokens = set()
        for addr in family["pool_addresses"]:
            pool = by_address.get(addr)
            if not pool:
                continue
            family["pool_details"].append(pool)
            family["total_tvl_usd"] += pool.get("tvl_usd") or 0.0
            for side_key in ("asset_a", "asset_b"):
                side = pool.get(side_key) or {}
                disp = side.get("display")
                if disp and disp != "XRP":
                    tokens.add(disp)
        family["tokens"] = sorted(tokens)

    # Charlie 2026-09-22 Tue PM (updated 2026-09-23 Wed 15:35 ET after
    # item #2 agreement probe): 'verified' means the family's canonical
    # domain pins the issuer via xrp-ledger.toml AND our two-way verifier
    # confirmed it.
    #
    # Ondo: rHuiXX… issues OUSG on XRPL; ondo.finance publishes both
    #   [[TOKENS]] (currency=OUSG, issuer=rHuiXX…) and [[ISSUERS]]
    #   (address=rHuiXX…). Manifest tier: verified. rwa_family row
    #   reconciled to 'verified' by ensure_rwa_family_attestation_current
    #   on boot.
    # OpenEden: toml 404 → labeled.
    # Midas: toml 403 → labeled.
    #
    # Display totals count 'verified' + 'labeled' families together (any
    # family with a citation-based curator flag). A separate strict
    # counter (verified_strict_count) counts only two-way-attested rows.
    attested_families = [
        f for f in families
        if f["attestation_level"] in ("verified", "labeled")
    ]
    verified_strict_families = [
        f for f in families if f["attestation_level"] == "verified"
    ]
    total_family_count = len(attested_families)
    verified_strict_count = len(verified_strict_families)
    total_pool_count = sum(len(f["pool_addresses"]) for f in attested_families)
    total_tvl = sum(f["total_tvl_usd"] for f in attested_families)

    # On-ledger supply value from rwa_supply_nav_daily (Charlie rulings
    # 2026-09-23 11:43 + 13:23 ET: /rwa headline shows the on-ledger
    # supply value with a per-family status line beside it, using
    # display names and the real per-family reason string —
    # "Ondo only so far; OpenEden pending its transparency report;
    # Midas has no public NAV.").
    #
    # Display-name map: family_slug → the operator's brand as we spell
    # it in copy elsewhere on the site.
    _DISPLAY_NAME = {
        "ondo_finance": "Ondo",
        "openeden":     "OpenEden",
        "midas":        "Midas",
    }
    # Per-family status phrase for the sub-line. Selected by
    # (value_usd > 0) OR the walker's `reason` field. Keeps the
    # copy human even as new families join / status codes evolve.
    def _status_phrase(family_slug: str, value_usd: float, reason: str) -> str:
        if value_usd > 0:
            return "only so far"
        r = (reason or "").strip()
        # OpenEden: NAV is announced EOD in the OpenEden transparency
        # report (per rwa_nav_sources.yaml notes); walker writes
        # 'curator_nav_not_set_yet' until Charlie curator-fills it
        # from the report.
        if r == "curator_nav_not_set_yet" or family_slug == "openeden":
            return "pending its transparency report"
        # Midas: NAV is not published on midas.app; on-chain oracle
        # is Chainlink on Ethereum + per-product-code filter is
        # unshipped (per yaml notes). Real reason: no public NAV.
        if r == "nav_not_public_per_registry" or family_slug == "midas":
            return "has no public NAV"
        # Fallback for future families: name the raw reason so we
        # notice a new code before publishing marketing prose over it.
        return f"pending ({r or 'no NAV'})"

    # Sub-line ordering (Charlie ruling 2026-09-23 Wed 13:23 ET):
    # value-carrying families first (Ondo), then the family closest to
    # getting a value (OpenEden — awaits transparency-report NAV),
    # then the deferred one (Midas — no public NAV feed). Kept as a
    # curator-defined list, not SQL alphabetical, so a new family
    # doesn't reshuffle the copy.
    _FAMILY_DISPLAY_ORDER = ("ondo_finance", "openeden", "midas")

    onledger_supply_usd = 0.0
    onledger_families = []  # [{family_slug, display_name, nav_symbol, value_usd, has_nav, reason, status_phrase}]
    if db.pg_available():
        try:
            with db.pg_connect() as conn, conn.cursor() as cur:
                cur.execute("""
                    SELECT family_slug, nav_symbol, value_usd, nav_per_unit_usd, reason
                      FROM rwa_supply_nav_daily
                     WHERE fetch_date = CURRENT_DATE
                """)
                unordered = list(cur.fetchall())
                # Sort by curator-defined display order; unknown families
                # fall to the end (99), then alpha.
                def _rank(slug):
                    return (_FAMILY_DISPLAY_ORDER.index(slug)
                            if slug in _FAMILY_DISPLAY_ORDER else 99, slug)
                unordered.sort(key=lambda r: _rank(r[0]))
                for slug, sym, value, nav, reason in unordered:
                    v = float(value or 0.0)
                    onledger_supply_usd += v
                    onledger_families.append({
                        "family_slug": slug,
                        "display_name": _DISPLAY_NAME.get(slug, slug.title()),
                        "nav_symbol": sym,
                        "value_usd": v,
                        "has_nav": nav is not None,
                        "reason": reason or "",
                        "status_phrase": _status_phrase(slug, v, reason or ""),
                    })
        except Exception:
            onledger_families = []
            onledger_supply_usd = 0.0

    snap_ts = ranked_meta.get("snapshot_ts") if isinstance(ranked_meta, dict) else None
    snapshot_age = (
        max(0, int(time.time()) - int(snap_ts)) if snap_ts else None
    )

    exclude_list = [
        {"name": "BlackRock", "status": "excluded",
         "reason": "Vanity wallet rBLACK… exists on-ledger and issues tokens "
                   "named BUIDL and BlackRock, but has no first-party "
                   "relationship with BlackRock."},
        {"name": "Ripple Treasury (3 variants)", "status": "excluded",
         "reason": "Three spellings (Ripple Treasury / XRPLTreasury / "
                   "XRPTreasury) across unlabeled wallets. No Ripple Labs "
                   "attestation."},
        {"name": "GTreasury", "status": "excluded",
         "reason": "Real treasury-management software company at gtreasury.com "
                   "but no XRPL tokenization announcement. Suspected brand "
                   "spoof."},
        # Ondo Finance sits in the attested-families surface as 'labeled':
        # no on-XRPL issuance to bind a two-way TOML citation to (2026-09-22).
        {"name": "Franklin Templeton (sgBENJI)", "status": "excluded",
         "reason": "Wallet sets Domain to franklinresources.com but no "
                   "xrp-ledger.toml exists at that host — vanity-domain spoof. "
                   "No on-XRPL Franklin Templeton attestation chain published."},
        # Charlie ruling 2026-09-21 Mon PM: every pending row carries a
        # `since` date so the >30-day queue-freshness rule can fire. If
        # nothing on our side is blocking after 30d, the row is a
        # tracking gap, not a data fact. Dates below are when the row
        # was created OR last re-checked with a substantive external
        # attempt (TOML probe / press-coverage validation).
        {"name": "Archax", "status": "pending", "since": "2026-08-08",
         "reason": "Archax is a real institutional broker (archax.com). "
                   "Re-checked 2026-08-08 after CoinDesk cited a $55.4M "
                   "position via RWA.xyz aggregation — that figure is a "
                   "third-party estimate and not our measurement. archax.com "
                   "returns 403 on the .well-known probe (anti-bot wall, not "
                   "a clean absence) and no Archax-labeled MPT or trust-line "
                   "issuer wallet appears in our own dataset. Promote pending "
                   "an accessible xrp-ledger.toml and a verifiable issuer "
                   "wallet."},
        {"name": "Aviva Investors", "status": "pending", "since": "2026-07-15",
         "reason": "Aviva Investors US Dollar Liquidity Fund MPT "
                   "(064D94DE…F95EA90A, issuer r9o37ZXw…mHmr2) declares "
                   "'Aviva Investors Liquidity Funds plc' via on-chain MPT "
                   "metadata — self-attested one direction. Neither aviva.com "
                   "nor avivainvestors.com publishes a xrp-ledger.toml that "
                   "closes the attestation loop back to that wallet. Visible "
                   "on /mpts as the raw ledger surface; withheld from the "
                   "verified /rwa tier until Aviva publishes a TOML pinning "
                   "the issuer address."},
        {"name": "Societe Generale (SG-FORGE)", "status": "pending",
         "since": "2026-08-07",
         "reason": "CoinDesk (2026-08-07) cites RWA.xyz aggregating ~$11.6M "
                   "of Societe Generale tokenized assets on XRPL — a "
                   "third-party estimate we cannot restate as our own. Checked "
                   "sgforge.com, societegenerale.com, and socgen.com: no "
                   "xrp-ledger.toml at any host. No SG-labeled MPT or "
                   "trust-line issuer wallet appears in our own dataset. "
                   "Promote pending an accessible TOML and a verifiable "
                   "issuer wallet."},
        {"name": "Justoken (JMWH)", "status": "pending", "since": "2026-06-20",
         "reason": "Real project with legitimate press coverage (YPF Luz energy "
                   "partnership, tokenized-energy claims via the JMWH token). "
                   "However the issuer wallet r976xbKc6om7WYTFwZHByvxnYFi1y5hJXH "
                   "sets no on-chain Domain field, and Justoken publishes no "
                   "xrp-ledger.toml at justoken.com. Cannot verify the wallet "
                   "actually belongs to Justoken — promote to verified once "
                   "attestation chain lands."},
    ]

    return render_template(
        "rwa.html",
        families=attested_families,
        mpt_attested=mpt_attested,
        exclude_list=exclude_list,
        total_pool_count=total_pool_count,
        total_family_count=total_family_count,
        verified_strict_count=verified_strict_count,
        total_tvl=total_tvl,
        onledger_supply_usd=onledger_supply_usd,
        onledger_families=onledger_families,
        snapshot_age=snapshot_age,
        curation_last_updated=curation_last_updated,
    )


@app.route("/methodology")
def methodology():
    """Per-surface freshness, cache TTLs, data sources, known limitations.
    The differentiator page — no other XRPL dashboard discloses its
    caching/source dependencies in one public document.

    new_accounts_tracking_since is injected so the methodology definition
    and the homepage block can never disagree on the date."""
    try:
        import new_accounts_walker as _naw
        _na_since = _naw.TRACKING_SINCE
    except Exception:  # noqa: BLE001
        _na_since = None
    # Charlie ruling 2026-12-05: render the signed-snapshot schema version
    # from the signer's OWN constant, never a literal in the template. This
    # page read "Envelope schema_version is 5" while production had been
    # stamping 6 since 2026-11-16 -- a trust surface documenting a version it
    # no longer signed. A stale number here is worse than no number, because
    # a verifier reads it as the contract. Pinned by
    # test_methodology_renders_schema_version_from_the_signer.
    try:
        import signed_snapshot as _ss
        _schema_version = str(_ss.SCHEMA_VERSION)
    except Exception:  # noqa: BLE001
        # Never fall back to a literal: say so instead of asserting a version.
        _schema_version = "unavailable"
    return render_template("methodology.html",
                           new_accounts_tracking_since=_na_since,
                           snapshot_schema_version=_schema_version,
                           # See connect(): one source for the tool count.
                           tool_count=len(AGENT_TIER_MCP_INVENTORY_ENRICHED))


_TAXONOMY_HTML_CACHE = None
_TAXONOMY_HTML_CACHE_MTIME = 0.0
_TAXONOMY_VERSION_CACHE = None


def _render_taxonomy_html():
    """Read docs/registry/taxonomy_v1.md, convert to HTML, cache until
    file mtime advances. Extras: fenced_code + tables + toc + attr_list
    so the ID anchors in the rendered doc are stable link targets.
    Auto-cache-bust on file mtime advance so a git pull picks up the
    new markdown without a process restart.

    Charlie ruling 2026-09-08 late-night after /registry/taxonomy 500
    storm (canary consec_failures=3): the cache never stores an exception
    and never depends on data that only exists on the cache-miss path.
    Returns (html, version, mtime, is_stale). is_stale=True when we're
    serving a cached copy because the fresh read failed — caller shows
    a small banner rather than 500. Prior bug: `src` was referenced on
    every serve including cache-hit, but only defined inside the cache-
    miss `if` block, so every cache-hit request NameError'd → 500.
    Fresh workers served 200 on their first hit, then 500 forever."""
    global _TAXONOMY_HTML_CACHE, _TAXONOMY_HTML_CACHE_MTIME, _TAXONOMY_VERSION_CACHE
    import markdown as _md
    import re as _re
    md_path = os.path.join(HERE, "docs", "registry", "taxonomy_v1.md")
    try:
        mtime = os.path.getmtime(md_path)
    except OSError:
        # File missing (deploy in-flight, disk hiccup, etc). Serve cached
        # if we have it; if not, honest 503 upstream.
        if _TAXONOMY_HTML_CACHE is not None:
            return (_TAXONOMY_HTML_CACHE, _TAXONOMY_VERSION_CACHE,
                    _TAXONOMY_HTML_CACHE_MTIME, True)
        return None, None, None, False

    # Cache hit — return cached triple directly. NO reparse of `src`
    # here; the version is cached alongside the HTML.
    if _TAXONOMY_HTML_CACHE is not None and mtime <= _TAXONOMY_HTML_CACHE_MTIME:
        return (_TAXONOMY_HTML_CACHE, _TAXONOMY_VERSION_CACHE,
                _TAXONOMY_HTML_CACHE_MTIME, False)

    # Cache miss or stale — try to load fresh. NEVER cache an exception:
    # if any step below fails, fall through to the last good cache.
    try:
        with open(md_path, "r", encoding="utf-8") as f:
            src = f.read()
        html = _md.markdown(
            src,
            extensions=["fenced_code", "tables", "toc", "attr_list"],
            output_format="html",
        )
        m = _re.search(r"^\*\*Version:\*\*\s*(\d+\.\d+\.\d+)", src, _re.MULTILINE)
        version = m.group(1) if m else None
    except Exception:
        # Bad read or parse — serve the last good render with a stale
        # marker rather than raising a 500 into gunicorn.
        if _TAXONOMY_HTML_CACHE is not None:
            return (_TAXONOMY_HTML_CACHE, _TAXONOMY_VERSION_CACHE,
                    _TAXONOMY_HTML_CACHE_MTIME, True)
        return None, None, None, False

    # Success — commit to cache atomically.
    _TAXONOMY_HTML_CACHE = html
    _TAXONOMY_VERSION_CACHE = version
    _TAXONOMY_HTML_CACHE_MTIME = mtime
    return html, version, mtime, False


@app.route("/registry/submit", methods=["GET", "POST"])
@limiter.limit("30 per hour")
def registry_submit():
    """L2c self-submission form for token issuers.

    Charlie ruling 2026-09-07 afternoon:
      - Go, per the spec (docs/registry/L2C_SELF_SUBMISSION_SPEC.md when
        it lands): two-way toml proof gates it, multi-sig signer-list
        accepted, lands as self-described never verified,
        rate-limited 5/issuer/week, dispute path reused.
      - Submission ToS wording is attorney-gated: build the form behind
        a flag, don't open until ToS is reviewed.

    Feature flag: FEATURE_L2C_FORM_OPEN env var. When 'true', form
    accepts submissions. When anything else (default) the form renders
    a 'coming soon — pending Terms of Service review' notice and POSTs
    return 503.
    """
    feature_open = (
        (os.environ.get("FEATURE_L2C_FORM_OPEN") or "").strip().lower()
        == "true"
    )

    if request.method == "GET":
        return render_template(
            "registry_submit.html",
            feature_open=feature_open,
            current_locale=(request.accept_languages.best_match(["en"]) or "en"),
        )

    # POST: submission attempt
    if not feature_open:
        return (
            "L2c self-submission is not yet open — the Terms of Service "
            "for this form is under legal review. When the form opens, "
            "an announcement will land at /registry/taxonomy. In the "
            "meantime, use /contact?purpose=attestation-dispute for any "
            "correction request.",
            503,
        )

    # Validate form fields.
    currency_hex = (request.form.get("currency_hex") or "").strip().upper()
    issuer = (request.form.get("issuer") or "").strip()
    claimed_category = (request.form.get("claimed_category") or "").strip()
    toml_url = (request.form.get("toml_url") or "").strip()
    contact_email = (request.form.get("contact_email") or "").strip()
    tos_accepted = (request.form.get("tos_accepted") or "").strip() == "on"

    errors = []
    import re as _re
    if not _re.match(r"^[0-9A-F]{40}$", currency_hex):
        errors.append("currency_hex must be 40 uppercase hex characters")
    if not _is_xrpl_address(issuer):
        errors.append("issuer must be a valid r-address")
    valid_categories = frozenset({
        "stablecoin_regulated", "stablecoin_gateway", "native_utility_chain",
        "dex_utility", "defi_lending", "defi_yield", "gaming",
        "wrapped_bridge", "rwa", "community",
        # deliberately excluded: memecoin (machine-never-infers,
        # curator-only — a self-submission cannot claim memecoin);
        # lp_token (mechanical — the walker sets this); the two
        # review-status values (not_yet_reviewed / reviewed_unlabeled
        # are curator-side outcomes, not issuer claims)
    })
    if claimed_category not in valid_categories:
        errors.append(
            f"claimed_category must be one of {sorted(valid_categories)}"
        )
    if not toml_url.startswith("https://"):
        errors.append("toml_url must be an https:// URL")
    if not _looks_like_email(contact_email):
        errors.append("contact_email must be a valid email address")
    if not tos_accepted:
        errors.append(
            "you must accept the Terms of Service to submit"
        )

    if errors:
        return render_template(
            "registry_submit.html",
            feature_open=feature_open,
            errors=errors,
            form=request.form,
            current_locale=(request.accept_languages.best_match(["en"]) or "en"),
        ), 400

    # Per-issuer rate limit: 5 submissions/issuer/7d, enforced via a
    # small tracking table (writable path only when the feature is
    # open — table gets its first rows on the first accepted
    # submission).
    if db.pg_available():
        try:
            with db.pg_connect() as _conn:
                with _conn.cursor() as _cur:
                    _cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS registry_form_submissions (
                            id BIGSERIAL PRIMARY KEY,
                            issuer TEXT NOT NULL,
                            currency_hex TEXT NOT NULL,
                            claimed_category TEXT NOT NULL,
                            toml_url TEXT NOT NULL,
                            contact_email TEXT NOT NULL,
                            submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            two_way_toml_ok BOOLEAN,
                            two_way_toml_error TEXT,
                            landed_history_id BIGINT
                        );
                        CREATE INDEX IF NOT EXISTS registry_form_submissions_issuer_idx
                            ON registry_form_submissions (issuer, submitted_at DESC);
                        """
                    )
                    _cur.execute(
                        """
                        SELECT COUNT(*) FROM registry_form_submissions
                        WHERE issuer = %s
                          AND submitted_at > NOW() - INTERVAL '7 days'
                        """,
                        (issuer,),
                    )
                    n = int(_cur.fetchone()[0])
                    if n >= 5:
                        return (
                            f"rate limit: 5 submissions per issuer per 7 days "
                            f"(seen {n} in the last week for {issuer}). "
                            f"If you believe this is an error, contact via "
                            f"/contact?purpose=attestation-dispute.",
                            429,
                        )
                    # Two-way toml proof (deferred to a walker path —
                    # today we accept the submission and mark
                    # two_way_toml_ok = NULL. The walker verifies
                    # asynchronously and updates the row).
                    _cur.execute(
                        """
                        INSERT INTO registry_form_submissions
                            (issuer, currency_hex, claimed_category,
                             toml_url, contact_email)
                        VALUES (%s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (issuer, currency_hex, claimed_category,
                         toml_url, contact_email),
                    )
                    sub_id = _cur.fetchone()[0]
                    _conn.commit()
        except Exception as e:
            return (
                f"submission storage error: {type(e).__name__}. "
                f"Please retry, or contact via "
                f"/contact?purpose=attestation-dispute if it persists.",
                503,
            )
    else:
        sub_id = None

    return render_template(
        "registry_submit_thanks.html",
        submission_id=sub_id,
        issuer=issuer,
        currency_hex=currency_hex,
        claimed_category=claimed_category,
        current_locale=(request.accept_languages.best_match(["en"]) or "en"),
    )


_THISWEEK_DIR = os.path.join(HERE, "docs", "thisweek")
_THISWEEK_CACHE: dict = {}
_THISWEEK_MTIMES: dict = {}


def _load_thisweek_edition(date_str: str):
    """Read + parse one edition markdown. Returns (front_matter, html_body)
    or (None, None) if not found. Cache invalidates on file mtime advance.

    Charlie fail-safe rule 2026-09-08 late-night: never cache an exception.
    On file-read / parse error, serve the last good cached copy if we have
    one — better a stale render than a 500."""
    import re as _re
    md_path = os.path.join(_THISWEEK_DIR, f"{date_str}.md")
    try:
        mtime = os.path.getmtime(md_path)
    except OSError:
        # File missing entirely — return cached copy if we ever had one,
        # else None (route decides 404 vs 200).
        return _THISWEEK_CACHE.get(date_str, (None, None))
    cached = _THISWEEK_CACHE.get(date_str)
    if cached and _THISWEEK_MTIMES.get(date_str) == mtime:
        return cached
    # Cache miss / stale — try to load fresh. NEVER cache an exception.
    try:
        with open(md_path, "r", encoding="utf-8") as f:
            src = f.read()
        front: dict = {}
        body = src
        m = _re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", src, _re.DOTALL)
        if m:
            raw_front = m.group(1)
            body = m.group(2)
            for line in raw_front.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    front[k.strip()] = v.strip().strip("'\"")
        import markdown as _md
        html = _md.markdown(body, extensions=["fenced_code", "tables", "toc", "attr_list"])
    except Exception:
        # Bad read/parse — keep serving last good copy if we have one.
        if cached:
            return cached
        return None, None
    result = (front, html)
    _THISWEEK_CACHE[date_str] = result
    _THISWEEK_MTIMES[date_str] = mtime
    return result


def _thisweek_is_published(front: dict | None) -> bool:
    """Return True only when the edition's front-matter says it is
    publicly published by BOTH a manual go-flag AND (if present) a
    published_at_utc that is in the past.

    Rule (Charlie 2026-09-13, filed after a timestamp-only gate
    auto-published edition 2026-09-13 at 16:30 UTC before he had
    edited it): a timer NEVER publishes. `published_at_utc` is the
    EARLIEST a thing may go live; it is not the trigger. The trigger
    is `manual_go: true` in the edition's front-matter, committed +
    pushed by Charlie's explicit 'go'.

    Gate:
      - `manual_go: true` AND published_at_utc missing → published
      - `manual_go: true` AND published_at_utc in the past → published
      - `manual_go: true` AND published_at_utc in the future → 404
        (window not yet open; admin preview still 200)
      - `manual_go` absent / false / anything-other-than-True → 404
        (fail-closed; a draft file rides into git for admin preview
        but never surfaces publicly without the explicit go)

    Missing front-matter entirely → 404 (fail-closed)."""
    if not front:
        return False
    # Accept both Python bool True (post-YAML-lib parse) and string
    # 'true' (current line-based frontmatter parser stringifies every
    # value). 2026-09-20 regression fix: pre-fix, str-'true' failed the
    # `is not True` identity check → gate always closed → no weekly
    # edition ever went public since a1941d3 introduced the gate. Any
    # other value (false, missing, garbage) still closes the gate — the
    # "a timer NEVER publishes" invariant is preserved.
    _raw_go = front.get("manual_go")
    if _raw_go is not True and (
        not isinstance(_raw_go, str) or _raw_go.strip().lower() != "true"
    ):
        return False
    val = front.get("published_at_utc")
    if not val:
        return True
    from datetime import datetime as _dt, timezone as _tz
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            when = _dt.strptime(val, fmt)
            if when.tzinfo is None:
                when = when.replace(tzinfo=_tz.utc)
            return _dt.now(_tz.utc) >= when
        except ValueError:
            continue
    # Unparseable published_at_utc, but manual_go is True → treat as
    # published (the explicit go is the load-bearing bit; timestamp
    # is metadata).
    return True


def _list_thisweek_editions(include_unpublished: bool = False):
    """Return sorted list of edition dates (newest first).

    include_unpublished: when False (public path), filter out editions
    whose front-matter published_at_utc is in the future. When True
    (admin preview path), list all editions."""
    import re as _re
    if not os.path.isdir(_THISWEEK_DIR):
        return []
    out = []
    for name in os.listdir(_THISWEEK_DIR):
        m = _re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", name)
        if not m:
            continue
        d = m.group(1)
        if not include_unpublished:
            front, _html = _load_thisweek_edition(d)
            if not _thisweek_is_published(front):
                continue
        out.append(d)
    out.sort(reverse=True)
    return out


@app.route("/thisweek")
@limiter.limit(agent_tier_limit_rate)
def thisweek_canonical():
    """Latest edition of the weekly 'What changed on XRPL' page."""
    editions = _list_thisweek_editions()
    if not editions:
        abort(404, description="no editions published yet")
    return redirect(url_for("thisweek_edition", date_str=editions[0]), code=302)


@app.route("/thisweek/<date_str>")
@limiter.limit(agent_tier_limit_rate)
def thisweek_edition(date_str):
    import re as _re
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        abort(404)
    front, html = _load_thisweek_edition(date_str)
    if html is None:
        abort(404, description=f"no edition for {date_str}")
    # Publish gate: future-dated editions 404 to public. See
    # /admin/thisweek/preview/<date> for Bearer/cookie-gated preview.
    if not _thisweek_is_published(front):
        abort(404, description=f"no edition for {date_str}")
    editions = _list_thisweek_editions()
    return render_template(
        "thisweek.html",
        edition_date=date_str,
        front=front,
        body_html=html,
        editions=editions,
        current_locale=(request.accept_languages.best_match(["en"]) or "en"),
    )


@app.route("/admin/thisweek/preview/<date_str>")
def admin_thisweek_preview(date_str):
    """Admin preview of a /thisweek edition regardless of published_at_utc.
    Same template as public /thisweek/<date>, but reachable while the
    edition is future-dated (draft state). Charlie ruling 2026-09-08
    evening — Saturday editorial pass path.

    Auth: same as other /admin/* routes (Bearer header OR admin_token
    cookie set via POST /admin/set-token). Unauthed → login form."""
    tok_present = bool((os.environ.get("ADMIN_TOKEN") or "").strip())
    if not tok_present:
        return ("admin console disabled — ADMIN_TOKEN env not set", 503)
    ok, _err = _admin_authed(request)
    if not ok:
        return render_template("admin_token_review_login.html",
                                current_locale=(request.accept_languages.best_match(["en"]) or "en"))

    import re as _re
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        abort(404)
    front, html = _load_thisweek_edition(date_str)
    if html is None:
        abort(404, description=f"no edition for {date_str}")
    published = _thisweek_is_published(front)
    editions = _list_thisweek_editions(include_unpublished=True)
    # Render the normal thisweek template. Downstream can tell it's a
    # preview from the front-matter's published_at_utc being in the future.
    return render_template(
        "thisweek.html",
        edition_date=date_str,
        front=front,
        body_html=html,
        editions=editions,
        admin_preview=True,
        admin_preview_published=published,
        current_locale=(request.accept_languages.best_match(["en"]) or "en"),
    )


@app.route("/thisweek/<date_str>.json")
@limiter.limit(agent_tier_limit_rate)
def thisweek_edition_json(date_str):
    """JSON twin of an edition — front-matter + body html + canonical URL.
    Publish gate parallels /thisweek/<date>: future-dated editions 404."""
    import re as _re
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        abort(404)
    front, html = _load_thisweek_edition(date_str)
    if html is None or not _thisweek_is_published(front):
        abort(404)
    resp = jsonify({
        "date": date_str,
        "front_matter": front,
        "body_html": html,
        "canonical_url": f"{SITE_URL}/thisweek/{date_str}",
    })
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/thisweek.xml")
@limiter.limit(agent_tier_limit_rate)
def thisweek_rss():
    """RSS 2.0 feed of the last 10 editions."""
    editions = _list_thisweek_editions()[:10]
    items_xml = ""
    for d in editions:
        front, html = _load_thisweek_edition(d)
        if front is None:
            continue
        title = f"This week on XRPL — {d}"
        link = f"{SITE_URL}/thisweek/{d}"
        pub_date = front.get("published_at_utc", d + "T16:30:00Z")
        teaser = front.get("summary", "")
        # Escape XML minimally
        def esc(s):
            return (s.replace("&", "&amp;").replace("<", "&lt;")
                     .replace(">", "&gt;").replace("\"", "&quot;"))
        items_xml += (
            f"    <item>\n"
            f"      <title>{esc(title)}</title>\n"
            f"      <link>{esc(link)}</link>\n"
            f"      <guid isPermaLink=\"true\">{esc(link)}</guid>\n"
            f"      <pubDate>{esc(pub_date)}</pubDate>\n"
            f"      <description>{esc(teaser)}</description>\n"
            f"    </item>\n"
        )
    body = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<rss version=\"2.0\">\n"
        "  <channel>\n"
        f"    <title>This week on XRPL — xrpldashboard</title>\n"
        f"    <link>{SITE_URL}/thisweek</link>\n"
        "    <description>Weekly Sunday post pairing the loudest XRP news with the on-chain reality, each item linked to the on-site page that shows it.</description>\n"
        f"    <language>en-us</language>\n"
        f"{items_xml}"
        "  </channel>\n"
        "</rss>\n"
    )
    resp = Response(body, mimetype="application/rss+xml")
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/registry/taxonomy")
def registry_taxonomy():
    """Public taxonomy vocabulary for the XRPL Token Registry.

    Renders docs/registry/taxonomy_v1.md (approved 2026-09-07) as HTML
    so anyone — human, LLM crawler, integrator — can read the exact
    definitions, rules, evidence sources, and boundaries in one canonical
    place. The version string is anchored in the daily signed snapshot
    via the registry_state meta metric, so this page's contents are
    tamper-evident: a verifier can point at any historical snapshot and
    prove which taxonomy version was live on that date.
    """
    html, version, mtime, is_stale = _render_taxonomy_html()
    if not html:
        return "taxonomy doc unavailable", 503
    return render_template(
        "registry_taxonomy.html",
        taxonomy_html=html,
        taxonomy_version=version,
        taxonomy_mtime_utc=(
            datetime.fromtimestamp(mtime, timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            if mtime else None
        ),
        taxonomy_is_stale=is_stale,
        current_locale=(request.accept_languages.best_match(["en"]) or "en"),
    )


@app.route("/connect")
def connect():
    """The 60-second onboarding page for AI agents wiring into the live
    public MCP endpoint. Two config paths (Custom Connector UI, mcp-remote
    bridge), three sample prompts (primitive / aggregation / verify), the
    beta window, the enforced 600/hr limit, and the honest-limits section.
    Anchor #connect-in-60-seconds is stable — /agents.json.mcp_servers[0]
    .connect_docs, /llms.txt, and the directory-submission specs all
    point at it."""
    return render_template(
        "connect.html",
        last_verified=LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
        # Same source openapi.json reports as info.x-mcp-tools.tool_count,
        # so the page and the spec cannot disagree again (they read 15 vs 19
        # on 2027-01-01).
        tool_count=len(AGENT_TIER_MCP_INVENTORY_ENRICHED),
    )


# ─────────────────────────────────────────────────────────────────
# Per-directory /connect/<slug> redirect layer (added 2026-08-12 for
# the 3→9 MCP directory expansion). Two purposes:
#
# 1. Belt-and-suspenders backup to ?ref=<slug> URLs. If any directory
#    strips query strings when displaying or handing the URL to a
#    client, the /connect/<slug> path 302s to the ref-tagged endpoint
#    server-side — the query re-attaches at the transport hop the
#    client can't strip. Verified 2026-08-12: mcp-remote@latest
#    (Cursor + Claude Desktop's bridge) preserves query strings, so
#    the primary path already works; this is defense in depth.
#
# 2. Attribution watermark on the redirect itself. The click stamps
#    a walker_health row `mcp_connect_redirect` with ref=<slug> BEFORE
#    the 302, so a click that never completes the MCP handshake (agent
#    fetched the URL then closed) is still counted at the directory
#    layer. The MCP-session-start stamp counts sessions that actually
#    call a tool; the redirect stamp counts arrivals at the door.
#
# Allowlist is the closed set of nine directories (three live + six
# expansion). New directory ⇒ add the slug here + submit. Slugs match
# the ref-tag capture rules in mcp_session_rate_limit._normalize_ref.
# ─────────────────────────────────────────────────────────────────

CONNECT_REDIRECT_SLUGS: frozenset[str] = frozenset({
    # Three live (2026-08-05):
    "anthropic",     # Official MCP Registry (registry.modelcontextprotocol.io)
    "smithery",      # smithery.ai
    "glama",         # glama.ai/mcp/servers
    # Six-directory expansion (2026-08-12):
    "mcpso",         # mcp.so
    "allmcps",       # allmcps.com
    "mcpmarket",     # mcpmarket.com
    "pulse",         # pulsemcp.com — pending waitlist as of 2026-08-12
    "cursor",        # docs.cursor.com/tools/mcp (future submission)
    "openai",        # OpenAI directory (research task)
    # Reserved (organic + operational):
    "direct",        # URL typed / shared in DMs — not from a directory
    "readme",        # arrivals from README badge click
})
MCP_PUBLIC_URL = "https://mcp.xrpldashboard.com/mcp"


@app.route("/connect/<slug>")
def connect_redirect(slug: str):
    """302-redirect a directory click to the ref-tagged MCP endpoint.

    Unknown slugs fall through to /connect (the human onboarding page)
    with a 302 too — no 404 for typos, so a mildly-mangled URL still
    reaches the docs. The stamp only fires on slugs in the allowlist
    (unknown slugs are user-typo noise, not counted).
    """
    slug_norm = (slug or "").strip().lower()
    if slug_norm in CONNECT_REDIRECT_SLUGS:
        _stamp_connect_redirect(slug_norm)
        return redirect(f"{MCP_PUBLIC_URL}?ref={slug_norm}", code=302)
    return redirect("/connect#connect-in-60-seconds", code=302)


def _stamp_connect_redirect(slug: str) -> None:
    """Best-effort walker_health stamp for the redirect-time click.

    Silent-skip on any DB failure — attribution is observability, not
    a gate; a Neon outage must not break the redirect path. Same
    discipline as :func:`stamp_rate_limit_hit`.
    """
    try:
        import db as _db
        _db.write_walker_health_end(
            "mcp_connect_redirect",
            ok=True,
            message=f"ref={slug}",
        )
    except Exception:  # noqa: BLE001 — best-effort attribution
        pass


# ─────────────────────────────────────────────────────────────────
# Queryable claims layer (shipped 2026-08-04 per docs/PAID_MACHINE_TIER_DESIGN.md
# § 3.1). Every CLAIMS.yaml entry gets a permanent resolvable URI
# under /claims/xrpl.<domain>.<series>. See claims_endpoint.py for
# the URI scheme, sovereignty classification, and JSON shape. Also
# emits a machine-readable index at /claims/index.json (content-
# negotiated: JSON when Accept: application/json OR path suffix
# `.json`; HTML otherwise).
import claims_endpoint  # noqa: E402


def _claims_wants_json() -> bool:
    accept = (request.headers.get("Accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


@app.route("/claims")
def claims_index():
    """Human-readable index of every catalogued public claim on the
    site. Groups by page/domain, colors by sovereignty tier (green =
    sovereign / signable, yellow = public-node dependent OR no
    independent cross-check yet, red = third-party derived and
    permanently free-only per rule #3). This is free-tier substrate
    for the future paid tier — agents discover which claims are
    currently backed by SOVEREIGN data before hitting anything paid.
    See docs/PAID_MACHINE_TIER_DESIGN.md § 3.1."""
    if _claims_wants_json():
        resp = make_response(jsonify(claims_endpoint.index_json(SITE_URL, f"{SITE_URL}/methodology#for-ai-agents")))
        resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
        return resp
    grouped = claims_endpoint.by_domain()
    totals = claims_endpoint.status_totals()
    resp = make_response(render_template(
        "claims_index.html",
        grouped=grouped,
        totals=totals,
        last_verified=LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
    ))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/claims/index.json")
def claims_index_json():
    """Machine-readable claims index. Same payload as
    /claims with `Accept: application/json`."""
    resp = make_response(jsonify(claims_endpoint.index_json(SITE_URL, f"{SITE_URL}/methodology#for-ai-agents")))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/claims/<uri>")
def claim_detail(uri):
    """Per-claim status page. Content-negotiated — JSON when
    `Accept: application/json` OR the URI carries a `.json` suffix;
    HTML otherwise. The URI scheme is permanent (once agents cite
    a URI, it will keep resolving; new URIs are additive only)."""
    wants_json = False
    if uri.endswith(".json"):
        wants_json = True
        uri = uri[:-5]
    else:
        wants_json = _claims_wants_json()

    if not claims_endpoint.is_valid_uri(uri):
        if wants_json:
            return jsonify({
                "error": "invalid_uri",
                "expected_scheme": "xrpl.<domain>.<series>",
                "index_url": f"{SITE_URL}/claims/index.json",
            }), 400
        abort(404)

    entry = claims_endpoint.get_claim(uri)
    if entry is None:
        if wants_json:
            return jsonify({
                "error": "unknown_claim",
                "uri": uri,
                "index_url": f"{SITE_URL}/claims/index.json",
            }), 404
        abort(404)

    if wants_json:
        resp = make_response(jsonify(claims_endpoint.claim_json(entry, SITE_URL, f"{SITE_URL}/methodology#for-ai-agents")))
        resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
        return resp
    resp = make_response(render_template(
        "claim_detail.html",
        claim=entry,
        last_verified=LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
    ))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/observatory")
@limiter.limit(agent_tier_limit_rate)
def observatory():
    """AI Web Observatory — public narrative, private instrument
    (Charlie ruling 2026-09-21 Mon PM, item 3).

    Weekly view, ONE WEEK DELAYED. Shows only:
    - AI + search crawler hits by (crawler, page-family, day) for
      a full 7-day window ending one week ago.
    - Top 5 token pages (names only) fetched by AI crawlers in the
      same window.
    - Nothing about human visitors, ever.
    - No hourly granularity, no per-endpoint detail, no exact query
      strings.

    Data source: `ai_crawler_daily_rollup` (walker-written; hourly
    cadence via ai_crawler_daily_rollup_walker.py). Self-probes are
    excluded upstream — walker reads from ai_crawler_hits which only
    stamps rows for classified crawler UAs.
    """
    import datetime as _dt
    today = _dt.date.today()
    # Charlie ruling 2026-09-23 Wed: two windows, never empty.
    #   FINAL window: [today - 14, today - 7) — one full completed week
    #                 (settled, deduped, safe to publish).
    #   LIVE window:  [today - 7,  today)     — current rolling 7 days,
    #                 updates daily. Labeled 'live — updating daily'.
    final_end = today - _dt.timedelta(days=7)
    final_start = final_end - _dt.timedelta(days=7)
    live_end = today
    live_start = live_end - _dt.timedelta(days=7)

    def _fetch_rollup(w_start, w_end, table="ai_crawler_sitewide_daily_rollup"):
        """Return (by_crawler, families_sorted, total_hits) for the window.
        Defaults to the site-wide rollup (page_views classifier, all paths,
        self-probe + SEO excluded); pass table='ai_crawler_daily_rollup' for
        the agent-tier sub-view ("what they fetch to verify")."""
        rows = []
        if db.pg_available():
            try:
                with db.pg_connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            f"SELECT as_of_date, ua_class, page_family, hits "
                            f"FROM {table} "
                            f"WHERE as_of_date >= %s AND as_of_date < %s "
                            f"ORDER BY as_of_date, ua_class, page_family",
                            (w_start.isoformat(), w_end.isoformat()),
                        )
                        rows = [(r[0].isoformat(), r[1], r[2], int(r[3]))
                                for r in cur.fetchall()]
            except Exception:
                rows = []
        by_crawler = {}
        fams = set()
        total = 0
        for _d, ua_class, family, hits in rows:
            d = by_crawler.setdefault(ua_class, {})
            d[family] = d.get(family, 0) + hits
            fams.add(family)
            total += hits
        sorted_c = sorted(by_crawler.items(), key=lambda kv: -sum(kv[1].values()))
        return sorted_c, sorted(fams), total

    def _fetch_top_tokens(w_start, w_end):
        pages = []
        if db.pg_available():
            try:
                import token_names as _tn
                names_map = _tn.load_display_map() if hasattr(_tn, "load_display_map") else {}
                with db.pg_connect() as conn:
                    with conn.cursor() as cur:
                        start_ts = int(_dt.datetime.combine(
                            w_start, _dt.time.min,
                        ).replace(tzinfo=_dt.timezone.utc).timestamp())
                        end_ts = int(_dt.datetime.combine(
                            w_end, _dt.time.min,
                        ).replace(tzinfo=_dt.timezone.utc).timestamp())
                        cur.execute(
                            "SELECT path, COUNT(*) AS hits "
                            "FROM ai_crawler_hits "
                            "WHERE ts >= %s AND ts < %s "
                            "  AND path LIKE '/token/%%' "
                            "  AND ua_class IS NOT NULL AND ua_class <> '' "
                            "GROUP BY path ORDER BY hits DESC LIMIT 5",
                            (start_ts, end_ts),
                        )
                        for path, hits in cur.fetchall():
                            parts = (path or "").split("/")
                            display = "?"
                            if len(parts) >= 4:
                                cur_hex, issuer = parts[2], parts[3]
                                key = (cur_hex, issuer)
                                display = names_map.get(key) or cur_hex[:8]
                            pages.append((display, int(hits)))
            except Exception:
                pages = []
        return pages

    # Primary view: site-wide rollup (page_views classifier across ALL paths,
    # self-probe + SEO excluded). Sub-view: agent-tier rollup (what they
    # fetch to verify from the 9 well-known files).
    final_crawlers, final_families, final_total = _fetch_rollup(final_start, final_end)
    live_crawlers,  live_families,  live_total  = _fetch_rollup(live_start,  live_end)
    final_agent, final_agent_fams, final_agent_total = _fetch_rollup(
        final_start, final_end, table="ai_crawler_daily_rollup")
    live_agent, live_agent_fams, live_agent_total = _fetch_rollup(
        live_start, live_end, table="ai_crawler_daily_rollup")
    final_top_tokens = _fetch_top_tokens(final_start, final_end)
    live_top_tokens  = _fetch_top_tokens(live_start,  live_end)

    # Group each window's crawlers into the four kind buckets (Charlie
    # ruling 2026-09-23 Wed 07:35 ET): ai-answer, training, search-seo,
    # scraper. Headline + primary table restricted to ai-answer; the
    # other three render as sub-tables below. UNLISTED stays out of the
    # buckets and renders as a separate unclassified count.
    import agent_tier_rate_limit as _atrl

    def _bucketize(crawlers):
        """Return (buckets_dict, unlisted_hits) where buckets_dict maps
        bucket_key -> list of (ua_class, per_family) tuples ordered by
        hits desc."""
        buckets = {b: [] for b in _atrl.BUCKET_ORDER}
        unlisted = 0
        for ua_class, per_family in crawlers:
            if ua_class and ua_class.upper() == "UNLISTED":
                unlisted += sum(per_family.values())
                continue
            b = _atrl.bucket_for(ua_class)
            buckets[b].append((ua_class, per_family))
        return buckets, unlisted

    def _bucket_total(bucket_rows):
        return sum(sum(pf.values()) for _uc, pf in bucket_rows)

    live_buckets, live_unlisted = _bucketize(live_crawlers)
    final_buckets, final_unlisted = _bucketize(final_crawlers)

    def _families_for(bucket_rows):
        fams = set()
        for _uc, pf in bucket_rows:
            fams.update(pf.keys())
        return sorted(fams)

    live_ai_answer = live_buckets["ai-answer"]
    live_ai_answer_fams = _families_for(live_ai_answer)
    live_ai_answer_total = _bucket_total(live_ai_answer)
    final_ai_answer = final_buckets["ai-answer"]
    final_ai_answer_fams = _families_for(final_ai_answer)
    final_ai_answer_total = _bucket_total(final_ai_answer)

    # "So what" line: restricted to AI answer engines (Charlie ruling
    # 2026-09-23 Wed 07:35 ET). Names the top AI-answer crawler; if
    # none in the live window, falls back to the completed week; if
    # still none, honest empty copy.
    so_what = None
    if live_ai_answer:
        top_ua, top_per = live_ai_answer[0]
        so_what = (
            f"{live_ai_answer_total:,} AI-answer crawler hits in the last 7 days "
            f"across {len(live_ai_answer)} answer-engine classes — {top_ua} is the "
            f"most active ({sum(top_per.values()):,} hits)."
        )
    elif final_ai_answer:
        top_ua, top_per = final_ai_answer[0]
        so_what = (
            f"No AI-answer crawler traffic in the last 7 days yet — the completed "
            f"week ({final_start.isoformat()} → {final_end.isoformat()}) had "
            f"{final_ai_answer_total:,} hits led by {top_ua}."
        )
    else:
        so_what = (
            "No AI-answer crawler traffic in either the current or completed week. "
            "The classifier is running — new hits will surface tomorrow."
        )

    # Non-AI buckets for the sub-tables below the headline.
    def _pack_buckets(buckets):
        packed = []
        for b in _atrl.BUCKET_ORDER:
            if b == "ai-answer":
                continue
            rows = buckets.get(b) or []
            if not rows:
                continue
            packed.append({
                "key": b,
                "label": _atrl.BUCKET_LABELS[b],
                "rows": rows,
                "fams": _families_for(rows),
                "total": _bucket_total(rows),
            })
        return packed

    live_other_buckets = _pack_buckets(live_buckets)
    final_other_buckets = _pack_buckets(final_buckets)

    # ── Human-referral panel (Charlie ruling 2026-09-23 Wed 13:32 ET,
    # build #4): "does AI send humans?". Readers arriving from an AI
    # answer engine's public UI (chatgpt.com, perplexity.ai, claude.ai,
    # gemini.google.com, copilot.microsoft.com) — by day + landing page.
    # Self-probes excluded; page_views is the source.
    ai_referral_patterns = [
        ("chatgpt.com",   "%chatgpt.%"),
        ("perplexity.ai", "%perplexity.%"),
        ("claude.ai",     "%claude.%"),
        ("gemini",        "%gemini.%"),
        ("copilot",       "%copilot.%"),
    ]
    ai_referral_by_source: list[dict] = []
    if db.pg_available():
        try:
            import agent_tier_rate_limit as _atrl_hr
            from public_analytics_filters import SELF_PROBE_UA_FRAGMENTS as _SELF_HR
            self_pats = [f"%{f}%" for f in _SELF_HR]
            cutoff_ts = int((_dt.datetime.now(_dt.timezone.utc)
                             - _dt.timedelta(days=14)).timestamp())
            with db.pg_connect() as conn, conn.cursor() as cur:
                for label, pat in ai_referral_patterns:
                    cur.execute("""
                        SELECT (to_timestamp(ts) AT TIME ZONE 'America/New_York')::date AS et_date,
                               COUNT(*) AS humans,
                               (ARRAY_AGG(path ORDER BY ts DESC))[1:3] AS recent_paths
                          FROM page_views
                         WHERE ts >= %s
                           AND referrer ILIKE %s
                           AND is_bot IS NULL
                           AND NOT (COALESCE(user_agent,'') ILIKE ANY(%s))
                         GROUP BY et_date
                         ORDER BY et_date DESC
                    """, (cutoff_ts, pat, self_pats))
                    days = []
                    total = 0
                    for et_date, humans, paths in cur.fetchall():
                        days.append({
                            "date": et_date.isoformat(),
                            "humans": int(humans),
                            "recent_paths": [p for p in (paths or []) if p][:3],
                        })
                        total += int(humans)
                    ai_referral_by_source.append({
                        "source": label,
                        "total": total,
                        "days": days,
                    })
        except Exception:
            ai_referral_by_source = []

    return render_template(
        "observatory.html",
        final_window_start=final_start.isoformat(),
        final_window_end=final_end.isoformat(),
        final_ai_answer=final_ai_answer,
        final_ai_answer_fams=final_ai_answer_fams,
        final_ai_answer_total=final_ai_answer_total,
        final_other_buckets=final_other_buckets,
        final_total=final_total,
        final_top_tokens=final_top_tokens,
        final_unlisted=final_unlisted,
        final_agent=final_agent,
        final_agent_fams=final_agent_fams,
        final_agent_total=final_agent_total,
        live_window_start=live_start.isoformat(),
        live_window_end=live_end.isoformat(),
        live_ai_answer=live_ai_answer,
        live_ai_answer_fams=live_ai_answer_fams,
        live_ai_answer_total=live_ai_answer_total,
        live_other_buckets=live_other_buckets,
        live_total=live_total,
        live_top_tokens=live_top_tokens,
        live_unlisted=live_unlisted,
        live_agent=live_agent,
        live_agent_fams=live_agent_fams,
        live_agent_total=live_agent_total,
        ai_referral_by_source=ai_referral_by_source,
        so_what=so_what,
    )


@app.route("/regulation")
def regulation():
    """Plain-English legislative-status tracker for the CLARITY Act
    (H.R. 3633). Manually curated. Every claim links to a primary
    source. Explicitly non-advisory: no price, no prediction, no
    investment framing. See CLAIMS.yaml /regulation block."""
    try:
        last_dt = datetime.strptime(LAST_VERIFIED_REGULATION, "%Y-%m-%d").date()
        days_since = (date.today() - last_dt).days
    except Exception:
        days_since = 0
    # Cloture vote day-name and formatted date, COMPUTED from the
    # constant — never typed on the page (Charlie ruling 2026-09-14).
    _cloture_dt = datetime.strptime(CLARITY_CLOTURE_DATE, "%Y-%m-%d")
    _month_abbrev = {
        1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "June",
        7: "July", 8: "Aug", 9: "Sept", 10: "Oct", 11: "Nov", 12: "Dec",
    }[_cloture_dt.month]
    cloture_when_full = (
        f"{_cloture_dt.strftime('%A')}, {_month_abbrev} {_cloture_dt.day}, "
        f"{CLARITY_CLOTURE_TIME_ET} ({CLARITY_CLOTURE_TIME_UTC})"
    )
    return render_template(
        "regulation.html",
        # ONE date for the whole page (Charlie ruling 2026-12-08). The status
        # header, the staleness banner and the footer all read this single
        # constant and say "Last verified". Previously the status block
        # hard-coded its own literal date while the banner and footer rendered
        # the constant, so the page showed three different dates at once and
        # the rendered pair was 80 days stale.
        last_verified_iso=LAST_VERIFIED_REGULATION,
        corrections=_visible_regulation_corrections(),
        days_since=days_since,
        cloture_when_full=cloture_when_full,
        cloture_date_iso=CLARITY_CLOTURE_DATE,
        # CFTC comment-window status, COMPUTED from each notice's
        # comments_close_on rather than typed as prose (2026-12-09). Both
        # lines used to say "is open for public comment until <date>"
        # literally, so the day after a window closed the page kept
        # inviting comments on a rulemaking that had stopped taking them.
        comment_phrases=regulation_comment_phrases(),
    )


@app.route("/learn")
def learn():
    """Plain-language XRPL explainer for visitors who don't already know
    what a blockchain is. Hero shows the current validated ledger index
    server-side with an 'as of' timestamp — truthful static signal, not a
    fake liveness label. Phase 2 will swap in a real live heartbeat widget."""
    p = None
    try:
        p = fetch_pulse_cached()
    except Exception:
        p = None
    if p and not p.get("error"):
        ledger_index = p.get("ledger_index")
        as_of_unix = int(time.time())
    else:
        ledger_index = None
        as_of_unix = None
    return render_template(
        "learn.html",
        ledger_index=ledger_index,
        as_of_unix=as_of_unix,
    )


def _activation_timeline_ctx(majority_reached_iso, activation_eta_iso,
                             flag_counter, enabled, restarted_iso=None,
                             now=None):
    """PART 3 (2026-10-02): compute the 6-step 'what happens when an amendment
    activates' timeline statuses from LIVE data. Facts only; every status is
    DONE / NOW / WAITING, derived, never hand-set.

    Inputs (all optional / best-effort):
      majority_reached_iso : ISO when the 14-day majority clock started
                             (or restarted). Drives step 1.
      activation_eta_iso   : ISO 14 days after majority_reached (step 1 ETA).
      flag_counter         : dict from roll_call_card.flag_ledger_counter
                             (step 2 ledgers remaining; steps 3/4 ledger nums).
      enabled              : True once the amendment is in the live enabled set
                             (steps 4-6 DONE).
      restarted_iso        : ISO of the most recent countdown restart, if the
                             14-day clock restarted (uses existing restart
                             handling; we do NOT invent a new rule).

    Returns a dict the template renders; None if we lack the minimum inputs.
    """
    now = now or datetime.now(timezone.utc)

    def _parse(iso):
        if not iso:
            return None
        try:
            return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        except ValueError:
            return None

    reached = _parse(majority_reached_iso)
    # Step 1: 14-day majority clock. days/hours elapsed of 14.
    days_elapsed = hours_elapsed = None
    step1_status = "waiting"
    fourteen_days = timedelta(days=14)
    if reached is not None:
        elapsed = now - reached
        if elapsed.total_seconds() < 0:
            elapsed = timedelta(0)
        days_elapsed = elapsed.days
        hours_elapsed = int(elapsed.total_seconds() // 3600) - days_elapsed * 24
        step1_status = "done" if elapsed >= fourteen_days else "now"
    if enabled:
        step1_status = "done"

    # Step 2: waiting for the next flag ledger (every 256 ledgers).
    ledgers_remaining = None
    next_flag_ledger = None
    if flag_counter:
        ledgers_remaining = flag_counter.get("ledgers_remaining")
        next_flag_ledger = flag_counter.get("next_flag_ledger")
    clock_done = (step1_status == "done")
    if enabled:
        step2_status = "done"
    elif clock_done:
        step2_status = "now"
    else:
        step2_status = "waiting"

    # Steps 3 (flag+1) and 4 (flag+2): ledger numbers off the NEXT flag ledger.
    # PART A fix (2026-10-02): these numbers are only truthful once the 14-day
    # clock is DONE and we are now waiting on the very next flag ledger to
    # enable. At 0 or 13 days the real enabling flag is days away (unknown), and
    # for an already-enabled amendment the next flag ledger is a FUTURE ledger
    # that has nothing to do with the past enabling event. So only expose the
    # numbers in the "clock done, not yet enabled" window; None everywhere else.
    clock_done_pre = (reached is not None and (now - reached) >= fourteen_days)
    if enabled:
        clock_done_pre = True  # step 1 is done once enabled
    show_flag_numbers = bool(clock_done_pre and not enabled and next_flag_ledger)
    flag_plus_1 = (next_flag_ledger + 1) if show_flag_numbers else None
    flag_plus_2 = (next_flag_ledger + 2) if show_flag_numbers else None
    # ITEM 2 (Charlie 2026-10-04): gate step 2's numbers EXACTLY like steps
    # 3/4 above. flag_ledger_counter() returns the next flag ledger off the
    # CURRENT validated ledger — minutes away — which is NOT the flag ledger
    # that activates THIS amendment (that is the first flag ledger after its
    # own 14 days end, days away). Outside the "clock done, not yet enabled"
    # window those numbers are not true for this amendment, so we stop
    # exposing them; the template's existing guards then render nothing.
    # flag_ledger_counter() itself is NOT changed.
    if not show_flag_numbers:
        ledgers_remaining = None
        next_flag_ledger = None
    step3_status = "done" if enabled else "waiting"
    step4_status = "done" if enabled else "waiting"
    # Step 5 (permanent) and 6 (unupgraded servers become amendment-blocked):
    # both are consequences that hold once the amendment is enabled.
    step5_status = "done" if enabled else "waiting"
    step6_status = "done" if enabled else "waiting"

    # PIECE A (Charlie 2026-10-04): one timing anchor shared by steps 2-6.
    # Once the 14-day clock ends (activation_eta_iso), the first flag ledger
    # lands up to ~16.5 min later; the change is recorded one ledger after it
    # (~4s), and the amendment turns on one ledger after that (~4s). Steps 5
    # and 6 take effect at that same instant. So every one of steps 2-6 is
    # finished within ~17 minutes of the clock ending. The spread between
    # those steps is seconds, invisible at minute granularity, so they share
    # ONE value rather than five near-identical ones.
    #
    # None when activation_eta_iso is absent (notably the finished/enabled
    # example, which passes none), so the line self-hides there with no extra
    # gate. The headline's own "projected activation" is deliberately left
    # untouched; this is a derived display value only.
    steps_complete_eta_iso = None
    _activation_dt = _parse(activation_eta_iso)
    if _activation_dt is not None:
        steps_complete_eta_iso = (
            _activation_dt.astimezone(timezone.utc) + timedelta(minutes=17)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "enabled": bool(enabled),
        "steps_complete_eta_iso": steps_complete_eta_iso,
        "restarted": bool(restarted_iso),
        "restarted_iso": restarted_iso,
        "majority_reached_iso": majority_reached_iso,
        "activation_eta_iso": activation_eta_iso,
        "days_elapsed": days_elapsed,
        "hours_elapsed": hours_elapsed,
        "ledgers_remaining": ledgers_remaining,
        "next_flag_ledger": next_flag_ledger,
        "flag_plus_1": flag_plus_1,
        "flag_plus_2": flag_plus_2,
        "steps": {
            1: step1_status, 2: step2_status, 3: step3_status,
            4: step4_status, 5: step5_status, 6: step6_status,
        },
    }


# ── swallowed-failure logging (Charlie 2026-10-10) ────────────────────────
# The render-killer guards below deliberately swallow failures so /amendments
# never 500s. Until now they logged NOTHING, so a vanished roll-call card left
# no trace at all: on 2026-10-10 a stale monkeypatch signature raised TypeError
# inside one of these guards and the card simply disappeared, costing a full
# bisect to find. One warning makes that a single log line instead.
#
# Rate limited to once per 10 minutes per (site, exception type): a persistent
# failure cannot flood the log, while a NEW failure mode still surfaces on its
# first occurrence rather than waiting out someone else's cooldown.
_SILENT_GUARD_LOG_INTERVAL_S = 600
_silent_guard_last_logged: dict[str, float] = {}


def _log_silent_guard(where, exc):
    """Warn once per interval per (site, error type). Returns True if logged.

    monotonic() on purpose - a wall-clock jump must not unmute or mute this.
    Never raises: a logging problem must not break the guard it reports on.
    """
    try:
        key = f"{where}:{type(exc).__name__}"
        now = time.monotonic()
        last = _silent_guard_last_logged.get(key)
        if last is not None and (now - last) < _SILENT_GUARD_LOG_INTERVAL_S:
            return False
        _silent_guard_last_logged[key] = now
        app.logger.warning("%s unavailable (swallowed): %s: %s",
                           where, type(exc).__name__, exc)
        return True
    except Exception:  # noqa: BLE001
        return False


@app.route("/amendments")
def amendments():
    """Live in-flight amendment tracker. Reads the public `feature` RPC
    + the Amendments ledger object so the page reflects exactly what
    validators are currently voting on — including the rare case where
    a hash sits in Majorities but the responding node has no definition
    for it (i.e. validators on a newer build voting on something current
    released rippled binaries don't carry). Plain-English summaries are
    hand-edited per amendment; truth-first guardrail: the page never
    speculates on what an unrecognized hash does, only on the verifiable
    facts (hash, majority close time, projected activation if majority
    holds, link to off-ledger metadata if any)."""
    state = fetch_amendments_state_cached()
    # Majority-history timeline (Charlie 2026-09-25): gained/lost/regained
    # transitions recorded by amendment_majority_walker at flag-ledger
    # granularity, so click-throughs from press citing a since-reset
    # activation date see WHY the live date differs. Facts only; copy in
    # the template is Charlie's. Read is best-effort — a DB hiccup must
    # never 500 the page (the render-killer lesson from the /rwa 55h
    # outage). Falls back to [] and the timeline block hides.
    majority_history = _load_amendment_majority_history()
    # Sourcing disclosure (Charlie 2026-09-25 own-node switch): the page
    # reads sovereign-first via SovereignFetcher; `sourcing` reports whether
    # our own node served the fetch ('sovereign') or it cascaded to public
    # XRPL ('fallback-public-rpc' / 'public-no-tunnel-configured'). The
    # banner + footer key off page_sourcing so the disclosure always matches
    # the ACTUAL source of this render, never a hardcoded endpoint name.
    page_sourcing = state.get("sourcing") or "sovereign"
    # Validator roll-call card (design approved 2026-09-25; counts only per
    # the 2026-09-26 standing rule). Double-gated: ROLL_CALL_CARD_ENABLED env
    # + hard NOT_BEFORE (24 h after the first recorded round). Best-effort
    # read — None hides the card, never 500s the page.
    # Live node build, for the version strings this page used to TYPE
    # (2026-12-15). Initialised outside the roll-call try below, because that
    # block can fail on its own and must not take the version with it.
    #
    # GATED ON SOURCING: fetch_pulse_cached is sovereign-FIRST but falls back
    # to public XRPL infra, and build_version always describes whichever node
    # answered. Printing it as "our node" without this check would name a
    # stranger's build as ours in exactly the situation where our node was
    # unreachable. None -> the template omits the version rather than guessing.
    node_version = None
    try:
        import roll_call_card
        # LEDGER TRUTH for the per-amendment Holding/Countdown-restarted headline:
        # {HASH_UPPER: active}, active = removed_iso is None on the newest epoch.
        # This alone drives the headline; the vote count never does (Charlie
        # 2026-09-27 bug fix). A regained amendment is active -> Holding.
        majority_active = {}
        _enabled_hashes_hist = set()
        for _mh in (majority_history or []):
            _h = (_mh.get("hash") or "").upper()
            if not _h:
                continue
            # 2026-10-07: an ENABLED epoch is neither "Holding" nor
            # "Countdown restarted". Drop the hash from the headline map so
            # the roll-call card gets None and omits the headline.
            if _mh.get("enabled"):
                _enabled_hashes_hist.add(_h)
                continue
            # majority_history is newest-first per amendment; the first row we
            # see for a hash is its current epoch. active True wins for the hash.
            if _h not in majority_active:
                majority_active[_h] = bool(_mh.get("active"))
            elif _mh.get("active"):
                majority_active[_h] = True
        for _h in _enabled_hashes_hist:
            majority_active.pop(_h, None)
        # ITEM 4 (Charlie 2026-10-02): feed the roll-call card the LIVE
        # validated ledger from network_pulse (sovereign-first) so its
        # flag-ledger counter is computed from the current tip, never the
        # recorder's stale voting_ledger. Best-effort: a pulse hiccup -> None
        # -> the counter simply doesn't render (render-killer rule).
        _live_ledger = None
        try:
            _pulse = fetch_pulse_cached()
            if _pulse and not _pulse.get("error"):
                _live_ledger = _pulse.get("ledger_index")
                if _pulse.get("sourcing") == "sovereign":
                    node_version = _pulse.get("build_version") or None
        except Exception as e:  # noqa: BLE001
            _log_silent_guard("network_pulse (flag counter)", e)
            _live_ledger = None
        roll_call = roll_call_card.load_for_page(
            state, majority_active=majority_active,
            current_validated_ledger=_live_ledger,
        )
    except Exception as e:  # noqa: BLE001
        _log_silent_guard("roll_call_card", e)
        roll_call = None
    # ITEM A (Charlie 2026-10-02): the flag-ledger counter must show even when
    # the roll-call card is None (Postgres down / card disabled). Compute it
    # standalone from the live pulse ledger and pass it to the template as its
    # own variable, independent of roll_call. Best-effort: None -> block hides.
    flag_counter = None
    try:
        import roll_call_card as _rcc
        if _live_ledger:
            flag_counter = _rcc.flag_ledger_counter(_live_ledger)
    except Exception:  # noqa: BLE001
        flag_counter = None
    # "Cite this day" (permalinks build 2026-09-26): newest SIGNED date
    # with an amendments_block, its leaf-hash prefix, and whether today's
    # leaf has landed yet. Best-effort — None hides the line.
    cite = _amendments_cite_this_day()
    # PART 3 (2026-10-02): per-amendment activation-timeline context, keyed by
    # hash. Statuses are computed from LIVE data by _activation_timeline_ctx:
    # the majority-reached time + 14-day clock (step 1), the live flag counter
    # (step 2), next_flag_ledger+1/+2 (steps 3/4), and the live enabled set
    # (steps 4-6 done). A restart uses the existing majority_history restart
    # handling (restarted_iso); we do not invent a new rule.
    enabled_hashes_upper = {
        (e.get("hash") or "").upper()
        for e in (state.get("recognized_enabled") or [])
    }
    # Restart anchor per hash from majority_history (Charlie fix 2026-10-04).
    # A hash "restarted" only if it has BOTH an earlier removed epoch AND a
    # current active epoch (removed_iso is None). The restart date is the
    # ACTIVE epoch's majority_close_iso (the ledger CloseTime the 14-day clock
    # now runs from) — NEVER the removed row's own close time. Rules:
    #   - only one epoch (no removed row) -> no restart line (unchanged).
    #   - >=1 removed epoch + an active epoch -> use the ACTIVE epoch's close.
    #   - >=1 removed epoch but NO active epoch (support currently lost) ->
    #     show no restart date (don't point at a stale old epoch).
    # Earlier bug: took the first row carrying removed_iso, i.e. the REMOVED
    # epoch's close (e.g. PermissionDelegationV1_1 Sep 21), contradicting the
    # live Sep 24 majority the countdown/activation correctly run from.
    restart_iso_by_hash = {}
    _active_close_by_hash = {}
    _has_removed_epoch = set()
    for _mh in (majority_history or []):
        _h = (_mh.get("hash") or "").upper()
        if not _h:
            continue
        if _mh.get("removed_iso"):
            _has_removed_epoch.add(_h)
        elif _mh.get("enabled"):
            continue  # 2026-10-07: a completed (enabled) epoch is not a live clock
        elif _h not in _active_close_by_hash:
            # active epoch (removed_iso is None); rows are newest-first, so the
            # first active row is the current one.
            _active_close_by_hash[_h] = _mh.get("majority_close_iso")
    for _h in _has_removed_epoch:
        _active_close = _active_close_by_hash.get(_h)
        if _active_close:  # only mark restarted when a current active epoch exists
            restart_iso_by_hash[_h] = _active_close
    timeline_by_hash = {}
    try:
        for _m in (state.get("majorities") or []):
            _h = (_m.get("hash") or "").upper()
            if not _h:
                continue
            timeline_by_hash[_h] = _activation_timeline_ctx(
                majority_reached_iso=_m.get("majority_reached_iso"),
                activation_eta_iso=_m.get("activation_eta_iso"),
                flag_counter=flag_counter,
                enabled=(_h in enabled_hashes_upper),
                restarted_iso=restart_iso_by_hash.get(_h),
            )
        # The generic all-six-steps-DONE example that used to sit in the
        # "Recently enabled" block was removed 2026-10-09: that section is
        # now a real, dated list of the amendments that actually went live
        # (branch amendments-recently-enabled-2026-10-09), so a specimen
        # timeline belonging to no amendment has nothing to illustrate.
    except Exception:  # noqa: BLE001 — render-killer rule
        timeline_by_hash = {}
    # "Just went LIVE" banner (branch amendments-live-banner-2026-10-09).
    # Motivating incident: PermissionDelegationV1_1 activated 2026-10-08
    # 5:29:50 PM ET and its countdown card VANISHED, because cards are
    # driven by the ledger's Majorities array alone. This box is driven by
    # amendment_majority_history instead, so an activation stays visible
    # (green, with its true enable ledger + tx) for 48h. Best-effort:
    # any failure -> empty list -> the box hides (render-killer rule).
    try:
        import amendments_live_banner
        live_banner = amendments_live_banner.recently_enabled(
            majority_history, state=state)
        live_fingerprint = amendments_live_banner.live_fingerprint(state, live_banner)
        # "Recently enabled" (branch amendments-recently-enabled-2026-10-09):
        # the same LEDGER TRUTH rows over 30 days, minus whatever the 48h
        # banner above is already showing, so one activation is never
        # listed twice on the page.
        recent_enabled = amendments_live_banner.recently_enabled_archive(
            majority_history,
            exclude_hashes=[e.get("hash") for e in live_banner])
    except Exception:  # noqa: BLE001 — render-killer rule
        live_banner, live_fingerprint, recent_enabled = [], "", []
    resp = make_response(render_template(
        "amendments.html",
        state=state,
        majority_history=majority_history,
        page_sourcing=page_sourcing,
        roll_call=roll_call,
        flag_counter=flag_counter,
        timeline_by_hash=timeline_by_hash,
        cite=cite,
        live_banner=live_banner,
        live_fingerprint=live_fingerprint,
        recent_enabled=recent_enabled,
        node_version=node_version,
        cache_ttl_seconds=amendments_state.CACHE_TTL,
    ))
    # Align browser + edge cache with backend TTL: fetch_amendments_state_cached
    # refreshes every AMENDMENTS_CACHE_TTL (default 300s), so re-hitting the
    # origin at 60s just returned the same cached state 5× per real refresh.
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/api/amendments/live.json")
def amendments_live_json():
    """Tiny change-detection payload for the /amendments 30s poll
    (branch amendments-live-banner-2026-10-09).

    Deliberately NOT /amendments.json: that one runs the signer-path
    _assemble_amendments_block (fail-loud on a stale cache) and sits
    behind the agent-tier rate limiter, so browser polling would 429 real
    visitors. This reads the SAME memoized state the page render already
    uses (fetch_amendments_state_cached, 300s TTL), so a poll adds no node
    load, plus the one cheap majority-history read. Edge-cached 30s so
    repeat polls mostly never reach the origin.

    Path is under /api/ to avoid colliding with the /amendments/<date>.json
    permalink converter route.
    """
    try:
        import amendments_live_banner
        state = fetch_amendments_state_cached()
        live = amendments_live_banner.recently_enabled(
            _load_amendment_majority_history(), state=state)
        payload = {
            "ok": True,
            "enabled_count": (state or {}).get("enabled_count"),
            "fingerprint": amendments_live_banner.live_fingerprint(state, live),
        }
    except Exception:  # noqa: BLE001 — a poll must never 500
        payload = {"ok": False, "enabled_count": None, "fingerprint": ""}
    resp = make_response(jsonify(payload))
    resp.headers["Cache-Control"] = "public, max-age=30, s-maxage=30"
    return resp


def _amendments_cite_this_day():
    """Newest signed date carrying an amendments_block, for the "Cite this
    day" line on /amendments. Returns {date, leaf_hash12, today_signed}
    or None (best-effort; a DB hiccup hides the line, never 500s)."""
    try:
        import amendments_permalink as ap
        dates = [d for d in _list_signed_snapshots() if d >= ap.AMENDMENTS_BLOCK_SINCE]
        if not dates:
            return None
        newest = max(dates)
        env = _read_signed_envelope(newest) or {}
        today = datetime.now(timezone.utc).date().isoformat()
        return {
            "date": newest,
            "leaf_hash12": (env.get("leaf_hash") or "")[:12],
            "today_signed": newest == today,
        }
    except Exception:  # noqa: BLE001
        return None


def _amendments_permalink_payload(date_str):
    """Everything /amendments/<date> and its .json twin render. Returns
    (payload, http_status). Caller has validated the date format.

    Signed truth comes from the leaf; majority events + roll-call counts
    are ledger-sourced walkers' rows and are LABELED not-in-the-leaf
    (design open question 1, Charlie 2026-09-26: v1 labeled; schema 6 is
    a separate proposal)."""
    import amendments_permalink as ap
    today = datetime.now(timezone.utc).date()
    signed_dates = _list_signed_snapshots()
    state = ap.classify_date(date_str, signed_dates, today)
    base = {
        "date": date_str,
        "state": state,
        "signing_time_note": ap.SIGNING_TIME_NOTE,
        "first_signed_date": min(signed_dates) if signed_dates else None,
        "newest_signed_date": max(signed_dates) if signed_dates else None,
        "amendments_block_since": ap.AMENDMENTS_BLOCK_SINCE,
        "verify_url": f"{SITE_URL}/snapshots/verify?date={date_str}&metric=amendments_block",
        "json_url": f"{SITE_URL}/amendments/{date_str}.json",
        "leaf_url": f"{SITE_URL}/.well-known/snapshots/{date_str}.json",
        "sourcing": {
            "signed_tallies": "inside the signed leaf (amendments_block metric, schema 5)",
            "majority_events": "ledger-sourced by amendment_majority_walker at flag ledgers; NOT inside this day's signed leaf",
            "roll_call_day_counts": "own-node validations stream recorded by the roll-call recorder; counts only; NOT inside this day's signed leaf",
        },
    }
    if state in ("future", "before_first"):
        return base, 404
    if state == "known_gap":
        base["notice"] = ap.KNOWN_GAP_SENTENCES.get(date_str, ap.KNOWN_GAP_SENTENCE)
        return base, 200
    if state == "missing":
        base["notice"] = ap.MISSING_SENTENCE
        return base, 200
    if state == "not_yet_signed":
        base["notice"] = (
            f"No signed record yet for {date_str} — the leaf for a date is "
            f"{ap.SIGNING_TIME_NOTE}; come back after.")
        return base, 200

    envelope = _read_signed_envelope(date_str) or {}
    verify = _verify_snapshot(date_str, "", "")
    block = ap.amendments_block_from_envelope(envelope)
    names = ap.hash_to_name_map(block)
    # Audit #14 (2026-09-27): the leaf's block only names amendments the
    # signing node knew that day, so newer hashes in the roll-call table
    # rendered as bare hex. Fill names from the majority walker + the live
    # feature list; the leaf itself is untouched.
    try:
        for _mh in (_load_amendment_majority_history() or []):
            _h, _n = (_mh.get("hash") or "").upper(), _mh.get("amendment_name") or _mh.get("name")
            if _h and _n:
                names.setdefault(_h, _n)
        _live = fetch_amendments_state_cached() or {}
        for _a in (_live.get("in_flight") or []) + (_live.get("enabled") or []):
            _h, _n = (_a.get("hash") or "").upper(), _a.get("name")
            if _h and _n:
                names.setdefault(_h, _n)
    except Exception:  # noqa: BLE001 — names are cosmetic; never 500
        pass
    base.update({
        "leaf": {
            "leaf_hash": envelope.get("leaf_hash"),
            "leaf_index": envelope.get("leaf_index"),
            "leaves_total": envelope.get("leaves_total"),
            "chain_root": envelope.get("chain_root"),
            "previous_root": envelope.get("previous_root"),
            "schema_version": envelope.get("schema_version"),
            "signing_domain": envelope.get("signing_domain"),
            "signing_pubkey_fingerprint": envelope.get("signing_pubkey_fingerprint"),
            "signature_ed25519": envelope.get("signature_ed25519"),
            "audit_path": envelope.get("audit_path"),
        },
        "verifier": ap.verdict_from_verify(verify),
        "amendments_block": block,
        "signed_rows": ap.signed_rows(block),
        "block_as_of_iso": (
            datetime.fromtimestamp(block["as_of_unix"], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if block and isinstance(block.get("as_of_unix"), (int, float)) else None),
        "block_sources": {
            "responding_node_source": (block or {}).get("responding_node_source"),
            "unl_source": (block or {}).get("unl_source"),
            "threshold_display": (block or {}).get("threshold_display"),
        },
        "majority_events_utc_day": ap.majority_events_for_day(
            _load_amendment_majority_history(), date_str),
        "roll_call_day_counts": ap.roll_call_day_counts(
            ap.load_roll_call_rounds_for_day(date_str), date_str, names),
    })
    return base, 200


@app.route("/amendments/how-it-works")
def amendments_how_it_works():
    """Plain-language explainer linked from each countdown box on
    /amendments (Charlie 2026-09-27): the 29-of-35 rule, the every-256-
    ledger roll call, the 14-day window, and why Batch reset on Sep 25.
    Static copy (Charlie's words, verbatim) — no DB read, cannot 500 on
    data. Registered before the <date> route; Werkzeug prefers the static
    segment regardless, but keep the order explicit."""
    resp = make_response(render_template("amendments_how_it_works.html"), 200)
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/amendments/<date>")
def amendments_permalink(date):
    """Dated, signed record of the amendment tallies: a press citation of
    "/amendments on <date>" resolves to the day's signed leaf, not the live
    page. Design: docs/AMENDMENTS_PERMALINKS_DESIGN_2026-09-26.md.

    DISPATCH (redesign PR 2, 2026-12-17). This ONE rule serves two surfaces.
    Registering a second `/amendments/<name>` rule would be an ambiguous
    duplicate of the identical pattern `/amendments/<string>` -- Werkzeug
    cannot disambiguate two same-shape rules by intent, so which handler won
    would depend on registration order rather than on the URL.

    A strict YYYY-MM-DD segment therefore keeps the signed-permalink path
    EXACTLY as before, including its cache contract (immutable once signed,
    no-store otherwise) and its `.json` sibling. Anything else falls through
    to the per-amendment page, which 404s an unknown name just as this
    handler already 404'd every non-date segment. No existing URL changes
    meaning.
    """
    if not _safe_date_str(date):
        return _amendment_detail_page(date)
    import amendments_permalink as ap
    payload, status = _amendments_permalink_payload(date)
    if status == 404:
        return render_template("404.html"), 404
    resp = make_response(render_template(
        "amendments_permalink.html", p=payload, et_label=ap.et_label), 200)
    if payload["state"] == "signed":
        # A leaf is never re-signed; the record for a past date is fixed.
        resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400, immutable"
    else:
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/amendments/<date>.json")
@limiter.limit(agent_tier_limit_rate)
def amendments_permalink_json(date):
    """Machine twin of /amendments/<date>: the same numbers, same labels."""
    if not _safe_date_str(date):
        abort(404)
    payload, status = _amendments_permalink_payload(date)
    resp = jsonify(payload)
    resp.status_code = status
    if status == 200 and payload["state"] == "signed":
        resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400, immutable"
    else:
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _xrpl_close_to_iso_or_none(close_time):
    """XRPL epoch seconds -> UTC ISO string, or None. Used to render the
    flag-ledger close time on majority-history rows (Charlie 2026-09-25:
    flag-ledger times only, never poll wall-clock)."""
    if close_time is None:
        return None
    import time as _t
    return _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(int(close_time) + 946684800))


def _amendment_detail_page(name):
    """Per-amendment page at /amendments/<name> (redesign PR 2).

    COUNTS ONLY. Everything rendered here is a tally: our own node's yes count
    out of what it heard, and the Foundation feed's count out of its own
    denominator. Per-validator votes are never surfaced -- the roll-call
    recorder's own standing rule (2026-09-26) -- and no field on this page
    carries validator identity, so the constraint holds by construction
    rather than by filtering.

    Reached only when the path segment is NOT a valid date; see the dispatch
    note in amendments_permalink(). Unknown names render the ordinary 404.
    """
    # Local import: app.py has no module-level `import re` (the other regex
    # user at _parse_toml_fields does the same), so importing here keeps this
    # helper self-contained rather than adding a top-level dependency.
    import re as _re

    # Name must look like an amendment identifier before it touches anything
    # else: this segment is attacker-controlled and shares a route with the
    # well-known dated permalink.
    if not isinstance(name, str) or not _re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{0,63}", name or ""):
        return render_template("404.html"), 404

    state = fetch_amendments_state_cached()
    if not isinstance(state, dict) or not state.get("ok"):
        return render_template("404.html"), 404

    # Find the amendment across every bucket the live state carries, so the
    # page works for in-flight, in-countdown and already-enabled amendments.
    amend = None
    bucket = None
    for key in ("in_flight", "majorities", "recognized_enabled", "superseded"):
        for entry in (state.get(key) or []):
            if (entry.get("name") or "") == name:
                amend, bucket = entry, key
                break
        if amend:
            break
    if not amend:
        return render_template("404.html"), 404

    a_hash = (amend.get("hash") or "").upper()

    # Our own node's tally for THIS amendment, from the same roll-call card the
    # /amendments race reads, so the two surfaces cannot disagree.
    roll_call = None
    rc_row = None
    try:
        import roll_call_card
        # load_for_page(state, ...) -- state is REQUIRED positionally. The
        # countdown-only enrichment args (majority_active,
        # current_validated_ledger) are omitted: this page shows tallies, not
        # a flag-ledger countdown, so their absence costs nothing here.
        roll_call = roll_call_card.load_for_page(state)
        for r in ((roll_call or {}).get("rows") or []):
            if (r.get("hash") or "").upper() == a_hash:
                rc_row = r
                break
    except Exception as e:  # noqa: BLE001 -- render-killer rule
        _log_silent_guard("roll_call_card (amendment detail)", e)
        roll_call, rc_row = None, None

    # Vote-history chart window (redesign PR 3). ?range= is validated against
    # AMENDMENT_CHART_WINDOWS rather than trusted: an unknown or absent value
    # falls back to the default instead of 404ing, because a bad query string
    # on a shared route should degrade to the normal page, not to an error.
    _req_range = (request.args.get("range") or "").strip().lower()
    _windows = dict(AMENDMENT_CHART_WINDOWS)
    chart_range = _req_range if _req_range in _windows else AMENDMENT_CHART_DEFAULT
    chart_series = _amendment_vote_series(a_hash, _windows[chart_range])

    # Majority epochs for this amendment only.
    try:
        history = [h for h in (_load_amendment_majority_history() or [])
                   if (h.get("hash") or "").upper() == a_hash
                   or (h.get("name") or "") == name]
    except Exception as e:  # noqa: BLE001
        _log_silent_guard("majority_history (amendment detail)", e)
        history = []

    resp = make_response(render_template(
        "amendment_detail.html",
        amend=amend,
        bucket=bucket,
        roll_call=roll_call,
        rc_row=rc_row,
        history=history,
        state=state,
        chart_series=chart_series,
        chart_range=chart_range,
        chart_windows=AMENDMENT_CHART_WINDOWS,
        cite=_amendments_cite_this_day(),
    ))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


# Window options for the per-amendment vote chart. Kept as an ordered tuple so
# the template renders the toggles in a fixed order and the route can validate
# an incoming ?range= against exactly this set.
AMENDMENT_CHART_WINDOWS = (("30d", 30), ("90d", 90), ("all", None))
AMENDMENT_CHART_DEFAULT = "90d"


def _amendment_vote_series(amendment_hash, days):
    """Yes-votes-over-time for ONE amendment, bucketed to one point per ET day.

    COUNTS ONLY, structurally. Reads amendment_roll_call_tallies, whose columns
    are (voting_ledger_index, amendment_hash, yes_votes_round,
    yes_votes_carried, passes_rippled) -- no validator identity exists in that
    table at all. amendment_roll_call_votes, the only table carrying master_key
    / signing_key, is never joined here. The 2026-09-26 "counts only on this
    surface" rule therefore holds by construction, not by filtering.

    ONE POINT PER ET DAY, taking that day's LAST round (the daily close) via
    DISTINCT ON. Raw cadence is a round every ~17 minutes: 1,142 rows over 14
    days for fixCleanup3_5_0 and up to 7,082 for amendments tallied since
    2026-09-26, which is far too many SVG path coordinates to render or read.
    Last-of-day rather than max-of-day on purpose: max would overstate support
    on any day the count dipped and recovered, and not overstating a tally is
    this page's whole job.

    `votes_needed` is read per round, so the threshold line TRACKS the bar
    rather than sitting flat -- it moves when attendance moves.

    Returns [] on any error or when Postgres is unavailable (render-killer
    guard: a DB hiccup hides the chart, it never 500s the page).
    """
    try:
        if not db.pg_available():
            return []
        et_day = "(r.observed_iso::timestamptz AT TIME ZONE 'America/New_York')::date"
        sql = f"""
            SELECT DISTINCT ON ({et_day})
                   {et_day} AS et_day,
                   t.yes_votes_carried,
                   r.votes_needed,
                   r.validations_seen
            FROM amendment_roll_call_tallies t
            JOIN amendment_roll_call_rounds r USING (voting_ledger_index)
            WHERE t.amendment_hash = %s
        """
        params = [(amendment_hash or "").upper()]
        if days is not None:
            sql += "  AND r.observed_iso::timestamptz > now() - make_interval(days => %s)\n"
            params.append(int(days))
        # DISTINCT ON needs the day first; the DESC picks that day's last round.
        sql += f"            ORDER BY {et_day}, r.observed_iso::timestamptz DESC"
        out = []
        with db.pg_connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            for et_date, yes, needed, seen in cur.fetchall():
                out.append({
                    "et_day": et_date.isoformat() if et_date else None,
                    "yes": int(yes or 0),
                    "needed": int(needed) if needed is not None else None,
                    "seen": int(seen) if seen is not None else None,
                })
        # DISTINCT ON returns day-ascending already, but be explicit: the chart
        # draws left-to-right in time order and must not depend on that.
        out.sort(key=lambda p: p["et_day"] or "")
        return out
    except Exception as e:  # noqa: BLE001 -- render-killer rule
        _log_silent_guard("amendment_vote_series", e)
        return []


def _amendment_votes_needed(threshold, validations):
    """The ACTIVATION BAR for a majority-history row, or None if underivable.

    Thin wrapper over amendment_threshold.votes_needed so /amendments and the
    dated permalinks share one definition with the signed leaves. Imported
    lazily and guarded because this runs inside the render path for a page
    that must never 500 on a helper import.

    Returning None is a feature: a row whose roll call we cannot identify has
    no validations, and the templates render an em dash rather than the wrong
    bar. That is the whole point of the change -- `unl_threshold + 1` always
    produced a number, and that number was routinely one too high.

    The LINE is re-derived from `validations` rather than taken from the
    stored `threshold`, because that stored value is the defect. Our upstreams
    round the 80 percent line UP where rippled's AmendmentSet::threshold_
    floors it (integer division). Measured over 822 stored tally rows,
    upstream's value is exactly ceil(validations * 0.8):

        validations  35 -> 28   (floor 28 -- agrees)
        validations  34 -> 28   (floor 27 -- one high)
        validations  33 -> 27   (floor 26 -- one high)
        validations  32 -> 26   (floor 25 -- one high)

    It therefore tracks the validator count; it is NOT pinned to a 35-member
    basis, which the 33 -> 27 and 32 -> 26 rows disprove. The error appears on
    every roll call whose 80 percent is not a whole number -- any validator
    count that is not a multiple of 5 -- and `+1` lands one above that again.
    Passing the stored 28 for 34 validations to votes_needed() would return 29
    and reproduce the bug one layer down.

    `threshold` is accepted only so callers can log what was stored.
    """
    try:
        from amendment_threshold import eighty_percent_line, votes_needed
        line = eighty_percent_line(validations)
        if line is None:
            return None
        return votes_needed(line, validations)
    except Exception:  # noqa: BLE001 - render-killer guard
        return None


def _load_amendment_majority_history():
    """Return per-amendment majority epochs (gained/lost/regained) from
    amendment_majority_history, newest-first, grouped by amendment.
    Source: our own node at flag ledgers (amendment_majority_walker).

    Shape (one dict per majority epoch):
      {name, hash, majority_close_iso, activation_eta_iso,
       first_seen_iso, removed_iso (None if still active), active (bool),
       vote_count_at_first, unl_threshold}

    ET-first display is the template's job; we hand it UTC ISO strings and
    let the client/template localize (matches the existing data-*-iso
    pattern used by the countdown timers).

    Best-effort: any error returns [] so /amendments never 500s on a DB
    hiccup (render-killer guard).
    """
    try:
        if not db.pg_available():
            return []
        rows = []
        with db.pg_connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT amendment_name, amendment_hash,
                       majority_close_iso, activation_eta_iso,
                       first_seen_iso, removed_iso,
                       vote_count_at_first, unl_threshold,
                       first_seen_ledger, first_seen_close_time,
                       removed_seen_ledger, removed_close_time,
                       correction_note, majority_close_time,
                       enabled_seen_ledger, enabled_close_time, enabled_iso,
                       enabled_tx_hash, unl_validations
                  FROM amendment_majority_history
                 ORDER BY amendment_name NULLS LAST,
                          majority_close_time DESC
                """
            )
            for r in cur.fetchall():
                rows.append({
                    "name": r[0],
                    "hash": r[1],
                    "majority_close_iso": r[2],
                    "activation_eta_iso": r[3],
                    "first_seen_iso": r[4],
                    "removed_iso": r[5],
                    # 2026-10-07: a window ends one of two ways. removed_* =
                    # support dropped (LOST). enabled_* = the 14 days
                    # completed and the amendment turned ON. "active" means
                    # neither has happened yet.
                    "active": r[5] is None and r[14] is None,
                    "enabled": r[14] is not None,
                    "enabled_seen_ledger": r[14],
                    "enabled_close_iso": _xrpl_close_to_iso_or_none(r[15]),
                    "enabled_iso": r[16],
                    # 2026-10-08: set => enabled_* are the true EnableAmendment
                    # point; NULL => first ledger our walker observed it in.
                    "enabled_tx_hash": r[17] if len(r) > 17 else None,
                    "vote_count_at_first": r[6],
                    # Raw 80% LINE as the tally recorded it. Kept as-is so the
                    # page can still cite what rippled stored.
                    "unl_threshold": r[7],
                    # 2026-12-25: the validations that line was measured
                    # against, and the ACTIVATION BAR derived from the pair.
                    #
                    # The templates used to render `unl_threshold + 1`. Our
                    # upstreams round that line UP where rippled floors it, so
                    # on a 34-validation day it stores 28 where rippled's own
                    # max(1, (validations*80)/100) gives 27 -- and the bar is
                    # 28, not 29. fixCleanup3_5_0 was heard by 34 validators on
                    # 2026-12-17 with 28 yes and PASSED on-ledger at 20:28:50
                    # UTC; threshold+1 would have published it one vote short.
                    #
                    # All three numbers on a majority line come from the single
                    # tally row at that row's OWN majority window (owner ruling
                    # 2026-12-25), so the yes count, the line and the
                    # validations always describe one roll call.
                    #
                    # Derived here, once, server-side, so both renders on this
                    # page and the dated permalink cite the same number. None
                    # when validations is unknown -- the templates then show an
                    # em dash rather than a wrong bar.
                    "unl_validations": r[18] if len(r) > 18 else None,
                    "votes_needed": _amendment_votes_needed(
                        r[7], r[18] if len(r) > 18 else None),
                    # Charlie ruling 2026-09-25: every gained/lost/regained row
                    # shows the FLAG-LEDGER index + its close time, never poll
                    # wall-clock. These are the on-ledger anchors for each
                    # transition (majority_close_iso is the ledger's own
                    # Majority.CloseTime; first_seen/removed are the flag ledgers
                    # where we observed the window begin/end).
                    "first_seen_ledger": r[8],
                    "first_seen_close_iso": _xrpl_close_to_iso_or_none(r[9]),
                    "removed_seen_ledger": r[10],
                    "removed_close_iso": _xrpl_close_to_iso_or_none(r[11]),
                    # 7-day window, site-wide rule (Charlie 2026-12-10).
                    # The DB row is NEVER modified -- the text stays exactly
                    # as written and only the RENDERING expires. These notes
                    # carry no date column, so visible_note_text reads an ISO
                    # date out of the text itself and hides the note when it
                    # cannot establish one. The two 2026-09-25 rows say
                    # "Corrected Sep 25" with no year, so they stop
                    # rendering here while remaining fully intact in Postgres.
                    "correction_note": visible_note_text(r[12]),
                    # Audit #1 (2026-09-27): first_seen_ledger is the flag
                    # ledger where the window began ONLY when it sits within
                    # one flag interval (256 ledgers, ~15-17 min) of the
                    # Majority.CloseTime. Rows the walker first observed
                    # days later (it started 2026-09-20) are labeled as a
                    # walker observation, not a flag ledger.
                    "first_seen_is_flag": (
                        r[9] is not None and r[13] is not None
                        and abs(int(r[9]) - int(r[13])) <= 3600
                    ),
                })
        # Charlie 2026-09-27: attach a one-line description + citable source
        # for any row whose amendment we can only name from an off-ledger
        # source (e.g. fixBatchV1_2, introduced in rippled 3.4.1 and not yet
        # documented). Pulled from amendments_state.KNOWN_UNRECOGNIZED_HASHES
        # so the citation lives in one place. Rows without an entry get no
        # desc (template renders nothing) — we never guess at behaviour.
        try:
            from amendments_state import KNOWN_UNRECOGNIZED_HASHES as _KUH
            for _row in rows:
                _meta = _KUH.get(_row.get("hash") or "")
                if _meta and _meta.get("desc"):
                    _row["desc"] = _meta["desc"]
                    _row["source_label"] = _meta.get("source_label")
                    _row["source_url"] = _meta.get("source_url")
        except Exception:  # noqa: BLE001 — desc is best-effort, never 500s
            pass
        # Charlie 2026-09-27: for a superseded (removed) run, compute the
        # regained timestamp = the SAME amendment's next later run's
        # majority_close_iso. Lets the template say "lost Sep 23, regained
        # Sep 24" for a multi-hour gap (PD) instead of the false "for one
        # roll call", while a same-day re-form (Batch) has no distinct later
        # run within the window and keeps "for one roll call". Rows are
        # newest-first per amendment, so the regained run is the immediately
        # preceding row for that amendment name.
        try:
            by_name = {}
            for _row in rows:
                by_name.setdefault(_row.get("name"), []).append(_row)
            for _name, _group in by_name.items():
                # _group is newest-first; a removed row's regained run is the
                # row just before it (more recent majority_close).
                for _idx in range(len(_group) - 1, -1, -1):
                    _r = _group[_idx]
                    if _r.get("removed_iso") and _idx > 0:
                        _later = _group[_idx - 1]
                        _lc = _later.get("majority_close_iso")
                        # Only treat it as "regained" if the later run began at
                        # or after this run was lost (a genuine re-form), and
                        # the gap is more than one roll call (~a few minutes).
                        if _lc and _r.get("removed_iso") and _lc > _r["removed_iso"]:
                            _r["regained_iso"] = _lc
        except Exception:  # noqa: BLE001 — regained is best-effort, never 500s
            pass
        return rows
    except Exception:  # noqa: BLE001 — never let history reads 500 the page
        return []


def _load_latest_bridge_signers():
    """Shape the latest bridge_signer_history row for the /sidechain
    hero. Computes is_uniform / required_signers (the M-of-N framing)
    when all signer weights are identical — defensive against a future
    weighted rotation where 'X of N' would be misleading."""
    row = db.read_latest_bridge_signers()
    if not row:
        return None
    entries = row.get("signer_entries") or []
    weights = [int(e.get("weight", 0)) for e in entries if e.get("weight")]
    is_uniform = bool(weights) and len(set(weights)) == 1
    uniform_weight = weights[0] if is_uniform else None
    # Ceiling division: M signers each at uniform_weight must SUM >= quorum.
    # Floor division understates by 1 whenever quorum is not a clean multiple
    # of weight (e.g. 1223320 / 65535 = 18.66 → must be 19, not 18).
    required = (
        -(-int(row["quorum"]) // uniform_weight)
        if is_uniform and uniform_weight else None
    )
    return {
        **row,
        "is_uniform": is_uniform,
        "uniform_weight": uniform_weight,
        "required_signers": required,
    }


@app.route("/network")
def network():
    """Live view of the two canonical XRPL UNLs (Ripple + Foundation),
    with validator counts, expiration status, and the pubkey overlap.
    Editorial purpose: the Foundation UNL has been expired since
    2026-01-18 yet XRPL kept producing ledgers — because most operators
    carry both lists and the overlap means the Ripple UNL alone has the
    quorum every node needs. Reads each list's signed manifest directly
    and decodes server-side; cached up to 10 minutes."""
    state = fetch_network_state_cached()
    diffs = {
        "ripple": build_unl_diff_view("ripple"),
        "xrplf": build_unl_diff_view("xrplf"),
    }
    valid_windows = {k for k, _h in TX_MIX_WINDOWS}
    requested_window = request.args.get("mix", TX_MIX_DEFAULT_WINDOW)
    if requested_window not in valid_windows:
        requested_window = TX_MIX_DEFAULT_WINDOW
    tx_mix = fetch_tx_type_mix(requested_window)
    resp = make_response(render_template(
        "network.html",
        state=state,
        diffs=diffs,
        cache_ttl_seconds=network_state.CACHE_TTL,
        tx_mix=tx_mix,
    ))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


def _walker_page_sourcing(walker):
    """Parse the `sourcing=<flag>` token a walker writes into its
    walker_health message (bridge_signer_walker GAP-2, nft_activity GAP-6).
    Absent token (pre-fix row, or walker_health unreadable) → 'sovereign'
    so the banner only ever fires on a positive fallback signal, never on
    missing data."""
    msg = (walker or {}).get("last_run_message") or ""
    for tok in str(msg).split():
        if tok.startswith("sourcing="):
            return tok[len("sourcing="):] or "sovereign"
    return "sovereign"


@app.route("/sidechain")
def sidechain():
    """Live view of the XRPL ↔ XRPL EVM Sidechain bridge multisig.
    Axelar's Amplifier verifier set signs every bridge operation via
    a SignerList on the canonical XRPL bridge account. We snapshot
    that SignerList into bridge_signer_history; this page renders the
    latest row — quorum, signer count, and (for uniform weights) the
    M-of-N framing visitors actually understand.

    Freshness pill tracks walker_health.last_success_at, not the
    table's last write — SignerListSet rotations are rare events and
    written_at would drift to 'months ago' while the dashboard is
    actively working as designed."""
    state = _load_latest_bridge_signers()
    rotations = db.read_bridge_signer_rotations()
    walker = db.read_walker_health("bridge_signer_walker")
    walker_age = walker.get("last_success_age_seconds") if walker else None
    data_age_label = _format_age_seconds(
        int(walker_age) if walker_age is not None else None
    )
    # GAP-2 (2026-09-25): the walker stamps `sourcing=<flag>` into its
    # walker_health message (own node first, public RPC as labeled
    # fallback). This is a DB-cache page, so page_sourcing is the
    # provenance of the LAST refresh, and the banner discloses it when
    # that refresh had to cascade to a public rippled.
    page_sourcing = _walker_page_sourcing(walker)
    # Gateway r-address mirrors bridge_signer_walker.AXELAR_GATEWAY.
    gateway_address = "rfmS3zqrQrka8wVyhXifEeyTwe8AMz2Yhw"
    resp = make_response(render_template(
        "sidechain.html",
        state=state,
        rotations=rotations,
        data_age_label=data_age_label,
        gateway_address=gateway_address,
        page_sourcing=page_sourcing,
    ))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


# ─────────────────────────────────────────────────────────────────────
# /walker_health — localhost-only admin view of every instrumented
# background walker. Reads the walker_health table (populated by each
# walker's try/finally instrumentation) and renders a single sortable
# severity table. Public callers hit 404 by design (see abort in
# handler). Whether to open a redacted public transparency view is
# owed a Charlie ruling — see docs/SOVEREIGNTY_COVENANT_VIOLATIONS_
# 2026-08-30.md §/walker_health.
# ─────────────────────────────────────────────────────────────────────

WALKER_SEVERITY_WARN_MULTIPLE = 2   # >2× cadence since last success → yellow
WALKER_SEVERITY_CRIT_MULTIPLE = 4   # >4× cadence since last success → red


def _walker_severity(row):
    """Map a walker_health row to a (severity, sort_rank) tuple.
    severity ∈ {"red", "yellow", "green", "idle"}. sort_rank is used
    by the page to put broken walkers at the top of the table."""
    cf = row.get("consecutive_failures") or 0
    age = row.get("last_success_age_seconds")
    cadence = row.get("cadence_seconds")
    last_success_at = row.get("last_success_at")

    if last_success_at is None:
        # Row exists but walker has never succeeded yet. Could be brand-new
        # (first run still in progress) or persistently failing. Treat as
        # idle when last_run_completed is also NULL (run truly in flight),
        # otherwise red.
        if row.get("last_run_completed") is None:
            return ("idle", 1)
        return ("red", 3)

    if cf >= 2:
        return ("red", 3)
    if cadence is not None and age is not None and age > WALKER_SEVERITY_CRIT_MULTIPLE * cadence:
        return ("red", 3)
    if cf == 1:
        return ("yellow", 2)
    if cadence is not None and age is not None and age > WALKER_SEVERITY_WARN_MULTIPLE * cadence:
        return ("yellow", 2)
    return ("green", 0)


def _humanize_cadence(seconds):
    """Render an integer second count as a friendly cadence string for
    the /walker_health table. None → 'unknown'."""
    if seconds is None:
        return "unknown"
    if seconds < 60:
        return f"every {seconds}s"
    if seconds < 3600:
        return f"every {seconds // 60} min"
    if seconds < 86400:
        hours = seconds / 3600
        return f"every {int(hours)} hr" if hours == int(hours) else f"every {hours:.1f} hr"
    days = seconds / 86400
    return f"daily" if days == 1 else f"every {int(days)} days"


def _humanize_age(seconds):
    """Render a 'seconds ago' duration in plain English. None → 'never'."""
    if seconds is None:
        return "never"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} hr ago"
    return f"{int(seconds // 86400)} days ago"


@app.route("/walker_health")
def walker_health_page():
    """Localhost-only admin view. 404s for any request not originating
    from 127.0.0.1 / ::1 — which means on Render (behind the proxy) this
    is never reachable from the internet, and on the Mac it's available at
    localhost:PORT/walker_health with no token or env var required.
    Severity (green/yellow/red) is computed per-row from the walker's own
    declared cadence_seconds, not from page-wide hardcoded thresholds."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(404)
    rows = db.read_walker_health_all()
    enriched = []
    for r in rows:
        severity, rank = _walker_severity(r)
        enriched.append({
            **r,
            "severity": severity,
            "_rank": rank,
            "cadence_human": _humanize_cadence(r.get("cadence_seconds")),
            "age_human": _humanize_age(r.get("last_success_age_seconds")),
        })
    enriched.sort(key=lambda x: (-x["_rank"], x["walker_name"]))
    counts = {
        "red": sum(1 for r in enriched if r["severity"] == "red"),
        "yellow": sum(1 for r in enriched if r["severity"] == "yellow"),
        "green": sum(1 for r in enriched if r["severity"] == "green"),
        "idle": sum(1 for r in enriched if r["severity"] == "idle"),
        "total": len(enriched),
    }
    resp = make_response(render_template(
        "walker_health.html",
        rows=enriched,
        counts=counts,
        warn_multiple=WALKER_SEVERITY_WARN_MULTIPLE,
        crit_multiple=WALKER_SEVERITY_CRIT_MULTIPLE,
    ))
    resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60"
    return resp


def _group_credentials_for_display(examples):
    """Collapse identical (issuer, type, URI) attestations to one card so the
    examples list reads as N distinct claims rather than N near-duplicates.
    Order-preserving: first occurrence's position sets the group's slot."""
    groups = []
    index_by_key = {}
    for c in examples or []:
        key = (
            c.get("issuer"),
            c.get("credential_type_hex") or c.get("credential_type_label"),
            c.get("uri_label") or c.get("uri_hex"),
        )
        if key in index_by_key:
            g = groups[index_by_key[key]]
            g["members"].append(c)
            if not c.get("accepted"):
                g["all_accepted"] = False
            if not c.get("self_issued"):
                g["all_self_issued"] = False
        else:
            index_by_key[key] = len(groups)
            groups.append({
                "head": c,
                "members": [c],
                "all_accepted": bool(c.get("accepted")),
                "all_self_issued": bool(c.get("self_issued")),
            })
    return groups


def _decode_credential_type(hex_str):
    """XLS-70 CredentialType is hex-encoded ASCII per the spec. '4B5943' → 'KYC'.
    Falls back to the raw hex when bytes don't decode as printable ASCII."""
    if not hex_str:
        return None
    try:
        decoded = bytes.fromhex(hex_str).decode("ascii")
        if decoded.isprintable():
            return decoded
    except (ValueError, UnicodeDecodeError):
        pass
    return None


def _shape_permissioned_domains_for_display(rows):
    """Shape PermissionedDomain rows for the credentials.html embed.
    Splits each domain's accept-list into self-issued vs external entries so
    the editorial framing can distinguish coalition-trust from self-trust.
    A domain that accepts its own owner as an issuer is structurally different
    from one that only accepts external attestations — surfacing that split
    explicitly is the precision the page is built on."""
    shaped = []
    for r in rows or []:
        owner = r.get("owner_account")
        accept_list = r.get("accepted_credentials") or []
        entries = []
        self_count = 0
        external_count = 0
        types_seen = set()
        for entry in accept_list:
            cred = entry.get("Credential") if isinstance(entry, dict) else None
            if not cred:
                continue
            issuer = cred.get("Issuer")
            ct_hex = cred.get("CredentialType")
            ct_label = _decode_credential_type(ct_hex)
            is_self = (issuer == owner)
            if is_self:
                self_count += 1
            else:
                external_count += 1
            if ct_label:
                types_seen.add(ct_label)
            elif ct_hex:
                types_seen.add(ct_hex)
            entries.append({
                "issuer": issuer,
                "credential_type_hex": ct_hex,
                "credential_type_label": ct_label,
                "is_self_issued": is_self,
            })

        # Editorial shape classification. Explicit precision over "N-issuer
        # consortium" simplification — owner-as-its-own-issuer is structurally
        # distinct from coalition trust.
        if external_count >= 2 and self_count >= 1:
            shape_label = "multi_party_with_self"
        elif external_count >= 2 and self_count == 0:
            shape_label = "pure_consortium"
        elif external_count == 1 and self_count >= 1:
            shape_label = "mixed_single_plus_self"
        elif external_count == 1 and self_count == 0:
            shape_label = "single_external"
        elif external_count == 0 and self_count >= 1:
            shape_label = "self_only"
        else:
            shape_label = "empty"

        # Unix epoch → ISO8601. The walker already converts ripple-epoch
        # close_time → Unix before persistence, so no offset adjustment
        # here. Template's ts-local JS expects ISO.
        ledger_close_time = r.get("ledger_close_time")
        ledger_close_iso = None
        if ledger_close_time is not None:
            try:
                ledger_close_iso = datetime.fromtimestamp(
                    int(ledger_close_time), tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (ValueError, TypeError, OverflowError):
                pass

        shaped.append({
            "domain_id": r.get("domain_id"),
            "owner_account": owner,
            "sequence": r.get("sequence"),
            "cred_count": r.get("cred_count"),
            "previous_txn_id": r.get("previous_txn_id"),
            "ledger_close_time": ledger_close_time,
            "ledger_close_iso": ledger_close_iso,
            "fetched_at_iso": r.get("fetched_at_iso"),
            "snapshot_date": r.get("snapshot_date"),
            "entries": entries,
            "self_count": self_count,
            "external_count": external_count,
            "types_seen": sorted(types_seen),
            "shape_label": shape_label,
        })
    return shaped


@app.route("/credentials")
def credentials():
    """Live view of XRPL Credentials (XLS-70) plus the PermissionedDomains
    (XLS-80) that gate on those credentials. The credentials amendment is
    enabled on mainnet but adoption is sparse, so an in-request `ledger_data`
    walk is infeasible — credentials_walker.py runs every 30 min under launchd
    on Mac and writes a snapshot to Postgres. permissioned_domains_walker.py
    runs daily under launchd against a 14-account institutional seed; both
    paths read from PG so every gunicorn worker (Mac and Render) serves the
    same view. The two amendments describe one institutional surface, so
    they render on one page until adoption justifies a split."""
    state = get_credentials_state()
    examples = (state.get("cumulative") or {}).get("examples") if state else None
    cred_groups = _group_credentials_for_display(examples) if examples else []
    has_collapsed_groups = any(len(g["members"]) > 1 for g in cred_groups)

    perm_domains_raw = db.read_permissioned_domains_latest()
    perm_domains = _shape_permissioned_domains_for_display(perm_domains_raw)
    perm_walker_runs = db.read_permissioned_domain_walker_runs(limit=1)
    perm_walker_last = perm_walker_runs[0] if perm_walker_runs else None
    # Freshness truthfulness: PD walker cadence is 86400s (daily). Anything past
    # 48h without a walker row means the walker is genuinely broken/unloaded and
    # the domain list may have drifted. Surface a plain "stale" label so
    # visitors don't read a 3-week-old snapshot as current.
    perm_walker_age_hours = _iso_to_age_seconds(perm_walker_last.get("fetched_at_iso")) / 3600.0 \
        if perm_walker_last and perm_walker_last.get("fetched_at_iso") \
        and _iso_to_age_seconds(perm_walker_last.get("fetched_at_iso")) is not None else None
    perm_walker_is_stale = perm_walker_age_hours is not None and perm_walker_age_hours >= 48.0
    # GAP-3 (2026-09-25): credentials_walker persists the page-level
    # `sourcing` in the snapshot (own node first, public Clio as labeled
    # fallback). DB-cache page, so this is the LAST refresh's provenance;
    # the banner fires only on a positive fallback signal.
    page_sourcing = (state or {}).get("sourcing") or "sovereign"

    resp = make_response(render_template(
        "credentials.html",
        state=state,
        cred_groups=cred_groups,
        has_collapsed_groups=has_collapsed_groups,
        perm_domains=perm_domains,
        perm_walker_last=perm_walker_last,
        perm_walker_age_hours=perm_walker_age_hours,
        perm_walker_is_stale=perm_walker_is_stale,
        page_sourcing=page_sourcing,
    ))
    # Explicit: 60s browser cache + 60s CF edge cache. Visitors always
    # see fresh-within-a-minute data; without this header, CF returns
    # DYNAMIC but browsers heuristic-cache the response indefinitely.
    resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60"
    return resp


@app.route("/verify")
def verify():
    """Step-by-step guide for an XRPL issuer to publish a two-way TOML
    attestation: set the Domain field on the issuer wallet AND publish an
    xrp-ledger.toml at that domain that claims the wallet back. Public-good
    operator doc — linked from each /rwa pending entry and from outreach DMs."""
    return render_template("verify.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/security")
def security():
    return render_template("security.html")


@app.route("/glossary")
def glossary():
    with open(GLOSSARY_PATH, encoding="utf-8") as f:
        terms = json.load(f)
    terms_sorted = sorted(terms, key=lambda t: t["term"].upper())
    return render_template("glossary.html", terms=terms_sorted)


@app.route("/help/already-sent-money")
def help_already_sent_money():
    """Calm crisis-design page for someone who has already sent XRP or
    a token to a scammer. Linked from every /check result footer. The
    hardest tone in the codebase: plain, non-judgmental, actionable.
    The recovery-scam warning is the emotional centerpiece — never
    remove it and never soften the "we are NOT a recovery service"
    line. See D4 Gate 3 for the design rationale."""
    return render_template("help_already_sent_money.html")


@app.route("/subprocessors")
def subprocessors():
    return render_template("subprocessors.html")


# ---------------------------------------------------------------------------
# Signed integrity snapshots — the truth-first endpoint
#
# Every day at 00:05 UTC, signed_snapshot.py captures a small set of
# canonical numbers (ledger index, pool count + TVL, MPT count, watchlist
# count), hashes them into a Merkle leaf, extends the global chain, and
# signs the result with our Ed25519 key. The resulting JSON file is
# self-attesting: anyone with our public key can verify the value was
# attested at the recorded date and is included in the chain root.
#
# Files live in signed_snapshots/ (committed to repo for transparency).
# Routes below serve them at standard well-known paths so any verifier
# (a journalist, an institutional buyer, a contributor) can fetch them
# programmatically.
# ---------------------------------------------------------------------------


def _list_signed_snapshots():
    """Newest-first list of YYYY-MM-DD dates with a signed snapshot. Prefer
    Postgres (Render has no disk access to the Mac-written files); fall
    back to disk so local dev still works without DATABASE_URL."""
    pg_dates = db.read_signed_snapshot_dates()
    if pg_dates:
        return pg_dates
    try:
        files = sorted(
            (f for f in os.listdir(SIGNED_SNAPSHOTS_DIR)
             if f.endswith(".json") and f != "chain.json"),
            reverse=True,
        )
    except (FileNotFoundError, OSError):
        return []
    return [f.removesuffix(".json") for f in files]


def _read_chain_meta():
    """Live chain head. PG-first (so Render sees the same chain root the
    Mac wrote); disk fallback for local dev. Returns the dict matching
    disk's chain.json shape, or None when no data anywhere."""
    pg_chain = db.read_signed_snapshot_chain()
    if pg_chain:
        return pg_chain
    try:
        with open(os.path.join(SIGNED_SNAPSHOTS_DIR, "chain.json")) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, FileNotFoundError):
        return None


def _read_signed_envelope(date_str):
    """Load one date's envelope: PG-first, disk fallback. Returns dict or
    None. Caller has already validated `date_str` via _safe_date_str."""
    pg_env = db.read_signed_snapshot(date_str)
    if pg_env:
        return pg_env
    path = os.path.join(SIGNED_SNAPSHOTS_DIR, f"{date_str}.json")
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, FileNotFoundError):
        return None


# Every sibling route under /.well-known/snapshots/ that the discovery index
# below must advertise. tests/test_snapshots_discovery_index.py parses THIS
# module's @app.route decorators and asserts the index names each one, so a
# new sibling cannot ship without appearing here.
_SNAPSHOT_INDEX_ROUTES = (
    "/.well-known/snapshots/chain.json",
    "/.well-known/snapshots/pubkey.pem",
    "/.well-known/snapshots/pubkey.json",
    "/.well-known/snapshots/receipt_pubkey.pem",
    "/.well-known/snapshots/receipt_pubkey.json",
)


@app.route("/.well-known/snapshots/")
@limiter.limit(agent_tier_limit_rate)
def well_known_snapshots_index():
    """Discovery index for the signed-snapshot family (2026-12-08).

    Every artifact under this prefix already served 200 -- chain.json, the two
    pubkeys, the two receipt pubkeys, and <date>.json -- but the BARE
    directory had no route, so it 404'd. It took 254 hits in Dec 2-8 (173 of
    them human) at a steady 17-49/day across both of that report's windows:
    not a spike, a permanently broken entry point. Trimming a known
    <date>.json back to the directory is exactly how a verifier explores, and
    it was being answered with a 404.

    Serves what that visitor is actually after: the chain head, where the keys
    live, which dates exist and how to address them, and the verify URL.
    Derived from the live chain so it cannot drift from reality.
    """
    chain = _read_chain_meta()
    if chain is None:
        abort(404)
    leaves = chain.get("leaves") or []
    dates = sorted(l.get("date") for l in leaves if l.get("date"))
    body = {
        "schema": "xrpldashboard/snapshots-index/v1",
        "description": (
            "Daily Ed25519-signed database snapshots, Merkle-chained. "
            "Pin the public key, fetch a date's envelope, recompute its "
            "canonical hash, verify the signature, then confirm the leaf "
            "hash appears in the chain."
        ),
        "chain_head": {
            "current_root": chain.get("current_root"),
            "leaves_total": chain.get("leaves_total"),
            "first_date": chain.get("first_date"),
            "latest_date": dates[-1] if dates else None,
            "schema_version": chain.get("schema_version"),
        },
        "dates": {
            "first": dates[0] if dates else chain.get("first_date"),
            "latest": dates[-1] if dates else None,
            "count": len(dates),
            "url_template": (
                f"{SITE_URL}/.well-known/snapshots/" "{date}.json"
            ),
        },
        "chain_url": f"{SITE_URL}/.well-known/snapshots/chain.json",
        "public_keys": {
            "snapshot_pem": (
                f"{SITE_URL}/.well-known/snapshots/pubkey.pem"
            ),
            "snapshot_json": (
                f"{SITE_URL}/.well-known/snapshots/pubkey.json"
            ),
            "receipt_pem": (
                f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem"
            ),
            "receipt_json": (
                f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.json"
            ),
        },
        "verify_url": f"{SITE_URL}/snapshots/verify",
        "methodology_url": f"{SITE_URL}/methodology",
    }
    resp = jsonify(body)
    # Short cache: the chain extends daily and a verifier should pick up a new
    # leaf promptly. Matches chain.json's own 300s rather than the immutable
    # per-date envelopes.
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/.well-known/snapshots/<date>.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_signed_snapshot(date):
    """Serve a signed snapshot JSON. PG-first so Render serves the same
    bytes the Mac wrote; disk fallback for local dev. Once written, a
    snapshot is mathematically immutable — its hash is anchored into the
    Merkle chain — so the cache header reflects that semantic."""
    if not _safe_date_str(date):
        abort(404)
    envelope = _read_signed_envelope(date)
    if envelope is None:
        abort(404)
    resp = jsonify(envelope)
    resp.headers["Cache-Control"] = (
        "public, max-age=31536000, s-maxage=31536000, immutable"
    )
    return resp


@app.route("/.well-known/snapshots/chain.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_signed_chain():
    """Append-only Merkle chain head. PG-first; disk fallback. Shorter
    cache than per-date snapshots because the chain extends daily and we
    want verifiers to pick up new leaves promptly."""
    chain = _read_chain_meta()
    if chain is None:
        abort(404)
    resp = jsonify(chain)
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


@app.route("/.well-known/snapshots/pubkey.pem")
@limiter.limit(agent_tier_limit_rate)
def well_known_signed_pubkey():
    """Public key, PEM-encoded. Pinned in three independent places:
    here, /about page, and a DNS TXT record. Verifiers triangulate."""
    resp = send_from_directory(
        HERE, "snapshot_pubkey.pem",
        mimetype="application/x-pem-file",
    )
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/.well-known/snapshots/pubkey.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_signed_pubkey_json():
    """Same public key as pubkey.pem, but as JSON with hex + base64
    fields — generic HTTP clients (agent runtimes, LLM tool wrappers)
    frequently choke on application/x-pem-file. This surface returns
    the raw 32-byte Ed25519 public key in machine-friendly encodings
    plus the fingerprint. Added 2026-09-05 per Round-3 audit."""
    try:
        from cryptography.hazmat.primitives import serialization
        with open(SNAPSHOT_PUBKEY_PEM_PATH, "rb") as f:
            pem_bytes = f.read()
        pub = serialization.load_pem_public_key(pem_bytes)
        pub_raw = pub.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        import base64, hashlib
        payload = {
            "curve": "Ed25519",
            "encoding": {
                "hex": pub_raw.hex(),
                "base64": base64.b64encode(pub_raw).decode("ascii"),
                "base64url_unpadded": base64.urlsafe_b64encode(pub_raw).decode("ascii").rstrip("="),
            },
            "fingerprint_sha256_hex": hashlib.sha256(pub_raw).hexdigest(),
            "fingerprint_short": ":".join(
                hashlib.sha256(pub_raw).hexdigest()[i:i+2].upper()
                for i in range(0, 16, 2)
            ),
            "pem_url": f"{SITE_URL}/.well-known/snapshots/pubkey.pem",
            "signing_domain": "xrpldashboard.com/signed_snapshot/v1",
            "spec_url": f"{SITE_URL}/methodology#signed-snapshots-xrpl-anchor",
            "pinned_in": [
                "this endpoint",
                f"{SITE_URL}/.well-known/snapshots/pubkey.pem",
                f"{SITE_URL}/about",
                "DNS TXT record on xrpldashboard.com",
            ],
        }
    except Exception as e:
        abort(500, description=f"pubkey.json build failed: {type(e).__name__}: {e}")
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


RECEIPT_PUBKEY_PEM_PATH = os.path.join(HERE, "receipt_pubkey.pem")
SIGNED_REGISTRY_SNAPSHOTS_DIR = os.path.join(HERE, "signed_registry_snapshots")


@app.route("/.well-known/registry/<date_str>.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_signed_registry(date_str):
    """Serve a daily signed registry snapshot by ISO date. Files are
    written by signed_registry_snapshot.py once per UTC day, signed
    with the receipt/registry key (fingerprint A4:0F:B1:0A:9D:33:64:03,
    domain separator xrpldashboard/registry/v1).

    Verifier flow:
      1. Fetch this file.
      2. Fetch /.well-known/snapshots/receipt_pubkey.pem (or .json).
      3. Recompute canonical_hash over the envelope minus the
         `signature` and `canonical_hash_hex` fields. Compare to
         `canonical_hash_hex`.
      4. Verify Ed25519 signature over
         DOMAIN_SEPARATOR + 0x00 + bytes.fromhex(canonical_hash_hex)
         using the pubkey.
      5. Cross-check: this file's `history_merkle_root_hex` must equal
         the `registry_state.history_merkle_root` value in that date's
         signed_snapshot (/.well-known/snapshots/<date>.json). If they
         diverge, the registry file has been tampered with post-signing.
    """
    import re as _re
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        abort(404)
    # 2026-09-21 Charlie ruling: PG-first. The daily registry envelope
    # is durable in signed_registry_snapshots (Neon backups + PITR);
    # disk stays as the fallback resilience layer. Serve whichever
    # exists — PG wins when both are present (writer stamps PG before
    # touching disk, so a PG hit implies the disk file is at least
    # equally fresh).
    envelope = db.read_signed_registry_snapshot(date_str)
    if envelope is not None:
        import json as _json
        body = _json.dumps(envelope, sort_keys=True, indent=2)
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/json"
        resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400"
        resp.headers["X-Registry-Source"] = "pg"
        return resp
    path = os.path.join(SIGNED_REGISTRY_SNAPSHOTS_DIR, f"{date_str}.json")
    if not os.path.exists(path):
        abort(404, description=f"no signed registry snapshot for {date_str}")
    resp = send_from_directory(
        SIGNED_REGISTRY_SNAPSHOTS_DIR, f"{date_str}.json",
        mimetype="application/json",
    )
    resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400"
    resp.headers["X-Registry-Source"] = "disk"
    return resp


SIGNED_VERIFIED_TOKENS_DISK_PATH = os.path.join(
    HERE, "signed_verified_tokens_latest.json"
)


@app.route("/.well-known/verified-tokens.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_verified_tokens():
    """Serve the most-recent hourly signed verified-tokens manifest.
    PG-first (`signed_verified_tokens` table, populated by
    signed_verified_tokens.py); disk fallback
    (`signed_verified_tokens_latest.json`) when PG has no rows yet.

    Charlie ruling 2026-09-21 (Mon PM, item 4). The manifest is
    gated behind `SIGNED_VERIFIED_TOKENS_ENABLED` at the walker; if
    the walker never wrote, this route 404s and the reader sees no
    data — no half-published manifest.

    Verifier flow:
      1. Fetch this file.
      2. Fetch /.well-known/snapshots/receipt_pubkey.pem.
      3. Recompute canonical_hash over the envelope minus the
         `signature` and `canonical_hash_hex` fields. Compare to
         `canonical_hash_hex`.
      4. Verify Ed25519 signature over
         b"xrpldashboard/receipt/v1" + 0x00
         + bytes.fromhex(canonical_hash_hex)
         using the pubkey.
      5. Cross-check the pubkey fingerprint against the DNS TXT
         record and the /.well-known/snapshots/receipt_pubkey.json
         endpoint (three-way pin).
    """
    envelope = db.read_signed_verified_tokens_latest()
    if envelope is not None:
        import json as _json
        body = _json.dumps(envelope, sort_keys=True, indent=2)
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/json"
        # 30-min max-age matches the hourly cadence with slack for
        # readers to catch the next update without a full miss.
        resp.headers["Cache-Control"] = "public, max-age=1800, s-maxage=1800"
        resp.headers["X-Verified-Tokens-Source"] = "pg"
        return resp
    if not os.path.exists(SIGNED_VERIFIED_TOKENS_DISK_PATH):
        abort(404, description="no signed verified-tokens manifest yet")
    resp = send_from_directory(
        HERE, "signed_verified_tokens_latest.json",
        mimetype="application/json",
    )
    resp.headers["Cache-Control"] = "public, max-age=1800, s-maxage=1800"
    resp.headers["X-Verified-Tokens-Source"] = "disk"
    return resp


@app.route("/.well-known/snapshots/receipt_pubkey.pem")
@limiter.limit(agent_tier_limit_rate)
def well_known_receipt_pubkey():
    """Receipt/registry signing public key, PEM-encoded. Distinct key
    from the snapshot/anchor key at /.well-known/snapshots/pubkey.pem:
    the receipt key signs /check.json response envelopes and the daily
    registry snapshot, with domain separator 'xrpldashboard/receipt/v1'
    applied before Ed25519 verify so a signature intended for one
    surface cannot be replayed on the other. Generated 2026-09-07."""
    resp = send_from_directory(
        HERE, "receipt_pubkey.pem",
        mimetype="application/x-pem-file",
    )
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/.well-known/snapshots/receipt_pubkey.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_receipt_pubkey_json():
    """Machine-friendly JSON view of the receipt/registry signing public
    key: hex + base64 + base64url_unpadded, plus fingerprint (SHA-256
    first 8 bytes, XX:XX:XX:XX:XX:XX:XX:XX). Same triangulation shape
    as the snapshot pubkey.json — verifiers cross-check this endpoint
    against the DNS TXT record and the PEM URL."""
    try:
        from cryptography.hazmat.primitives import serialization
        with open(RECEIPT_PUBKEY_PEM_PATH, "rb") as f:
            pem_bytes = f.read()
        pub = serialization.load_pem_public_key(pem_bytes)
        pub_raw = pub.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        import base64, hashlib
        digest_hex = hashlib.sha256(pub_raw).hexdigest()
        fp = ":".join(digest_hex[i:i+2].upper() for i in range(0, 16, 2))
        payload = {
            "curve": "Ed25519",
            "purpose": "receipt-signing + registry-snapshot-signing",
            "domain_separator": "xrpldashboard/receipt/v1",
            "encoding": {
                "hex": pub_raw.hex(),
                "base64": base64.b64encode(pub_raw).decode("ascii"),
                "base64url_unpadded": base64.urlsafe_b64encode(pub_raw).decode("ascii").rstrip("="),
            },
            "fingerprint_sha256_hex": digest_hex,
            "fingerprint_short": fp,
            "pem_url": f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem",
            "distinct_from_snapshot_key": (
                "This key is separate from the historical-snapshot signing "
                "key at /.well-known/snapshots/pubkey.pem. Signatures made "
                "with this key are prefixed with the domain separator "
                "'xrpldashboard/receipt/v1' before Ed25519 verify to prevent "
                "cross-domain replay against the snapshot surface."
            ),
            "pinned_in": [
                "this endpoint",
                f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem",
                "DNS TXT record _xrpld-receipt-key.xrpldashboard.com",
            ],
        }
    except Exception as e:
        abort(500, description=f"receipt_pubkey.json build failed: {type(e).__name__}: {e}")
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


@app.route("/.well-known/anchors.json")
@limiter.limit(agent_tier_limit_rate)
def well_known_anchors_json():
    """Machine-readable index of on-ledger anchors.

    For each anchor: number, date, tx hash, ledger index, close time,
    chain_root, memo (decoded), explorer URLs, verification status.
    Added 2026-09-05 per Round-3 audit (F: 'proof-page in machine form
    is the next round to ask for it — build the JSON now; the human
    page follows'). Data source: docs/anchor_history.md parsed at
    request time, augmented with the current chain.json state so the
    latest anchor's root is always cross-verifiable against the chain."""
    import re
    payload_anchors = []
    try:
        history_path = os.path.join(HERE, "docs", "anchor_history.md")
        with open(history_path, "r", encoding="utf-8") as f:
            history_md = f.read()
        # Parse by the anchor HEADERS themselves, not by the `---` dividers
        # (Charlie fix 2026-10-04). Previously the file was split on
        # `\n---\n` and each chunk yielded at most one anchor via the first
        # `## Anchor #N` match — so a MISSING divider between two anchors
        # merged them into one chunk and silently DROPPED the second (this is
        # exactly how #9 vanished from the surface when its section landed
        # without a leading `---`). Splitting on the headers instead means one
        # section per header regardless of dividers: an anchor can never be
        # hidden by a formatting slip. The per-section field extraction below
        # is unchanged, so existing anchors' JSON entries stay byte-identical.
        header_re = re.compile(r"^## Anchor #(\d+) — (\d{4}-\d{2}-\d{2})",
                               re.MULTILINE)
        headers = list(header_re.finditer(history_md))
        sections = []
        for idx, hm in enumerate(headers):
            start = hm.start()
            end = headers[idx + 1].start() if idx + 1 < len(headers) else len(history_md)
            sections.append((hm, history_md[start:end]))
        for m, section in sections:
            entry = {"number": int(m.group(1)), "date": m.group(2)}
            def _grab(field_re):
                mm = re.search(field_re, section)
                return mm.group(1).strip() if mm else None
            entry["tx_hash"] = _grab(r"\|\s*Tx hash\s*\|\s*`([A-F0-9]+)`")
            led = _grab(r"\|\s*Ledger\s*\|\s*(\d+)")
            entry["ledger_index"] = int(led) if led else None
            entry["close_time_utc"] = _grab(r"\|\s*Close time\s*\|\s*([^\|]+)")
            entry["from"] = _grab(r"\|\s*From\s*\|\s*`([^`]+)`")
            entry["to"] = _grab(r"\|\s*To\s*\|\s*`([^`]+)`")
            fee = _grab(r"\|\s*Fee\s*\|\s*(\d+)")
            entry["fee_drops"] = int(fee) if fee else None
            seq = _grab(r"\|\s*Sequence\s*\|\s*(\d+)")
            entry["sequence"] = int(seq) if seq else None
            memo_raw = _grab(r"\|\s*MemoData \(decoded\)\s*\|\s*`([^`]+)`")
            entry["memo_data_decoded"] = memo_raw.replace(r"\|", "|") if memo_raw else None
            if entry["memo_data_decoded"]:
                # Strip EACH field, not just the whole string. _grab()
                # already .strip()s the captured row, which removes the
                # variable trailing padding a signing client appends to
                # MemoData (anchor #15 carried one line feed, #16 three),
                # but interior spacing around a pipe survives that and
                # would be published inside chain_root -- a 65-character
                # root that silently fails every comparison a consumer
                # makes. memo_data_decoded itself is left exactly as
                # recorded, since it documents the row; chain_root is a
                # compared value and must be clean.
                parts = [p.strip()
                         for p in entry["memo_data_decoded"].split("|")]
                if len(parts) == 3 and parts[0] == "xrpldashboard/anchor/v1":
                    entry["chain_root"] = parts[2]
            entry["result"] = "tesSUCCESS" if "tesSUCCESS" in section else None
            entry["type"] = "A"  # all published anchors so far are type-A (standard)
            if entry["tx_hash"]:
                entry["explorer_urls"] = {
                    "xrpscan": f"https://xrpscan.com/tx/{entry['tx_hash']}",
                    "bithomp": f"https://bithomp.com/explorer/{entry['tx_hash']}",
                    "xrpl_org": f"https://livenet.xrpl.org/transactions/{entry['tx_hash']}",
                }
            payload_anchors.append(entry)
        # Belt-and-suspenders (Charlie fix 2026-10-04): every `## Anchor #N`
        # header in the file must have produced exactly one parsed entry. If
        # the counts ever diverge (a header the loop somehow skipped), fail
        # LOUDLY rather than serve a surface that silently omits an anchor —
        # the daily public-route canary GETs this route and will flag the 500.
        header_count = len(headers)
        if len(payload_anchors) != header_count:
            parsed_nums = sorted(a["number"] for a in payload_anchors)
            raise ValueError(
                f"anchor parse mismatch: {header_count} '## Anchor #N' headers "
                f"in anchor_history.md but {len(payload_anchors)} parsed "
                f"(parsed numbers: {parsed_nums}). Refusing to serve a surface "
                f"that would hide an anchor.")
    except Exception as e:
        abort(500, description=f"anchors.json build failed: {type(e).__name__}: {e}")

    # Cross-verify: chain.json's current_root should equal the latest
    # anchor's chain_root (per the covenant). Include the observation
    # so consumers can spot drift the moment it happens.
    verification = None
    try:
        chain = _read_chain_meta()
        if chain and payload_anchors:
            # anchor_history.md is roughly oldest-first, but ordering
            # is not enforced — pick by max anchor number instead of
            # relying on document order.
            latest = max(payload_anchors, key=lambda x: x.get("number") or 0)
            chain_root_now = chain.get("current_root")
            verification = {
                "chain_json_current_root": chain_root_now,
                "latest_anchor_chain_root": latest.get("chain_root"),
                "roots_match": (chain_root_now == latest.get("chain_root")) if latest.get("chain_root") else None,
                "chain_leaves_total": len(chain.get("leaves") or []),
                "note": "roots_match=true means chain.json head equals the latest anchor tx's committed chain_root. false or null is a drift signal.",
            }
    except Exception:
        pass

    resp = jsonify({
        "spec_url": f"{SITE_URL}/methodology#signed-snapshots-xrpl-anchor",
        "anchor_account": "rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ",
        "ops_account": "rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd",
        "memo_format": "xrpldashboard/anchor/v1|<snapshot_date>|<chain_root_hex>",
        "cadence": "weekly, manual (2026-08 through automation cutover)",
        "verifier_requirements": "Strip trailing whitespace on decoded MemoData before splitting on '|'. See methodology page for v1 verifier rules.",
        "anchors": sorted(payload_anchors, key=lambda x: x.get("number") or 0, reverse=True),
        "chain_cross_check": verification,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


def _safe_date_str(s):
    """Strict YYYY-MM-DD validation. Defends the well-known route from
    directory-traversal attempts via crafted date param."""
    if not isinstance(s, str) or len(s) != 10:
        return False
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


@app.route("/snapshots/")
def signed_snapshots_index():
    """Human-readable index of all signed snapshots + verification doc."""
    dates = _list_signed_snapshots()
    fingerprint = None
    try:
        with open(SNAPSHOT_PUBKEY_FP_PATH) as f:
            fingerprint = f.read().strip()
    except (OSError, FileNotFoundError):
        pass

    chain = _read_chain_meta()
    chain_meta = None
    if chain:
        leaves = chain.get("leaves") or []
        chain_meta = {
            "current_root": chain.get("current_root"),
            "leaves_total": chain.get("leaves_total") or len(leaves),
            "first_date": chain.get("first_date")
                or (leaves[0].get("date") if leaves else None),
        }

    return render_template(
        "signed_snapshots_index.html",
        dates=dates,  # already newest-first
        fingerprint=fingerprint,
        chain_meta=chain_meta,
    )


@app.route("/snapshots/verify")
def signed_snapshots_verify():
    """Interactive verification UI. Visitor enters (date, metric, expected
    value); we fetch the corresponding signed file from disk, re-derive
    the leaf hash, verify the Ed25519 signature, verify the audit path
    against the chain root, and report each check independently."""
    date_str = (request.args.get("date") or "").strip()
    metric = (request.args.get("metric") or "").strip()
    expected = (request.args.get("value") or "").strip()

    result = None
    if date_str:
        if not _safe_date_str(date_str):
            result = {"ok": False, "issues": [f"invalid date format (need YYYY-MM-DD): {date_str}"]}
        else:
            result = _verify_snapshot(date_str, metric, expected)

    fingerprint = None
    try:
        with open(SNAPSHOT_PUBKEY_FP_PATH) as f:
            fingerprint = f.read().strip()
    except (OSError, FileNotFoundError):
        pass

    return render_template(
        "signed_snapshots_verify.html",
        date_str=date_str,
        metric=metric,
        expected=expected,
        result=result,
        fingerprint=fingerprint,
    )


def _verify_snapshot(date_str, metric, expected):
    """Run the same checks signed_snapshot.py --verify does, plus an
    optional metric-value lookup. PG-first; disk fallback. Pulls the
    envelope from whichever source has it and runs verify_envelope on
    the dict directly so a single code path covers both storage sources."""
    try:
        import signed_snapshot as ss
    except Exception as e:
        return {"ok": False, "issues": [f"verifier module unavailable: {type(e).__name__}"]}

    envelope = _read_signed_envelope(date_str)
    if envelope is None:
        return {"ok": False, "issues": [f"snapshot for {date_str}: not found"]}

    ok, issues = ss.verify_envelope(envelope)
    # Chain-link completion from Postgres (found 2026-09-26 while building
    # /amendments/<date>): verify_envelope's chain-link step only knows
    # disk (chain.json / prior-day file). Render has neither, so every
    # prod verification carried the soft note and rendered as FAILED even
    # though signature, leaf hash, audit path and fingerprint all passed.
    # PG holds the same chain (signed_snapshots + chain head), so finish
    # the check here: (a) recompute the merkle root over leaves[:leaf_index]
    # from the PG chain, else (b) compare against the prior LEAF's
    # chain_root (prior leaf by index, so the 09-16..18 gap bridges).
    # Shared with the MCP tool verify_snapshot_signature (chain_link_pg.py).
    from chain_link_pg import complete_chain_link
    ok, issues, _via = complete_chain_link(envelope, ok, issues)
    matched_metric = None
    if ok and metric:
        for m in envelope.get("metrics", []):
            if m.get("name") == metric:
                matched_metric = m
                break
        if matched_metric is None:
            issues.append(f"metric '{metric}' not present in snapshot")
            ok = False
        elif expected:
            # Best-effort string compare — handles ints and floats by
            # round-trip through str() of the file value.
            if str(matched_metric.get("value")) != expected:
                issues.append(
                    f"value mismatch (snapshot has {matched_metric.get('value')!r}, "
                    f"you provided expected value {expected!r})"
                )
                ok = False

    return {"ok": ok, "issues": issues, "matched_metric": matched_metric}


def _historical_snapshot_meta_from_disk():
    """Scan historical_snapshots/ for first-snapshot date, day count, and
    coverage from the latest snapshot. Returns None if nothing on disk yet —
    template hides the section in that case rather than rendering "0 days".
    Cheap enough to call per request (a directory listing + one file open)."""
    try:
        files = sorted(f for f in os.listdir(SNAPSHOT_DIR) if f.endswith(".json"))
    except (FileNotFoundError, OSError):
        return None
    if not files:
        return None
    first_date = files[0].replace(".json", "")
    latest_path = os.path.join(SNAPSHOT_DIR, files[-1])
    try:
        with open(latest_path) as f:
            latest = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return {
        "first_date": first_date,
        "days_collected": len(files),
        "accounts_tracked": len(latest.get("accounts") or []),
        "pools_tracked": len(latest.get("amm_pools") or []),
        "mpts_tracked": len(latest.get("mpts") or []),
    }


def _historical_snapshot_meta():
    """Prefer the Postgres-mirrored rollup so Render renders the strip even
    without local snapshot files. Fall back to the local directory when PG
    is unavailable or empty — keeps Mac-side dev paths working unchanged."""
    pg_meta = db.read_snapshot_meta()
    if pg_meta:
        return pg_meta
    return _historical_snapshot_meta_from_disk()


_COLLECTING_SINCE = date(2026, 5, 7)


@app.route("/institutional")
def institutional():
    """Pre-launch institutional positioning page. Contact-only (no published
    prices) until launch-partner conversations produce real pricing data.
    Linked from the top nav so the CTA has traffic to measure; server-side
    click logger at /click/institutional-contact writes one row per click."""
    days_collecting = max(1, (date.today() - _COLLECTING_SINCE).days + 1)
    return render_template(
        "institutional.html",
        snapshot_meta=_historical_snapshot_meta(),
        days_collecting=days_collecting,
        evernorth=_evernorth_card(),
    )


def _evernorth_card():
    """Context for the "Public companies holding XRP" card.

    Postgres only — no node call sits on this request. The nightly
    evernorth_daily_snapshot job owns the node read; 13 account_info calls
    on a page render is the cold path that made /tokens time out on Render
    (PR #28) while rendering perfectly locally.

    Best-effort by design: ANY failure here degrades to the filing facts
    alone rather than 500ing /institutional, because the filing half of
    this card does not depend on our own pipeline being up.
    """
    snapshot, moves, history = None, [], []
    try:
        snapshot = db.read_evernorth_latest_snapshot()
        moves = db.read_evernorth_moves(
            [a for a, _ in institutional_treasuries.WALLETS],
            limit=institutional_treasuries.MOVES_LIMIT,
        )
        history = db.read_evernorth_daily_totals(limit=30)
    except Exception:  # noqa: BLE001 — render-killer rule
        pass
    # Counterparties are named ONLY from our own curated labels. An
    # unlabelled address stays bare: a label that reads like a fact is
    # worse than no label.
    try:
        named = _load_named_accounts_dict() or {}
        labels = {a: (v or {}).get("name") for a, v in named.items()
                  if isinstance(v, dict) and (v or {}).get("name")}
    except Exception:  # noqa: BLE001
        labels = {}
    return institutional_treasuries.build_card(
        snapshot=snapshot, raw_moves=moves, history=history, labels=labels,
    )


# Pre-encoded mailto target for the /institutional launch-partner CTA.
# Held server-side so the click endpoint can't be coerced into redirecting
# to an arbitrary URL — the destination is fixed regardless of input.
_INSTITUTIONAL_MAILTO = (
    "mailto:contact@xrpldashboard.com"
    "?subject=Launch%20partner%20interest"
    "&body=Hi%20Charlie%2C%0A%0A"
    "Company%3A%0A"
    "Use%20case%3A%0A"
    "Current%20XRPL%20data%20tooling%3A%0A"
    "Approximate%20budget%20range%3A%0A%0A"
)


@app.route("/click/institutional-contact")
def click_institutional_contact():
    """Server-side click logger for the /institutional launch-partner CTA.
    Logs the click, then 302-redirects to the on-site contact form. The
    previous target was a pre-filled mailto: URL, which silently failed on
    mobile devices without a configured mail app, corporate lockdowns, and
    webmail-only users (21 unique clicks, 0 emails received May–Jun 2026).
    The form path works on every device without requiring a mail client;
    the mailto: fallback stays visible inside the form for founders who
    prefer direct email."""
    try:
        ip = _client_ip()
        ua = (request.user_agent.string or "")[:300] or None
        ref_param = (request.args.get("ref") or "").strip()[:64] or None
        referrer = (request.referrer or "")[:300] or None
        country = request.headers.get("CF-IPCountry") \
            or request.headers.get("X-Vercel-IP-Country") \
            or request.headers.get("X-Country-Code")
        db.log_cta_click(
            cta_id="institutional-contact",
            ref_param=ref_param,
            referrer=referrer,
            visitor_hash=_visitor_hash(ip, ua),
            user_agent=ua,
            country=country,
        )
    except Exception:
        pass
    ref = (request.args.get("ref") or "").strip()[:64]
    dest = url_for("institutional_contact_form")
    if ref:
        dest = f"{dest}?ref={ref}"
    return redirect(dest, code=302)


def _send_institutional_alert(inquiry):
    """Best-effort Brevo SMTP alert to Charlie when a new inquiry lands.
    No-op if SMTP env vars aren't set — the DB row is authoritative, the
    alert is a convenience.

    Env vars (all required to enable): SMTP_HOST, SMTP_PORT, SMTP_USER,
    SMTP_PASS, SMTP_FROM, SMTP_TO. Squarespace-preset DMARC (p=reject) on
    xrpldashboard.com means SMTP_FROM must be a Brevo-verified sender."""
    host = os.environ.get("SMTP_HOST", "").strip()
    port = os.environ.get("SMTP_PORT", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    pw = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip()
    to = os.environ.get("SMTP_TO", "").strip()
    if not (host and port and user and pw and sender and to):
        return False
    try:
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = (
            f"[xrpldashboard] Institutional inquiry: "
            f"{inquiry.get('org') or inquiry.get('name') or inquiry['email']}"
        )
        msg["From"] = sender
        msg["To"] = to
        msg["Reply-To"] = inquiry["email"]
        lines = [
            f"Name:      {inquiry.get('name') or '—'}",
            f"Email:     {inquiry['email']}",
            f"Org:       {inquiry.get('org') or '—'}",
            f"Best time: {inquiry.get('best_time') or '—'}",
            f"Country:   {inquiry.get('country') or '?'}",
            f"Ref:       {inquiry.get('ref_param') or '—'}",
            f"Referrer:  {inquiry.get('referrer') or '—'}",
            "",
            "Message:",
            inquiry["message"],
            "",
            f"— row id {inquiry.get('id')}",
        ]
        msg.set_content("\n".join(lines))
        with smtplib.SMTP(host, int(port), timeout=10) as s:
            s.starttls()
            s.login(user, pw)
            s.send_message(msg)
        return True
    except Exception:
        return False


def _looks_like_email(s):
    """Cheap syntactic check — no MX lookup, no RFC parse. Rejects the
    obviously-broken inputs without over-blocking valid oddities. The DB
    is authoritative; false-positives waste at most one DB row."""
    if not s or "@" not in s or " " in s:
        return False
    local, _, domain = s.rpartition("@")
    return bool(local) and "." in domain and len(s) <= 254


@app.route("/institutional/contact", methods=["GET"])
@limiter.limit("60 per minute")
def institutional_contact_form():
    """On-site contact form for launch-partner inquiries. Replaces the
    prior mailto:-only path, which lost visitors on mobile / corporate /
    webmail (see /click/institutional-contact for context)."""
    ref = (request.args.get("ref") or "").strip()[:64] or None
    return render_template(
        "institutional_contact.html",
        ref_param=ref,
        submitted=False,
    )


@app.route("/institutional/contact", methods=["POST"])
@limiter.limit("6 per hour")
def institutional_contact_submit():
    """Validate and persist one inquiry, fire the optional Brevo alert,
    then render the same template in a 'submitted' state.

    Rate limit is aggressive (6/hour/IP) because this endpoint writes to
    a table Charlie reads by hand — a spam flood would drown legitimate
    inquiries. Honeypot field 'website' (invisible in the UI) catches the
    naive bot floor; the limiter catches the rest.

    Turnstile (2026-09-23) is layer 1 — verified server-side. Fail-closed
    when env is missing."""
    if not turnstile_verify.TURNSTILE_ENABLED:
        return render_template(
            "institutional_contact.html",
            submitted=False,
            ref_param=None,
            errors=["The form is temporarily unavailable. "
                    "Please email contact@xrpldashboard.com directly."],
        ), 503

    ts_token = (request.form.get("cf-turnstile-response") or "").strip()
    ts_ok, ts_reason = turnstile_verify.verify_turnstile(
        ts_token, remote_ip=_client_ip(),
    )
    if not ts_ok:
        db.log_contact_bot_drop(
            (request.user_agent.string or "")[:300] or None,
            "turnstile_fail:" + ts_reason,
        )
        return render_template(
            "institutional_contact.html",
            submitted=True,  # soft-drop
            ref_param=None,
        )

    if (request.form.get("website") or "").strip():
        return render_template(
            "institutional_contact.html",
            submitted=True,
            ref_param=None,
        )

    name = (request.form.get("name") or "").strip()[:200] or None
    email = (request.form.get("email") or "").strip()[:254]
    org = (request.form.get("org") or "").strip()[:200] or None
    best_time = (request.form.get("best_time") or "").strip()[:120] or None
    message = (request.form.get("message") or "").strip()[:5000]
    ref_param = (request.form.get("ref") or "").strip()[:64] or None

    errors = []
    if not _looks_like_email(email):
        errors.append("Please enter a valid email address.")
    if len(message) < 10:
        errors.append("Please include a short message (10+ characters).")

    if errors:
        return render_template(
            "institutional_contact.html",
            submitted=False,
            ref_param=ref_param,
            errors=errors,
            form={"name": name, "email": email, "org": org,
                  "best_time": best_time, "message": message},
        ), 400

    ip = _client_ip()
    ua = (request.user_agent.string or "")[:300] or None
    referrer = (request.referrer or "")[:300] or None
    country = request.headers.get("CF-IPCountry") \
        or request.headers.get("X-Vercel-IP-Country") \
        or request.headers.get("X-Country-Code")

    try:
        row_id = db.insert_institutional_inquiry(
            name=name, email=email, org=org,
            best_time=best_time, message=message,
            ref_param=ref_param, referrer=referrer,
            visitor_hash=_visitor_hash(ip, ua),
            user_agent=ua, country=country,
            turnstile_verified=True,  # only reachable path
        )
    except Exception:
        return render_template(
            "institutional_contact.html",
            submitted=False,
            ref_param=ref_param,
            errors=["Something went wrong saving your message. "
                    "Please email contact@xrpldashboard.com directly."],
            form={"name": name, "email": email, "org": org,
                  "best_time": best_time, "message": message},
        ), 500

    if row_id is not None:
        sent = _send_institutional_alert({
            "id": row_id, "name": name, "email": email, "org": org,
            "best_time": best_time, "message": message,
            "ref_param": ref_param, "referrer": referrer, "country": country,
        })
        if sent:
            db.mark_institutional_inquiry_alerted(row_id)

    return render_template(
        "institutional_contact.html",
        submitted=True,
        ref_param=ref_param,
    )


# ─────────────────────────────────────────────────────────────────────
# B1 — /click/contact + /contact form. Extends the institutional-contact
# pattern to every other on-site mailto: link (bug reports, feedback,
# corrections, RWA attestations, etc.). Same rationale: mailto: silently
# fails on mobile without a mail app, corporate-lockdown browsers, and
# webmail-only users; the form lands submissions server-side regardless.
# security / legal / privacy addresses stay plain-text — legal precedent
# for coordinated disclosure + GDPR/CCPA rights requests treats the
# posted address as the primary channel, not a redirect.
# ─────────────────────────────────────────────────────────────────────

CONTACT_PURPOSES = {
    "bug-report":              "Bug report or data issue",
    "donation":                "Donation inquiry",
    "general":                 "General contact",
    "learn-feedback":          "Feedback on the /learn page",
    "verify-attestation":      "Verified-issuer attestation submission",
    "rwa-attestation":         "RWA issuer TOML attestation submission",
    "subprocessor-404":        "Broken subprocessor link",
    "methodology-discrepancy": "Methodology discrepancy",
    "data-correction":         "Data or number correction",
    "attestation-dispute":     "Attestation or label dispute",
    "institutional-general":   "Institutional inquiry (form fallback)",
    "weekly-post-correction":  "Correction to a /thisweek edition",
}


def _is_bot_contact_submission(ua: str, message: str,
                               email: str = "", name: str = "",
                               turnstile_verified: bool = False) -> tuple[bool, str]:
    """Return (is_bot, signature) for a /contact form submission.

    Three signatures cover the two campaigns observed in contact_inquiries
    (2026-07-03 through 2026-08-10) plus the original backlog pattern:

      unclosed_paren_ua  — `(KHTML, like Gecko;` in the UA string (no closing
                           paren before the semicolon). Identified in /contact
                           page-view traffic 2026-08-10; hasn't appeared in
                           submissions yet but included as a future-proof guard.

      seo_spam_owner     — message body contains "hello xrpldashboard" (case-
                           insensitive). The exact template: "Hello Xrpldashboard
                           Com Owner, My name is X and I'm betting you'd like
                           your website..." — seen in 5 of the 19 submission rows.

      av_bundle_ua       — UA contains "ccleaner/" or "avast/" after the Chrome
                           version. CCleaner and Avast bundle a Chrome-based
                           browser that sends these suffixes; they appear in the
                           multilingual price-inquiry campaign (LT/RO/LV, rotating
                           Gmail, "Hi I wanted to know your price" in 12 languages).

    Soft-drop design: return value drives a fake-200 — the bot gets told
    "message received" while the payload goes nowhere. Never teach the bot
    which signal it tripped.

    Returns (False, "") for clean submissions so callers can short-circuit
    without checking the reason string."""
    ua_lower = (ua or "").lower()
    msg_lower = (message or "").lower()

    if "(khtml, like gecko;" in ua_lower:
        return True, "unclosed_paren_ua"
    if "hello xrpldashboard" in msg_lower:
        return True, "seo_spam_owner"
    if "ccleaner/" in ua_lower or "avast/" in ua_lower:
        return True, "av_bundle_ua"

    # Turnstile gate (Charlie ruling 2026-09-23 15:00 ET after real
    # phone submission "Turnstile test 4" was false-dropped by the
    # keyword filter below). When Turnstile has verified server-side,
    # the 3 targeted signatures above still fire (they're campaign-
    # specific and high-precision) but the blunt XRPL-keyword filter
    # is skipped — Turnstile is a much stronger bot signal than
    # keyword matching, and the keyword rule now costs more legitimate
    # short messages than it saves.
    if turnstile_verified:
        return False, ""

    # XRPL-relevance drop filter (Charlie ruling 2026-09-21, Monday
    # build item 6 — cheap second layer while Turnstile waits on the
    # site key). Real contact traffic to xrpldashboard names an
    # XRPL-adjacent topic: XRPL, XRP, RLUSD, AMM, MPT, NFT, trustline,
    # tokens, credentials, /check, etc. Yesterday's 2,431 bot hits
    # were universally off-topic (SEO backlink pitches, "improve your
    # rankings", "we build websites", "hi I want to know your price").
    # Any submission that names NONE of the on-topic terms in either
    # subject/name/email/message is dropped as XRPL-irrelevant.
    #
    # This is a soft filter — genuine contact from someone who omits
    # every keyword is possible but rare (the visitor is already on
    # xrpldashboard.com; naming XRP-adjacent terms is natural). If it
    # ever mis-fires we hear about it via email fallback (footer
    # contact address). Not an XSS/security surface; just spam
    # attrition.
    # Terms use surrounding-space anchoring where a bare fragment would
    # false-positive on common English words. Every term is matched
    # against `_blob` which has a leading + trailing space stitched in,
    # so " mpt " catches "mpt"/"mpts" without matching "attempt/prompt/empty".
    _XRPL_RELEVANCE_TERMS = (
        " xrpl", " xrp ", " xrp,", " xrp.", " xrp!", " xrp?", " xrp:", " xrp;",
        " xrp\n", " rlusd", " amm", " mpt", " nft", " trustline", " issuer",
        " token", " credential", " /check", " dashboard", " wallet",
        " ledger", " ripple", " stablecoin", " receipt", " anchor",
        " signed snapshot", " signed-snapshot", " amendment",
    )
    # Email/domain hint: `jane@ripple.com` should match ` ripple` even
    # though the '@' would otherwise glue the local-part to the domain.
    # Convert '@' → ' ' before stitching, so domain fragments (ripple,
    # xrpl, xrpldashboard, etc.) get a leading space and match cleanly.
    _email_blob = (email or "").lower().replace("@", " ")
    _blob = (
        " " + msg_lower.replace("\r", " ").replace("\n", " ")
        + " " + ua_lower
        + " " + _email_blob
        + " " + (name or "").lower()
        + " "
    )
    if not any(term in _blob for term in _XRPL_RELEVANCE_TERMS):
        return True, "xrpl_irrelevant"

    return False, ""


@app.route("/click/contact")
def click_contact():
    """Click logger + purpose-routed redirect to /contact. purpose is
    baked into cta_id so click analytics segment by intent."""
    purpose = (request.args.get("purpose") or "general").strip().lower()
    if purpose not in CONTACT_PURPOSES:
        purpose = "general"
    try:
        ip = _client_ip()
        ua = (request.user_agent.string or "")[:300] or None
        ref_param = (request.args.get("ref") or "").strip()[:64] or None
        referrer = (request.referrer or "")[:300] or None
        country = request.headers.get("CF-IPCountry") \
            or request.headers.get("X-Vercel-IP-Country") \
            or request.headers.get("X-Country-Code")
        db.log_cta_click(
            cta_id=f"contact:{purpose}",
            ref_param=ref_param,
            referrer=referrer,
            visitor_hash=_visitor_hash(ip, ua),
            user_agent=ua,
            country=country,
        )
    except Exception:
        pass
    dest = f"{url_for('contact_form')}?purpose={purpose}"
    ref = (request.args.get("ref") or "").strip()[:64]
    if ref:
        dest = f"{dest}&ref={ref}"
    return redirect(dest, code=302)


def _send_contact_alert(inquiry):
    """Best-effort Brevo SMTP alert for new /contact submissions. Same
    env-vars gate as the institutional alert; no-op if unset."""
    host = os.environ.get("SMTP_HOST", "").strip()
    port = os.environ.get("SMTP_PORT", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    pw = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip()
    to = os.environ.get("SMTP_TO", "").strip()
    missing = [k for k, v in (
        ("SMTP_HOST", host), ("SMTP_PORT", port), ("SMTP_USER", user),
        ("SMTP_PASS", pw), ("SMTP_FROM", sender), ("SMTP_TO", to),
    ) if not v]
    if missing:
        app.logger.warning("SMTP_DIAG contact alert skipped — missing env: %s",
                           ",".join(missing))
        return False
    try:
        import smtplib
        from email.message import EmailMessage
        purpose_label = CONTACT_PURPOSES.get(
            inquiry["purpose"], inquiry["purpose"]
        )
        msg = EmailMessage()
        msg["Subject"] = (
            f"[xrpldashboard] {purpose_label}: "
            f"{inquiry.get('name') or inquiry['email']}"
        )
        msg["From"] = sender
        msg["To"] = to
        msg["Reply-To"] = inquiry["email"]
        lines = [
            f"Purpose:   {purpose_label} ({inquiry['purpose']})",
            f"Name:      {inquiry.get('name') or '—'}",
            f"Email:     {inquiry['email']}",
            f"Country:   {inquiry.get('country') or '?'}",
            f"Ref:       {inquiry.get('ref_param') or '—'}",
            f"Referrer:  {inquiry.get('referrer') or '—'}",
            "",
            "Message:",
            inquiry["message"],
            "",
            f"— row id {inquiry.get('id')}",
        ]
        msg.set_content("\n".join(lines))
        with smtplib.SMTP(host, int(port), timeout=10) as s:
            s.starttls()
            s.login(user, pw)
            s.send_message(msg)
        app.logger.warning("SMTP_DIAG contact alert sent row_id=%s to=%s",
                           inquiry.get("id"), to)
        return True
    except Exception as e:
        app.logger.warning("SMTP_DIAG contact alert FAILED exc=%s: %s",
                           type(e).__name__, str(e)[:200])
        return False


@app.route("/contact", methods=["GET"])
@limiter.limit("60 per minute")
def contact_form():
    """Render the on-site general contact form. purpose enum drives the
    headline; unknown values fall back to 'general'."""
    purpose = (request.args.get("purpose") or "general").strip().lower()
    if purpose not in CONTACT_PURPOSES:
        purpose = "general"
    ref = (request.args.get("ref") or "").strip()[:64] or None
    return render_template(
        "contact.html",
        purpose=purpose,
        purpose_label=CONTACT_PURPOSES[purpose],
        purposes=CONTACT_PURPOSES,
        ref_param=ref,
        submitted=False,
        turnstile_enabled=turnstile_verify.TURNSTILE_ENABLED,
        turnstile_site_key=turnstile_verify.TURNSTILE_SITE_KEY,
    )


@app.route("/contact", methods=["POST"])
@limiter.limit("6 per hour")
def contact_submit():
    """Validate + persist + fire Brevo alert. Same aggressive rate limit
    as the institutional form because Charlie reads by hand. Honeypot
    field 'website' (invisible in the UI) catches naive bots.

    Turnstile (2026-09-23) is layer 1 — verified server-side against
    Cloudflare's siteverify. XRPL-relevance filter is layer 2. Fail-closed
    when the env is missing."""
    _diag = {
        "ip_last": (_client_ip() or "")[-6:],
        "ua_head": (request.user_agent.string or "")[:24],
        "ts_len": len((request.form.get("cf-turnstile-response") or "").strip()),
        "email_ok": _looks_like_email(
            (request.form.get("email") or "").strip()),
        "msg_len": len((request.form.get("message") or "").strip()),
        "hp": bool((request.form.get("website") or "").strip()),
    }
    def _log(stage, extra=""):
        app.logger.warning("CONTACT_DIAG stage=%s %s %s", stage, _diag, extra)

    if not turnstile_verify.TURNSTILE_ENABLED:
        _log("503_env_missing")
        return render_template(
            "contact.html",
            submitted=False,
            purpose="general",
            purpose_label=CONTACT_PURPOSES["general"],
            purposes=CONTACT_PURPOSES,
            ref_param=None,
            errors=["The form is temporarily unavailable. "
                    "Please email contact@xrpldashboard.com directly."],
            turnstile_enabled=False,
            turnstile_site_key="",
        ), 503

    ts_token = (request.form.get("cf-turnstile-response") or "").strip()
    ts_ok, ts_reason = turnstile_verify.verify_turnstile(
        ts_token, remote_ip=_client_ip(),
    )
    if not ts_ok:
        _log("drop_turnstile", "reason=" + ts_reason)
        db.log_contact_bot_drop(
            (request.user_agent.string or "")[:300] or None,
            "turnstile_fail:" + ts_reason,
        )
        return render_template(
            "contact.html",
            submitted=True,  # soft-drop: same fake-200 as other bot signatures
            purpose="general",
            purpose_label=CONTACT_PURPOSES["general"],
            purposes=CONTACT_PURPOSES,
            ref_param=None,
            turnstile_enabled=turnstile_verify.TURNSTILE_ENABLED,
            turnstile_site_key=turnstile_verify.TURNSTILE_SITE_KEY,
        )
    _log("layer1_pass")

    if (request.form.get("website") or "").strip():
        _log("drop_honeypot")
        return render_template(
            "contact.html",
            submitted=True,
            purpose="general",
            purpose_label=CONTACT_PURPOSES["general"],
            purposes=CONTACT_PURPOSES,
            ref_param=None,
            turnstile_enabled=turnstile_verify.TURNSTILE_ENABLED,
            turnstile_site_key=turnstile_verify.TURNSTILE_SITE_KEY,
        )

    purpose = (request.form.get("purpose") or "general").strip().lower()
    if purpose not in CONTACT_PURPOSES:
        purpose = "general"
    name = (request.form.get("name") or "").strip()[:200] or None
    email = (request.form.get("email") or "").strip()[:254]
    message = (request.form.get("message") or "").strip()[:5000]
    ref_param = (request.form.get("ref") or "").strip()[:64] or None

    errors = []
    if not _looks_like_email(email):
        errors.append("Please enter a valid email address.")
    if len(message) < 10:
        errors.append("Please include a short message (10+ characters).")

    if errors:
        return render_template(
            "contact.html",
            submitted=False,
            purpose=purpose,
            purpose_label=CONTACT_PURPOSES[purpose],
            purposes=CONTACT_PURPOSES,
            ref_param=ref_param,
            errors=errors,
            form={"name": name, "email": email, "message": message},
        ), 400

    ip = _client_ip()
    ua = (request.user_agent.string or "")[:300] or None
    referrer = (request.referrer or "")[:300] or None
    country = request.headers.get("CF-IPCountry") \
        or request.headers.get("X-Vercel-IP-Country") \
        or request.headers.get("X-Country-Code")

    # Bot filter — soft-drop: bot gets a fake-200 success page, payload
    # goes nowhere, bot never learns it was filtered. The drop is logged
    # (ts + UA + signature only, no payload) so campaign decay is auditable.
    is_bot, bot_sig = _is_bot_contact_submission(
        ua or "", message, email=email, name=name or "",
        turnstile_verified=True,  # got here only if layer-1 passed
    )
    if is_bot:
        _log("drop_layer2", "sig=" + bot_sig)
        db.log_contact_bot_drop(ua, bot_sig)
        return render_template(
            "contact.html",
            submitted=True,
            purpose=purpose,
            purpose_label=CONTACT_PURPOSES[purpose],
            purposes=CONTACT_PURPOSES,
            ref_param=ref_param,
        )
    _log("layer2_pass")

    try:
        row_id = db.insert_contact_inquiry(
            purpose=purpose, name=name, email=email, message=message,
            ref_param=ref_param, referrer=referrer,
            visitor_hash=_visitor_hash(ip, ua),
            user_agent=ua, country=country,
            turnstile_verified=True,  # only reachable path
        )
    except Exception as _e:
        _log("insert_fail", "exc=" + type(_e).__name__)
        return render_template(
            "contact.html",
            submitted=False,
            purpose=purpose,
            purpose_label=CONTACT_PURPOSES[purpose],
            purposes=CONTACT_PURPOSES,
            ref_param=ref_param,
            errors=["Something went wrong saving your message. "
                    "Please email contact@xrpldashboard.com directly."],
            form={"name": name, "email": email, "message": message},
        ), 500

    _log("inserted", "row_id=%s" % row_id)

    if row_id is not None:
        sent = _send_contact_alert({
            "id": row_id, "purpose": purpose, "name": name, "email": email,
            "message": message, "ref_param": ref_param,
            "referrer": referrer, "country": country,
        })
        _log("alert", "sent=%s" % sent)
        if sent:
            db.mark_contact_inquiry_alerted(row_id)

    return render_template(
        "contact.html",
        submitted=True,
        purpose=purpose,
        purpose_label=CONTACT_PURPOSES[purpose],
        purposes=CONTACT_PURPOSES,
        ref_param=ref_param,
    )


def _rank_status_order(r):
    """Sort: exact USD-pegged > estimated XRP-paired > non-XRP > error.
    Within each group, descending TVL."""
    order = {"exact": 0, "estimated": 1, "non_xrp_pair": 2, "error": 3}.get(
        r.get("tvl_status"), 4)
    return (order, -(r.get("tvl_usd") or 0))


@app.route("/pools")
def pools():
    """Browse every indexed AMM, ranked by TVL.

    Reads amm_ranked.json (produced by rank_amms.py) and shows a tiered
    view: a hero strip of the top 10, then a paginated table that defaults
    to top 100 (?tier=100|500|all). The header reflects how many pools
    have been indexed by the bootstrap scan, not just how many are ranked
    so far — so users see "9,500+ indexed" even if ranking is mid-run."""
    _PAGE_SIZE = 500
    valid_tiers = {"100": 100, "500": 500}
    tier = (request.args.get("tier") or "").strip().lower()
    has_page = request.args.get("page") is not None

    ranked, meta = _ranked_amm_snapshot()

    # Strict TVL desc — header says "by TVL", so sort by TVL. Pools with no
    # USD value (non_xrp_pair, error) sink to the bottom. Status pill on
    # each row still surfaces exact-vs-estimated trust.
    ranked = sorted(
        ranked,
        key=lambda r: (
            0 if (r.get("tvl_usd") or 0) > 0 else 1,
            -(r.get("tvl_usd") or 0),
        ),
    )

    top10 = [r for r in ranked if (r.get("tvl_usd") or 0) > 0][:10]

    if has_page:
        pass  # fall through to browse-all branch below
    elif tier not in valid_tiers:
        tier = "100"  # unknown or missing tier → default top-100

    if not has_page and tier in valid_tiers:
        limit = valid_tiers[tier]
        rows = ranked[:limit]
        page = None
        total_pages = None
    else:
        # browse-all: paginated at PAGE_SIZE rows per page
        tier = "browse"
        try:
            page = max(1, int(request.args.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        total_pages = max(1, (len(ranked) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, total_pages)
        offset = (page - 1) * _PAGE_SIZE
        rows = ranked[offset : offset + _PAGE_SIZE]

    indexed_count = meta.get("indexed_count") or 0
    exact_count_all = sum(1 for r in ranked if r.get("tvl_status") == "exact")
    estimated_count_all = sum(1 for r in ranked if r.get("tvl_status") == "estimated")
    non_xrp_pair_count_all = sum(1 for r in ranked if r.get("tvl_status") == "non_xrp_pair")
    # ranked_count is the visible breakdown sum, not len(ranked). `error`
    # rows are operational (RPC flake, schema migration partial) — they
    # belong in worker logs, not the public stats card. Reconciles math
    # by construction: ranked_count == exact + estimated + non_xrp_pair
    # even if error rows are present in the ranked list.
    ranked_count = exact_count_all + estimated_count_all + non_xrp_pair_count_all
    spoof_count_all = sum(
        1
        for r in ranked
        for side in (r.get("asset_a"), r.get("asset_b"))
        if isinstance(side, dict) and side.get("unverified_brand")
    )
    rank_finished = meta.get("finished_at") is not None
    rank_started = meta.get("started_at") is not None
    rank_in_progress = rank_started and not rank_finished

    # Aggregate: total TVL across exact + estimated only (non_xrp_pair has
    # tvl_usd=None, error has no value either).
    total_tvl_usd = sum(
        (r.get("tvl_usd") or 0)
        for r in ranked
        if r.get("tvl_status") in ("exact", "estimated")
    )

    # Treemap-hero data: share-of-top-10 drives bar widths, share-of-all
    # gives the concentration headline. Mutates top10 in place since the
    # template iterates the same list.
    top10_total_tvl = sum((p.get("tvl_usd") or 0) for p in top10)
    for p in top10:
        tvl = p.get("tvl_usd") or 0
        p["share_of_top10"] = (tvl / top10_total_tvl * 100.0) if top10_total_tvl else 0
    top10_share_of_all = (
        (top10_total_tvl / total_tvl_usd * 100.0) if total_tvl_usd else 0
    )

    snapshot_age_label = None
    try:
        # Age the chip from when rank_amms actually FINISHED, not from
        # snapshot_ts. snapshot_ts is the row/file touch time -- in the
        # file path it is literally os.path.getmtime(AMM_RANKED_PATH) --
        # so a re-read or re-write makes a 20h-old ranking read as fresh.
        # Measured 2026-11-12: chip said "1h ago" while finished_at was
        # 2026-11-12T04:50Z, about 20h earlier. The values were right; the
        # age label was not. Fall back to snapshot_ts only when the walker
        # never recorded a finish.
        age = _amm_snapshot_age_seconds(meta)
        if age is not None:
            if age < 60:
                snapshot_age_label = f"{age}s ago"
            elif age < 3600:
                snapshot_age_label = f"{age // 60}m ago"
            elif age < 86400:
                snapshot_age_label = f"{age // 3600}h ago"
            else:
                snapshot_age_label = f"{age // 86400}d ago"
    except Exception:
        pass

    return render_template(
        "pools.html",
        top10=top10,
        rows=rows,
        tier=tier,
        indexed_count=indexed_count,
        ranked_count=ranked_count,
        exact_count_all=exact_count_all,
        estimated_count_all=estimated_count_all,
        non_xrp_pair_count_all=non_xrp_pair_count_all,
        spoof_count_all=spoof_count_all,
        rank_finished=rank_finished,
        rank_in_progress=rank_in_progress,
        total_tvl_usd=total_tvl_usd,
        top10_total_tvl=top10_total_tvl,
        top10_share_of_all=top10_share_of_all,
        snapshot_age_label=snapshot_age_label,
        page=page,
        total_pages=total_pages,
        # GAP-5: provenance of the ranking pass behind this snapshot
        # (rank_amms heartbeat); banner fires only on fallback-public-rpc.
        page_sourcing=meta.get("sourcing") or "sovereign",
        # 2027-01-01 TVL correction note. Self-expiring; see
        # POOLS_CORRECTIONS. Empty list renders nothing at all.
        pools_corrections=_visible_pools_corrections(),
    )


_XRPL_ADDR_CHARS = set("rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz")


def _is_xrpl_address(s):
    """Loose XRPL address validation: starts with 'r', 25-35 base58 chars."""
    if not s or not isinstance(s, str):
        return False
    if not s.startswith("r"):
        return False
    if not (25 <= len(s) <= 35):
        return False
    return all(c in _XRPL_ADDR_CHARS for c in s)


# A wallet render is the most expensive page on the site: the live path
# fans out across five cascading branches (main/lp/escrow/offer/mpt), each
# able to retry to a fallback node, and measured 1.15-5.68s against
# Render's 5s health-check timeout. 2026-11-23: one scraper at ~14 req/min
# from a single IP put three workers into that tail at once and /healthz
# missed its probe twice (Sun 20:50, Mon 08:13). 60/min was sized for a
# cheap page. NOTE the limiter is storage_uri="memory://", so this budget
# is PER WORKER -- with 3 workers the real per-IP ceiling is ~12/min, which
# on its own would NOT have stopped that scraper. The concurrency cap
# below, not this number, is what protects /healthz.
_WALLET_RENDER_SEM = threading.BoundedSemaphore(2)
WALLET_BUSY_RETRY_AFTER_SECONDS = 5


def _wallet_warm_exempt():
    """Skip the 4/min per-IP limit for wallet_summary_walker's OWN renders.

    WHY THIS EXISTS (2026-12-06). #249 made the walker set
    WALLET_FORCE_RENDER so its render can never be a cache hit. That sent
    every warm request down the LIVE path, which sits below the limiter --
    so the walker burned its 4/min budget after four wallets and the
    remaining 18 of 22 rows stayed stale. It failed safely (the walker
    refuses to persist a 429 body rather than caching an error page), but
    nothing regenerated.

    KEYED ON THE FLAG, NOT ON THE IP. An exemption keyed on 127.0.0.1 is
    the obvious-looking version and it is wrong: relay/tunnel traffic can
    arrive at this app AS localhost, so an IP-based exemption would
    unthrottle real visitors and hand the 2026-11-23 scraper its tail back.
    WALLET_FORCE_RENDER can only be set in-process by the walker (module
    global, never a header or query param), so no request can reach this
    exemption from outside the process.

    Read the module global at call time -- flask-limiter calls this per
    request, so a captured value would freeze the answer at import.
    """
    return WALLET_FORCE_RENDER


@app.route("/wallet/<address>")
@limiter.limit("4 per minute", exempt_when=_wallet_warm_exempt)
def wallet(address):
    """Live wallet detail view: balance, reserve, network graph of
    counterparties, 30d activity pulse. Reads directly from XRPL.

    Cached 5min per (address, lookback_days). Designed to double as an
    integrity check — every metric is verifiable against XRPSCAN/Bithomp."""
    address = (address or "").strip()
    if not _is_xrpl_address(address):
        # Render the branded 404 instead of a zero-filled wallet view —
        # zeros silently misrepresent a malformed/nonexistent address as
        # an empty-but-valid wallet, which is misleading on a page that
        # doubles as an integrity check.
        return render_template("404.html"), 404

    # Charlie ruling 2026-09-21 Mon PM: exchange-scale wallets (~8s
    # cold render) blew past the label-agreement canary's 4s timeout
    # and made a real reader wait. wallet_summary_walker pre-renders
    # the top-20 hot wallets every 5 min; check PG first, serve sub-ms
    # if fresh (<30 min old), fall through to the adaptive live fetch
    # for everyone else.
    try:
        # WALLET_FORCE_RENDER (2026-12-06): wallet_summary_walker sets this
        # in-process before driving this route, so its render can never be a
        # cache hit. Without it the walker read its own stored output and
        # saved it back every 5 minutes -- a read-back loop that carried
        # 2026-09-23 HTML forward for 74 days and hid every /wallet template
        # change, including the owner-name fix in #247. Module flag, not a
        # header or query param: an external request must never be able to
        # force an uncapped live render.
        body_html, age_s, gen_ms = (
            (None, None, None) if WALLET_FORCE_RENDER
            else db.read_wallet_summary(address)
        )
        if body_html and age_s is not None and age_s < 30 * 60:
            from flask import make_response
            resp = make_response(body_html)
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.headers["X-Wallet-Cache"] = f"wallet_summary age={int(age_s)}s gen_ms={gen_ms}"
            return resp
    except Exception:
        pass

    # BOUNDED CONCURRENCY (2026-11-23). Everything above this point is the
    # pre-rendered PG fast path: sub-ms, zero RPC, so it stays uncapped --
    # capping it would 503 cheap hits for no benefit. Everything below is
    # the live fan-out. Non-blocking acquire: queueing here is what starved
    # /healthz, so a full slot set must fail fast rather than wait.
    # BoundedSemaphore(2) is PER WORKER; across 3 workers that allows 6
    # concurrent live renders and leaves 6 of each worker's 8 threads free
    # to answer /healthz.
    if not _WALLET_RENDER_SEM.acquire(blocking=False):
        # Inline body on purpose: no template lookup, no Jinja render. We
        # are shedding load because the worker is saturated, so the reject
        # path must not itself do work. (There is no wallet_busy.html, and
        # adding one would mean a template render on every rejection.)
        resp = Response(
            "<!doctype html><title>Busy</title>"
            "<h1>Wallet view is busy</h1>"
            "<p>Too many wallet pages are rendering right now. "
            "Retry in a few seconds.</p>",
            status=503,
            mimetype="text/html",
        )
        resp.headers["Retry-After"] = str(WALLET_BUSY_RETRY_AFTER_SECONDS)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    try:
        return _wallet_live_render(address)
    finally:
        _WALLET_RENDER_SEM.release()


def _wallet_live_render(address):
    """The expensive half of the wallet view, held under _WALLET_RENDER_SEM."""
    data = fetch_wallet_data_cached(address)
    # Surface the live USD anchor on every wallet render so the user can
    # see where the dollar figures come from. Cheap (cached ~60s in oracle).
    try:
        from price_oracle import xrp_usd, xrp_usd_sources
        data["xrp_usd"] = xrp_usd()
        data["xrp_usd_sources"] = xrp_usd_sources()
    except Exception:
        data["xrp_usd"] = None
        data["xrp_usd_sources"] = []
    # Sourcing disclosure — the wallet envelope carries the worse_sourcing()
    # aggregate across every fetch the render performed (main path + LP pool
    # + escrow/offer/MPT pool). The banner + footer key off page_sourcing,
    # mirroring /lending and /cold-storage.
    from sovereign_tunnel_client import SOURCING_SOVEREIGN
    page_sourcing = data.get("sourcing") or SOURCING_SOVEREIGN
    import wallet_data
    return render_template(
        "wallet.html",
        data=data,
        page_sourcing=page_sourcing,
        wallet_qr_svg=_wallet_qr_svg(address),
        cache_ttl_seconds=wallet_data.CACHE_TTL,
    )


_CHECK_JSON_METHODOLOGY_URL = "https://xrpldashboard.com/methodology#for-ai-agents"


def _check_prefers_json(req) -> bool:
    """Content-negotiation for /check. True when caller asked for JSON.

    Browsers send `text/html,…,application/json;q=0.9` → HTML wins.
    AI-agent fetchers sending `Accept: application/json` → JSON wins.
    A missing / `*/*` Accept header stays HTML (backwards-compat with
    the paste-box path and curl defaults).

    v0.9 (2026-08-30): the `/check.json` alias route and the `?format=json`
    query param both force JSON regardless of Accept header so machine
    callers don't have to construct headers.
    """
    if req.path == "/check.json":
        return True
    if (req.args.get("format") or "").lower() == "json":
        return True
    # Werkzeug's MIMEAccept is truthy for `*/*`, so `not accept` never
    # fires for a bare curl (which sends `Accept: */*`). Check the raw
    # header for the empty / wildcard case explicitly.
    raw_accept = (req.headers.get("Accept") or "").strip()
    if not raw_accept or raw_accept == "*/*":
        return False
    accept = req.accept_mimetypes
    # text/html listed first so a `*/*` fragment in a longer header ties
    # to HTML rather than JSON (audit finding 2026-08-30).
    best = accept.best_match(
        ["text/html", "application/json"], default="text/html"
    )
    return best == "application/json"


# ---------------------------------------------------------------------------
# /check.json v0.9 — per-verdict Ed25519 signing (DRAFT, 2026-08-30).
#
# Field names and envelope shape are subject to Charlie's Tue 2026-09-01 EOD
# ruling before v1.0 freezes them. Enabled only when CHECK_SIGNING_KEY_PATH
# env var points at a readable unencrypted Ed25519 PEM (hot key, separate
# from the snapshot cold key). Unset → sig_ed25519 = null in output, no
# crash. Fail-quiet-with-null-sig parallels x402_rails.py's pay_to empty
# default: a downstream that expects a signature will see null and know
# to fix the deploy rather than silently trust an absent sig.
#
# Key lifecycle owed as its own ruling; docs/BUSINESS_TRACK_CHECKLIST_2026-
# 08-30.md carries the pointer.
# ---------------------------------------------------------------------------

_CHECK_V09_SIGNER_ID = "check.xrpldashboard.com"
_CHECK_V09_KEY_CACHE = {"loaded": False, "key": None}


def _check_v09_load_signing_key():
    """Load the /check hot signing key lazily; None if unavailable."""
    cache = _CHECK_V09_KEY_CACHE
    if cache["loaded"]:
        return cache["key"]
    cache["loaded"] = True
    key_path = os.environ.get("CHECK_SIGNING_KEY_PATH", "").strip()
    if not key_path or not os.path.exists(key_path):
        return None
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
        with open(key_path, "rb") as f:
            priv = serialization.load_pem_private_key(
                f.read(), password=None
            )
        if isinstance(priv, Ed25519PrivateKey):
            cache["key"] = priv
            return priv
        app.logger.error(
            "CHECK_SIGNING_KEY_PATH=%r is not an Ed25519 private key",
            key_path,
        )
    except Exception:
        app.logger.exception(
            "failed to load /check.json signing key from %r", key_path
        )
    return None


def _check_v09_sign(envelope: dict) -> dict:
    """Return envelope with a `proof.check_v09_signature` block added.

    Canonical hash is SHA-256 of `signed_snapshot._canonical_json(...)` —
    same canonicalization the snapshot signer uses. Hash covers the
    envelope with the signature block absent (self-reference would be
    circular), so verifiers reconstruct the same bytes.

    Signing routes through the Mac sig-service (`sig_client`) over the
    CF-Access tunnel — the private key never enters this process. Fail-
    open: if the sig-service is unreachable/locked/rate-limited, the
    envelope still ships with `sig_ed25519: null` and `sig_status`
    describing why. Verifiers see the null and know it's an infra hop,
    not a validity claim.
    """
    import copy
    import hashlib
    from signed_snapshot import _canonical_json
    import sig_client

    envelope_for_hash = copy.deepcopy(envelope)
    envelope_for_hash.get("proof", {}).pop("check_v09_signature", None)
    canonical = _canonical_json(envelope_for_hash)
    canonical_hash = hashlib.sha256(canonical).hexdigest()

    # Forward the end-user's UA to sig-service via X-Original-User-Agent
    # so the sig-audit log can distinguish external visitors from
    # JJ/canary traffic (Charlie ruling 2026-09-09 morning). Guarded
    # for the rare case someone calls _check_v09_sign outside a Flask
    # request context (unit tests, backfill scripts).
    _caller_ua = None
    try:
        if request is not None:
            _caller_ua = request.headers.get("User-Agent")
    except RuntimeError:  # outside request context
        _caller_ua = None

    sig_block, status = sig_client.sign_receipt(
        canonical_hash, kind="check", caller_ua=_caller_ua,
    )

    sig_out = {
        "canonical_hash_sha256": canonical_hash,
        "canonicalization": "sorted-keys-no-whitespace-utf8",
        "sig_status": status,
    }
    if sig_block:
        sig_out["signer"] = sig_block.get("signing_key_fingerprint")
        sig_out["sig_ed25519"] = sig_block.get("signature_ed25519_hex")
        sig_out["domain_separator"] = sig_block.get("domain_separator")
        sig_out["signed_at_utc"] = sig_block.get("signed_at_utc")
    else:
        sig_out["signer"] = None
        sig_out["sig_ed25519"] = None
        sig_out["sig_unreachable_at_utc"] = sig_client._iso_utc_now()

    signed = copy.deepcopy(envelope)
    signed.setdefault("proof", {})["check_v09_signature"] = sig_out
    return signed


def _check_strip_top_null_keys(payload: dict) -> dict:
    """Remove top-level keys with None values before envelope wrap.

    /check result dicts carry rendering hints (`next_action=None` for
    the empty-message case and the URL safety-gate reject case) which
    are UI signals, not missing sub-sources. The envelope contract
    treats top-level nulls as missing sub-sources, so strip them before
    wrap_envelope validation runs.
    """
    return {k: v for k, v in payload.items() if v is not None}


RECEIPT_PUBKEY_FP_PATH = os.path.join(HERE, "receipt_pubkey_fingerprint.txt")


def _receipt_pubkey_fingerprint() -> str | None:
    """Fingerprint of the key that actually signs /check.json verdicts.

    /check.json is signed with the RECEIPT key (A4:0F:...), recorded in
    `proof.check_v09_signature.signer`. Its server block, however, came
    from mcp_server.wrap_envelope, whose _server_block() stamps the
    SNAPSHOT key (7F:D4:...) read from snapshot_pubkey_fingerprint.txt.
    So the envelope advertised one key and signed with another, and a
    client pinning the key our own docs tell it to pin would reject a
    perfectly valid response -- or accept one against the wrong key.
    Read from the file rather than hardcoding a second copy.
    """
    try:
        with open(RECEIPT_PUBKEY_FP_PATH) as f:
            return f.read().strip() or None
    except Exception:  # noqa: BLE001 -- missing file must not 500 /check.json
        return None


def _check_json_response(result: dict, *, status: int = 200) -> Response:
    """Wrap a /check result in the proof-annotation envelope."""
    from mcp_server import wrap_envelope
    couldnt = result.get("couldnt_check") or []
    honest_partial = bool(couldnt)
    if honest_partial:
        labels = [
            c.get("label", "?") for c in couldnt if isinstance(c, dict)
        ]
        scope_note = (
            "One or more sub-sources didn't answer in time or returned "
            "no data (RDAP / crt.sh / on-chain lookup / OFAC / TOML "
            "fetch): "
            + ", ".join(labels)
            + ". Everything else in `data` is present."
        )
    else:
        scope_note = None

    payload = _check_strip_top_null_keys(result)
    envelope = wrap_envelope(
        payload,
        source="xrpldashboard/check-endpoint",
        as_of=result.get("checked_at_utc"),
        freshness_contract="≤ 5min",
        methodology_url=_CHECK_JSON_METHODOLOGY_URL,
        cross_check_status="not_applicable",
        honest_partial=honest_partial,
        scope_note=scope_note,
    )
    # Correct the server block BEFORE signing. The canonical hash in
    # _check_v09_sign covers the WHOLE envelope minus
    # proof.check_v09_signature -- `server` included -- so mutating the
    # fingerprint afterwards would ship a payload whose hash no longer
    # matches its signature, breaking every verifier. Order is the fix.
    _fp = _receipt_pubkey_fingerprint()
    if isinstance(envelope.get("server"), dict):
        if _fp:
            envelope["server"]["public_key_fingerprint"] = _fp
        # Not an MCP endpoint; the block is reused from wrap_envelope.
        envelope["server"]["name"] = "xrpldashboard"
    envelope = _check_v09_sign(envelope)
    response = jsonify(envelope)
    response.status_code = status
    return response


@app.route("/check", methods=["GET", "POST"])
@limiter.limit("60 per minute")
def check_page():
    """D1 + D2 + D3 + D4: paste an XRPL address, token, URL, or a whole
    message, get timestamped/sourced signals.

    Facts-not-verdicts by construction — every returned signal carries
    label + source + checked_at_utc, and status pill summarizes WHAT
    IDENTITY CLAIM EXISTS ON THE LEDGER, not whether the subject is
    safe to interact with.

    Two input modes:
      GET  ?q=…         — permalink form for address / token / URL.
      POST body m=…     — message triage (D4). NEVER a permalink.
                          Message contents are not stored anywhere;
                          _log_page_view skips POST so no page_view
                          row lands with the message in the URL. Back-
                          button hits the empty GET, not a rehydrated
                          message. This is a hard privacy contract
                          with /privacy §2b — do not change it without
                          updating that section.
    """
    # --- D4 message triage (POST) ------------------------------------
    if request.method == "POST":
        # Read message from form, clamp to a bounded size. NEVER store
        # this value beyond the request scope — no DB write, no cache,
        # no log line containing the full message. The 120-char preview
        # in the app request log is the only durable trace; a text
        # preview of an INPUT TYPE, not the input's content.
        raw_message = (request.form.get("m") or "").strip()
        if len(raw_message) > 8000:
            raw_message = raw_message[:8000]
        # Ephemeral request-log breadcrumb: type + short preview only.
        # Goes through gunicorn's stderr, not a queryable store. See
        # /privacy §2b: pasted content is NOT stored in the database.
        preview = raw_message[:120].replace("\n", " ")
        app.logger.info(
            "check_message input: len=%d preview=%r",
            len(raw_message), preview,
        )
        import check_data
        try:
            result = check_data.check_message(raw_message)
            input_error = None
        except Exception:
            app.logger.exception("check_page: message triage failed")
            result = None
            input_error = babel_gettext(
                "Something went wrong checking that message. "
                "Try again in a moment."
            )
        # Deliberately pass query="" so back-button rehydration does
        # not resurface the message. Empty paste box + "paste again"
        # is the graceful path (Charlie's D4a-Q1 answer).
        if result is not None and _check_prefers_json(request):
            return _check_json_response(result)
        return render_template(
            "check.html",
            query="",
            result=result,
            input_error=input_error,
        )

    # --- GET fallthrough: D1/D2/D3 permalink path --------------------
    q = (request.args.get("q") or "").strip()
    result = None
    input_error = None

    if q:
        try:
            import check_data
            # URL form has highest precedence when scheme is explicit.
            if "://" in q:
                host = check_data._extract_hostname(q)
                if host and check_data._domain_is_safe(host):
                    result = check_data.check_url(q)
                else:
                    input_error = babel_gettext(
                        "That URL fails a basic safety gate (private-network "
                        "IP, invalid shape, or off-standard characters)."
                    )
            elif "." in q:
                # Token form: SYMBOL.rIssuer — issuer must be a valid r-address.
                symbol, _, rest = q.partition(".")
                symbol = symbol.strip()
                rest = rest.strip()
                if symbol and _is_xrpl_address(rest):
                    result = check_data.check_token(symbol, rest)
                elif check_data._domain_is_safe(q):
                    # Bare domain (e.g. "bitstamp.com") — treat as URL form.
                    result = check_data.check_url(q)
                else:
                    input_error = babel_gettext(
                        "That doesn't look like an XRPL wallet address, "
                        "a token (SYMBOL.rIssuer), or a URL/domain."
                    )
            elif _is_xrpl_address(q):
                result = check_data.check_address(q)
            else:
                input_error = babel_gettext(
                    "That doesn't look like an XRPL wallet address "
                    "(starts with 'r'), a token (SYMBOL.rIssuer), "
                    "or a URL/domain."
                )
        except Exception:
            app.logger.exception("check_page: lookup failed")
            input_error = babel_gettext(
                "Something went wrong checking that. Try again in a moment."
            )

    if _check_prefers_json(request):
        if result is not None:
            return _check_json_response(result)
        # Empty query or user-input error: JSON-shaped 400 for machine
        # callers so they get a structured signal, not an HTML paste-box.
        return (
            jsonify({
                "error": input_error or "no query provided (use ?q=...)",
                "query": q,
            }),
            400,
        )

    return render_template(
        "check.html",
        query=q,
        result=result,
        input_error=input_error,
    )


@app.route("/check.json", methods=["GET", "POST"])
@limiter.limit("60 per hour")
def check_json_page():
    """v0.9 machine surface — alias route that forces JSON regardless of
    Accept header. Reuses check_page's full D1-D4 dispatch. Anon IP
    rate-limit 60/hour (Charlie 2026-08-30 spec). API-key-tier bypass
    lands in v1.0 when key middleware wires up."""
    return check_page()


# ── Charlie ruling 2026-09-23 Wed 13:32 ET — API breadth (build item #2).
# Four new machine endpoints — /tokens.json /whales.json /pools.json
# /amendments.json — each carrying the same signed receipt envelope as
# /check.json (proof.check_v09_signature), rate-tiered via
# agent_tier_limit_rate, self-probes excluded from ai_crawler_hits by
# the existing @app.after_request classifier. Documented in
# agents.json.pricing_catalog (planned:true, mode=off) and in llms.txt.

def _machine_envelope(data: dict, source_slug: str,
                      freshness_contract: str) -> dict:
    """Build a proof-annotation envelope with the same shape /check.json
    uses. Signature is added by _check_v09_sign if the sig-service is
    reachable; else sig_status names the reason."""
    envelope = {
        "data": data,
        "proof": {
            "source": f"xrpldashboard/{source_slug}",
            "as_of": datetime.now(timezone.utc).replace(
                microsecond=0).isoformat().replace("+00:00", "Z"),
            "freshness_contract": freshness_contract,
            "methodology_url": f"{SITE_URL}/methodology#for-ai-agents",
            "sourcing": "sovereign",
            "cross_check_status": "not_applicable",
            "honest_partial": False,
        },
        "server": {
            "name": "xrpldashboard",
            "version": "2.0.0",
            "public_key_fingerprint": "A4:0F:B1:0A:9D:33:64:03",
            "docs": f"{SITE_URL}/methodology#for-ai-agents",
        },
    }
    return _check_v09_sign(envelope)


def _json_response(envelope: dict, *, status: int = 200) -> Response:
    body = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    resp = make_response(body, status)
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60"
    return resp


@app.route("/tokens.json")
@limiter.limit(agent_tier_limit_rate)
def tokens_json():
    """Top XRPL tokens with tier + warnings, machine-readable. Payload
    mirrors the /tokens page's registry view; signed like /check.json."""
    tokens_out = []
    if db.pg_available():
        try:
            with db.pg_connect() as conn, conn.cursor() as cur:
                cur.execute("""
                    SELECT tc.currency_hex, tc.issuer, tc.category, tc.tier,
                           tc.source, tc.citation_url,
                           tf.decoded_name, tf.trades_30d, tf.ticker_collision
                      FROM token_category_current tc
                      LEFT JOIN token_facts tf USING (currency_hex, issuer)
                     WHERE tc.tier IN ('verified','self-described','labeled')
                     ORDER BY tf.trades_30d DESC NULLS LAST
                     LIMIT 100
                """)
                for r in cur.fetchall():
                    tokens_out.append({
                        "currency_hex": r[0],
                        "issuer": r[1],
                        "category": r[2],
                        "tier": r[3],
                        "source": r[4],
                        "citation_url": r[5],
                        "decoded_name": r[6],
                        "trades_30d": int(r[7]) if r[7] is not None else None,
                        "ticker_collision_warning": bool(r[8]),
                    })
        except Exception:
            tokens_out = []
    env = _machine_envelope(
        {"tokens": tokens_out, "row_count": len(tokens_out),
         "vocab": ["verified", "self-described", "labeled", "bare", "unknown"]},
        source_slug="tokens-endpoint",
        freshness_contract="≤ 15min",
    )
    return _json_response(env)


@app.route("/whales.json")
@limiter.limit(agent_tier_limit_rate)
def whales_json():
    """Whale-stream summary: last-24h large-payment count + top movers
    (from whales_summary rollup), machine-readable + signed."""
    summary = {"count_24h": None, "cells": {}}
    if db.pg_available():
        try:
            with db.pg_connect() as conn, conn.cursor() as cur:
                cur.execute("""
                    SELECT tier, filter_type, elapsed_ms, LEFT(body, 2000) AS body_head
                      FROM whales_summary
                     WHERE tier IN ('1m','100k','25k')
                     LIMIT 20
                """)
                for tier, ft, elapsed, body_head in cur.fetchall():
                    key = f"{tier}:{ft}"
                    summary["cells"][key] = {
                        "elapsed_ms": int(elapsed) if elapsed is not None else None,
                        "body_snippet_length": len(body_head or ""),
                    }
        except Exception:
            pass
    env = _machine_envelope(
        {"summary": summary,
         "note": "Cells enumerate (tier × filter_type). The /whales HTML surface renders each cell as a live table; here we surface generation stats + snippet lengths only. Live stream: wss://wss.xrpldashboard.com (browser side) or /whales HTML for the rendered view."},
        source_slug="whales-endpoint",
        freshness_contract="≤ 3min",
    )
    return _json_response(env)


@app.route("/pools.json")
@limiter.limit(agent_tier_limit_rate)
def pools_json():
    """AMM pools ranked by TVL, machine-readable + signed. Payload
    from amm_ranked_pools (own-node computation).

    2026-10-25: ORDER BY tvl_usd DESC NULLS LAST LIMIT 50 in SQL. Until
    today this sliced [:50] of an UNORDERED read, so the signed "top 50"
    was an arbitrary heap-order 50 that did not contain the largest pool.
    The SQL limit also drops the per-request read from ~30k rows to 50."""
    pools_out = []
    try:
        ranked = db.read_amm_ranked_pools(order_by_tvl=True, limit=50) or []
        for p in ranked:
            pools_out.append({
                "pair": p.get("pair"),
                "amm_account": p.get("amm_account"),
                "asset_a": p.get("asset_a"),
                "asset_b": p.get("asset_b"),
                "amount_a": str(p.get("amount_a")) if p.get("amount_a") is not None else None,
                "amount_b": str(p.get("amount_b")) if p.get("amount_b") is not None else None,
                "tvl_usd": float(p.get("tvl_usd") or 0),
                "fee_pct": float(p.get("fee_pct") or 0),
                "kind": p.get("kind"),
                "tvl_status": p.get("tvl_status"),
            })
    except Exception:
        pools_out = []
    env = _machine_envelope(
        {"pools": pools_out, "row_count": len(pools_out)},
        source_slug="pools-endpoint",
        freshness_contract="≤ 15min",
    )
    return _json_response(env)


# Hard wall-clock bound for the live fallback. The assembler makes two
# upstream calls (own-node RPC + data.xrpl.org vote fetch); on a cold Render
# instance that measured 42.68s on 2026-11-18, which trips the public-route
# canary's ReadTimeout. 5s is comfortably above the warmed ~1-1.9s steady
# state and far below anything a machine client should wait.
_AMENDMENTS_LIVE_TIMEOUT_S = 5.0


def _amendments_block_live_bounded(timeout: float = _AMENDMENTS_LIVE_TIMEOUT_S) -> dict:
    """Assemble the amendments block live, but never block the request past
    `timeout` seconds.

    A worker thread cannot be cancelled, so the upstream call may still be
    running when we give up -- the thread is a daemon and its result is
    simply discarded. What this bounds is how long the REQUEST waits, which
    is the thing that was producing 40s+ public responses. Returning {} lets
    the caller report `served_from="unavailable"` rather than hang.
    """
    out: dict = {}

    def _run():
        try:
            from signed_snapshot import _assemble_amendments_block
            r = _assemble_amendments_block(datetime.now(timezone.utc))
            if isinstance(r, dict):
                out.update(r)
        except Exception:  # noqa: BLE001 -- fallback path, never 500 here
            pass

    t = threading.Thread(target=_run, name="amendments-live", daemon=True)
    t.start()
    t.join(timeout)
    return dict(out) if out else {}


@app.route("/amendments.json")
@limiter.limit(agent_tier_limit_rate)
def amendments_json():
    """XRPL amendments with per-amendment vote tallies, machine-readable
    + signed. Sourced from the same amendments_block signal the daily
    signed_snapshot metric uses.

    LEAF FIRST, bounded live fallback (2026-11-18). This route used to call
    _assemble_amendments_block() live on EVERY request. That assembler makes
    two upstream calls -- own-node RPC and the data.xrpl.org vote fetch --
    with no cache, so the public latency was whatever upstream happened to
    be. Measured on a cold Render instance right after a deploy: 9.41s,
    42.68s, 5.78s. Warmed it settles to ~1-1.9s, but every deploy reopens
    the cold window, and Render redeploys on every push to main including
    the nightly one-file OFAC data commit (autoDeploy: true, no
    buildFilter). A 42s response on a machine-readable route trips the
    public-route canary's ReadTimeout.

    The signed leaf already contains this exact block, written by the daily
    signer, and reading it is a local read with no upstream hop. So: serve
    the leaf, and only assemble live when there is no usable leaf -- under a
    hard wall-clock bound so a slow upstream can never again produce a
    40s+ public response.

    `served_from` is additive, so existing consumers are unaffected while
    an operator can see which path answered.
    """
    import amendments_permalink as ap  # module-local, as elsewhere in app.py

    amendments_block, served_from = {}, None

    # 1) Signed leaf -- local, no upstream hop.
    try:
        _dates = [d for d in _list_signed_snapshots()
                  if d >= ap.AMENDMENTS_BLOCK_SINCE]
        if _dates:
            _newest = max(_dates)
            _blk = ap.amendments_block_from_envelope(
                _read_signed_envelope(_newest) or {})
            if isinstance(_blk, dict) and _blk.get("per_amendment"):
                amendments_block = _blk
                served_from = f"signed_leaf:{_newest}"
    except Exception:  # noqa: BLE001 -- leaf unreadable, fall through to live
        amendments_block = {}

    # 2) Bounded live assembly, only if the leaf gave us nothing.
    if not amendments_block:
        amendments_block = _amendments_block_live_bounded()
        served_from = "live" if amendments_block else "unavailable"

    # The freshness contract must follow the SOURCE. Before this change the
    # route always assembled live, so "<= 1h" was true. A signed leaf is
    # written once a day, so serving one under a 1h contract would be a
    # false promise to every machine reader -- the contract is the thing
    # they trust. State the real bound per source, and let `served_from`
    # carry the exact leaf date so staleness is checkable, not inferred.
    if served_from and served_from.startswith("signed_leaf"):
        _freshness = "≤ 24h (daily signed leaf; see served_from for its date)"
    elif served_from == "live":
        _freshness = "≤ 1h (assembled live)"
    else:
        _freshness = "unavailable"

    env = _machine_envelope(
        {"amendments_block": amendments_block, "served_from": served_from},
        source_slug="amendments-endpoint",
        freshness_contract=_freshness,
    )

    # Charlie ruling 2026-11-18: a 200 with an empty block is a FALSE
    # ANSWER. A machine reader cannot tell "there are no amendments in
    # flight" from "we could not find out", and the second is an error.
    # 503 + Retry-After says exactly that, and no-store keeps a failure out
    # of every cache between us and the reader -- a cached empty block
    # would outlive the outage that produced it.
    if served_from == "unavailable":
        resp = _json_response(env, status=503)
        resp.headers["Retry-After"] = "60"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return _json_response(env)


_CURRENCY_HEX_CHARS = set("0123456789abcdefABCDEF")
_CURRENCY_ASCII_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "<>(){}[]|@#$%^&*?!"
)


def _is_valid_currency(s):
    """XRPL currency code: 3-char ASCII OR 40-char hex."""
    if not s:
        return False
    if len(s) == 3:
        return all(c in _CURRENCY_ASCII_CHARS for c in s)
    if len(s) == 40:
        return all(c in _CURRENCY_HEX_CHARS for c in s)
    return False


def _resolve_display_label_to_hex(label, issuer):
    """If `label` is a human display form (e.g. "RLUSD") for a verified
    token at `issuer`, return its canonical currency_hex. Otherwise None.
    Lets shareable URLs like /token/RLUSD/<issuer> redirect to the hex form."""
    if not label or not issuer:
        return None
    for entry in _load_token_names_dict().values():
        if entry.get("issuer") != issuer:
            continue
        if (entry.get("currency_display") or "").lower() == label.lower():
            return entry.get("currency_hex")
    return None


# ---------------------------------------------------------------------------
# /token/<cur>/<iss> concurrency guard (Charlie 2026-10-08).
# A crawler walking the RLUSD-impostor issuer long tail at 40+/min — every
# hit a cache miss costing ~5 Neon reads + live amm_info — pinned all 24
# gunicorn threads at 14:49 ET and Render's /healthz probe failed (same
# shape as the 08:26 incident). This caps in-flight /token renders PER
# WORKER PROCESS at TOKEN_RENDER_MAX_CONCURRENT (default 3 of 8 threads).
# The check is a non-blocking semaphore acquire: when full we answer 503 +
# Retry-After immediately — no queueing, nothing held across I/O, so the
# other 5 threads stay free for /healthz and the rest of the site.
# ---------------------------------------------------------------------------
TOKEN_RENDER_MAX_CONCURRENT = int(os.environ.get("TOKEN_RENDER_MAX_CONCURRENT", "3"))
TOKEN_RENDER_RETRY_AFTER_S = int(os.environ.get("TOKEN_RENDER_RETRY_AFTER_S", "5"))
_token_render_slots = threading.BoundedSemaphore(TOKEN_RENDER_MAX_CONCURRENT)
_token_render_rejects = {"n": 0}


def _token_render_busy_response():
    _token_render_rejects["n"] += 1
    resp = make_response(
        "Busy: too many token pages rendering right now. Retry in a few seconds.", 503)
    resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    resp.headers["Retry-After"] = str(TOKEN_RENDER_RETRY_AFTER_S)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/token/<currency>/<issuer>")
@limiter.limit("60 per minute")
def token_detail(currency, issuer):
    """Token detail view — drilldown from /tokens. Shows trade activity
    over time, AMM pools that hold this token, and links out to other
    explorers. Read-only artifacts only — no live RPC."""
    # Non-blocking: either we get a slot now or we 503 now. Never wait.
    if not _token_render_slots.acquire(blocking=False):
        return _token_render_busy_response()
    try:
        return _token_detail_render(currency, issuer)
    finally:
        _token_render_slots.release()


def _token_detail_render(currency, issuer):
    currency = (currency or "").strip()
    issuer = (issuer or "").strip()

    if not _is_xrpl_address(issuer):
        return render_template("404.html"), 404

    if not _is_valid_currency(currency):
        # Try resolving a human display label (e.g. "RLUSD") to its
        # canonical hex code so shareable URLs don't dead-end at 404.
        hex_match = _resolve_display_label_to_hex(currency, issuer)
        if hex_match:
            return redirect(
                url_for("token_detail", currency=hex_match, issuer=issuer),
                code=301,
            )
        # Render the branded 404 instead of a zero-filled token view.
        # The previous stub rendering echoed the raw `currency` / `issuer`
        # values into the page <title>, hero, and external explorer URLs —
        # so malformed (or attacker-supplied) input was visibly reflected.
        # Mirrors the /wallet/<address> handling.
        return render_template("404.html"), 404

    data = fetch_token_data_cached(currency, issuer)
    # Attach tier re-verify state so the template can surface a visible
    # "issuer's site no longer publishes its token file" note when a TOML
    # has been failing for ≥3 days (Charlie ruling 2026-09-23 17:44 ET).
    # NOT a demotion — the tier stays where the walker left it; this is
    # the honest fact readers see while the 14-day grace runs.
    reverify_state = None
    if db.pg_available():
        try:
            with db.pg_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT last_check_at, last_ok, last_fail_reason, "
                    "first_fail_at, last_fail_at, downgraded_at "
                    "FROM token_reverify_state "
                    "WHERE currency_hex = %s AND issuer = %s",
                    (currency, issuer),
                )
                r = cur.fetchone()
                if r:
                    days_failing = 0
                    if r[3] and not r[1]:  # first_fail_at + last_ok=False
                        from datetime import datetime, timezone
                        days_failing = (
                            datetime.now(timezone.utc) - r[3]
                        ).days
                    reverify_state = {
                        "last_check_at": r[0],
                        "last_ok": r[1],
                        "last_fail_reason": r[2],
                        "first_fail_at": r[3],
                        "last_fail_at": r[4],
                        "downgraded_at": r[5],
                        "days_failing": days_failing,
                        "show_toml_missing_note": (
                            not r[1] and days_failing >= 3
                            and r[5] is None
                        ),
                    }
        except Exception:
            reverify_state = None
    data["reverify_state"] = reverify_state
    return render_template("token.html", data=data)


@app.route("/cold-storage")
def cold_storage():
    """Cold-storage tracker — currently scoped to Ripple monthly-release escrows.

    2026-09-03: switched from live XRPL fetch (21 account_info + 19
    account_objects RPCs per page render, ~215/hr + ~52/hr walker_node_
    fallback churn to public Ripple servers) to DB-backed reads populated
    by two Mac-side walkers (cold_storage_walker + escrow_supply_walker)
    on 15-min cadence via LAN rippled. Route never touches XRPL live now.
    Staleness: `stale-cache` sourcing + disclosure banner if the oldest
    DB row is older than 45 min (3 missed walker cycles). escrow_snapshot
    (per-escrow browser + upcoming-releases calendar) was already DB-
    backed via escrow_snapshot.py — unchanged."""
    from cold_storage import fetch_cold_storage_from_db
    from escrow_supply import fetch_escrow_locked_from_db
    from sovereign_tunnel_client import (
        SOURCING_SOVEREIGN,
        worse_sourcing,
    )

    data = fetch_cold_storage_from_db()
    try:
        locked = fetch_escrow_locked_from_db()
    except Exception:
        locked = None
    try:
        from escrow_snapshot import fetch_escrow_snapshot_cached
        escrows = fetch_escrow_snapshot_cached()
    except Exception:
        escrows = None

    # Observed monthly release history (escrow_unlock_events, written by
    # scripts/escrow_unlock_walker.py from our own node). Best-effort and
    # deliberately NOT folded into page_sourcing: it is an append-only log of
    # observed transactions, not a live total, so an old row is still a true
    # fact about the month it belongs to and must not flip the whole page to
    # stale-cache. A failure here renders the section's empty state; it never
    # takes down the locked/liquid hero.
    try:
        from escrow_unlock_history import fetch_unlock_history_from_db
        unlocks = fetch_unlock_history_from_db()
    except Exception:
        app.logger.exception("escrow unlock history read failed")
        unlocks = None

    # Aggregate sourcing across the two cache-backed fetches. Any single
    # stale-cache taints the whole page per the disclosure symmetry rule
    # (banner + footer key off page_sourcing).
    page_sourcing = data.get("sourcing") or SOURCING_SOVEREIGN
    # 2026-12-31: `locked` only reaches the page as the {% elif %} fallback
    # behind escrows.headline (templates/cold_storage.html:323/:338/:361).
    # Folding its sourcing in unconditionally flagged the WHOLE page
    # stale-cache on a fetch the template never displayed: the singleton
    # escrow_supply_snapshot row has had no writer since
    # escrow_supply_walker was retired 2026-09-25 (row fetched_at
    # 2026-09-24 21:21:58Z, ~98 days stale), so it reported stale-cache on
    # every request while the hero rendered FRESH own-node data from
    # `escrows`. Two outside AI audits read the resulting banner as a live
    # walker outage. Mirror the template's precedence: the fallback may only
    # taint the disclosure when it is actually the rendered source.
    _locked_is_rendered = not (escrows and escrows.get("headline"))
    if _locked_is_rendered and locked and locked.get("sourcing"):
        page_sourcing = worse_sourcing(page_sourcing, locked["sourcing"])

    import cold_storage as cold_storage_module
    return render_template(
        "cold_storage.html",
        data=data,
        locked=locked,
        escrows=escrows,
        unlocks=unlocks,
        page_sourcing=page_sourcing,
        cache_ttl_seconds=cold_storage_module.CACHE_TTL,
    )


@app.route("/cold-storage/unlocks.json")
@limiter.limit(agent_tier_limit_rate)
def cold_storage_unlocks_json():
    """Machine twin of the /cold-storage monthly release history section.

    Same rows, same month buckets, same net arithmetic the page renders —
    both call escrow_unlock_history.build_history(), so the HTML and the JSON
    cannot disagree about what was released in a month.

    Signed with the same v0.9 receipt envelope as /check.json and the other
    .json twins. freshness_contract is 25h: the owning walker runs daily, so
    one hour of slack past a full day is the honest promise. Any tighter
    number would be a claim the cadence does not support.

    The payload reports `months_observed` and never pads the window to 12
    with zero-valued months. A month we have not observed is absent, which is
    not the same claim as a month with no releases.
    """
    try:
        from escrow_unlock_history import fetch_unlock_history_from_db
        history = fetch_unlock_history_from_db()
    except Exception:
        app.logger.exception("/cold-storage/unlocks.json read failed")
        history = {"months": [], "months_observed": 0, "tx_count": 0,
                   "has_data": False, "newest_month": None,
                   "oldest_month": None}
    env = _machine_envelope(
        {"escrow_unlock_history": history},
        source_slug="cold-storage-unlocks",
        freshness_contract="≤ 25h",
    )
    return _json_response(env)


@app.route("/price-data")
def price_data():
    """XRPL price-data explainer — XLS-47 PriceOracle amendment.

    Framed as "here is the one production feed on mainnet, decoded and
    dated," not as a directory. XRPLWin runs the full raw directory
    (linked in the template) — we curate for signal quality. Walker
    (oracle_walker.py) populates oracles_snapshot; oracle_snapshot.py
    is the 5-min TTL cached read layer used here. Never touches the
    XRPL node from this route."""
    try:
        from oracle_snapshot import fetch_oracle_snapshot_cached
        data = fetch_oracle_snapshot_cached()
    except Exception:
        data = None
    return render_template("price_data.html", data=data)


@app.route("/lending")
def lending():
    """XLS-66 native lending — pre-built for activation day. While the
    LendingProtocol + SingleAssetVault amendments are in voting, the page
    shows amendment status + plain-English explainer. Once both light up,
    the broker table switches to live LoanBroker/Vault data.

    Data path on activation: a background worker (lending_snapshot.py)
    writes lending_snapshot.json with enriched broker rows. We read that
    snapshot if it's recent enough; otherwise we fall back to the in-
    process cached fetcher (5min TTL) so the page never breaks even if
    the snapshot worker is dead."""
    from sovereign_tunnel_client import (
        SOURCING_SOVEREIGN,
        worse_sourcing,
    )
    status = fetch_lending_status_cached()
    data = None
    if status and status.get("activated"):
        data = load_lending_snapshot()
        if data is None:
            data = fetch_lending_data_cached()
    # Aggregate sourcing across both fetches — any fallback taints the
    # page per the disclosure symmetry rule (banner + footer key off this).
    page_sourcing = (status or {}).get("sourcing") or SOURCING_SOVEREIGN
    if data and data.get("sourcing"):
        page_sourcing = worse_sourcing(page_sourcing, data["sourcing"])
    return render_template(
        "lending.html",
        status=status,
        data=data,
        page_sourcing=page_sourcing,
        cache_ttl_seconds=LENDING_CACHE_TTL,
    )


# Tickers and names that obviously mark an issuance as test/demo. Conservative
# by design: a false-positive "test" badge on a real issuance is more harmful
# than a false-negative "prepared" badge on a sloppy test. Adjust when a real
# issuer collides with one of these patterns.
_MPT_TEST_TICKERS = {"TEST", "TMPT"}
_MPT_TEST_NAME_PREFIXES = ("test ", "test mpt")


def _normalize_outstanding(row):
    """Scale-aware outstanding amount used for sorting and "is this live".
    raw is a string of base units; asset_scale is the decimals. (None scale
    treated as 0 — same as the template's display logic.)"""
    raw = row.get("outstanding_amount") or 0
    try:
        raw = int(raw)
    except (TypeError, ValueError):
        return 0.0
    scale = row.get("asset_scale") or 0
    try:
        scale = int(scale)
    except (TypeError, ValueError):
        scale = 0
    if scale <= 0:
        return float(raw)
    return raw / (10 ** scale)


def _classify_mpt_status(row):
    """Three-state badge: live / prepared / test. The badge IS the editorial
    trust signal — readers shouldn't have to compute "real or staged" from
    a hex outstanding amount."""
    ticker = (row.get("ticker") or "").upper()
    name = (row.get("name") or "").strip().lower()
    if ticker in _MPT_TEST_TICKERS:
        return "test"
    if any(name.startswith(p) for p in _MPT_TEST_NAME_PREFIXES):
        return "test"
    if _normalize_outstanding(row) > 0:
        return "live"
    return "prepared"


def _normalize_holders(holders):
    """Return the v3 holders dict shape regardless of input. One-cycle
    compatibility shim: pre-worker snapshots had `holders` as int|None
    (positive-balance count, in practice always 0 due to a field-name bug);
    v3 snapshots have the full dict. After one hourly cycle confirms only
    v3 is on disk + in Postgres, the int/None branches can be deleted.

    Renderers (template + /api/mpts) only ever see this shape, so they
    don't need to know which schema produced the row."""
    if isinstance(holders, dict):
        return holders
    if isinstance(holders, int):
        return {
            "with_balance": holders,
            "authorized": None,
            "top": [],
            "walked_complete": True,
            "walked_at": None,
            "reason": "complete" if holders > 0 else "no_holders",
        }
    return {
        "with_balance": None,
        "authorized": None,
        "top": [],
        "walked_complete": False,
        "walked_at": None,
        "reason": "pending",
    }


def _suppressed_token_index():
    """{(currency_hex, issuer): entry} for SUPPRESSED entries only.

    _load_token_names_dict() drops them by design, which is correct for
    /tokens and labels.json but left wallet and /mpt/issuer unable to tell
    a suppressed name from an unexamined one."""
    out = {}
    try:
        with open(TOKEN_NAMES_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    for entry in raw.values():
        if isinstance(entry, dict) and entry.get("suppressed"):
            out[(entry.get("currency_hex"), entry.get("issuer"))] = entry
    return out


def _enrich_mpt_rows(data):
    """Take a raw snapshot dict and add per-row {status, normalized_outstanding,
    issuer_label, holders (normalized)} fields, then re-sort: live first (by
    outstanding desc), then prepared, then test. Mutates a shallow copy so
    callers see the original snapshot dict untouched."""
    if not data or not data.get("issuances"):
        return data
    rows = list(data.get("issuances") or [])
    labels = db.read_account_labels({r.get("issuer") for r in rows if r.get("issuer")})
    # Trust caveat for published MPT names (2026-11-12). The MPT registry
    # builds its rows from the ledger snapshot, which carries no tier, so
    # before this a published `domain_fallback` entry rendered identically
    # to an unexamined one on /mpt/*. Join each row to its token_names
    # entry here -- the one chokepoint /mpts, /mpt/<id> and
    # /mpt/issuer/<addr> all pass through -- so no MPT surface can forget
    # it. _load_token_names_dict() already excludes suppressed entries, so
    # a superseded duplicate stays bare.
    _tn_by_key = _load_token_names_dict()
    # Hoisted: this reads and parses token_names.json, so calling it per row
    # would re-parse the file for every issuance on the page.
    _sup_idx = _suppressed_token_index()

    status_count = {"live": 0, "prepared": 0, "test": 0}
    enriched = []
    for r in rows:
        copy = dict(r)
        copy["status"] = _classify_mpt_status(r)
        copy["normalized_outstanding"] = _normalize_outstanding(r)
        copy["holders"] = _normalize_holders(r.get("holders"))
        # Only set issuer_label from PG if the snapshot didn't already carry one.
        if not copy.get("issuer_name"):
            lbl = labels.get(copy.get("issuer"))
            if lbl and lbl.get("name"):
                copy["issuer_name"] = lbl["name"]
        # 2026-10-08 (Charlie, audit): trim a JS-template `undefined` artifact
        # from the DISPLAY name/ticker/issuer label. The raw on-chain value is
        # preserved in name_as_issued so the row can say so.
        for key in ("name", "ticker", "issuer_name"):
            cleaned, trimmed = strip_js_undefined(copy.get(key))
            if trimmed:
                copy[key + "_as_issued"] = copy.get(key)
                copy[key] = cleaned
        # A stale derived label like "MPT Issuer (Precious MPT - undefined)"
        # may still sit in account_labels; clean the inner artifact too.
        if copy.get("issuer_name") and "undefined" in str(copy["issuer_name"]).lower():
            import re as _re
            fixed = _re.sub(r"\s*[-\u2013\u2014]?\s*undefined(?=[)\s]|$)", "", str(copy["issuer_name"]), flags=_re.I).strip()
            if fixed != copy["issuer_name"]:
                copy["issuer_name_as_issued"] = copy["issuer_name"]
                copy["issuer_name"] = fixed or None
        # ONE attachment site for trust_label, pinned by
        # test_chokepoint_attaches_the_label: compute, then assign once.
        # _tn_by_key EXCLUDES suppressed entries, so this surface could not
        # see suppression at all and published 298 bare names. Rows here are
        # built from the LEDGER snapshot, so for a withheld entry the NAME
        # SLOT itself must be overridden -- a trailing tag still shows it.
        _label = token_label.label_for_issuance(
            copy.get("issuance_id"), copy.get("issuer"), _tn_by_key)
        _sup = _sup_idx.get((copy.get("issuance_id"), copy.get("issuer")))
        if _sup is not None and token_label.is_withheld(_sup):
            copy["name"] = token_label.WITHHELD_LABEL
            copy["ticker"] = None
            # Withholding the NAME while still printing the issuer's own
            # description, issuer_name, icon and website withholds nothing:
            # same author, same surface, same reader. Scrub them at the SAME
            # chokepoint that overrides the name, so the guarantee holds for
            # /mpts, /mpt/<id> and /mpt/issuer/<addr> by construction and a
            # future template cannot reintroduce the leak by reading a field
            # it finds populated.
            copy["_withheld_metadata_cleared"] = \
                token_label.scrub_withheld_metadata(copy)
            _label = None
        elif not _label:
            # Rule: no ledger-sourced name renders bare on this page.
            _label = token_label.LABEL_UNVERIFIED
        copy["trust_label"] = _label
        status_count[copy["status"]] += 1
        enriched.append(copy)

    status_rank = {"live": 0, "prepared": 1, "test": 2}
    enriched.sort(key=lambda r: (status_rank.get(r["status"], 3), -r["normalized_outstanding"]))

    out = dict(data)
    out["issuances"] = enriched
    out["by_status"] = status_count
    return out


@app.route("/mpts")
def mpts():
    """MPT registry — every MPTokenIssuance on the ledger, with XLS-89
    metadata decoded and classified (RWA / Stablecoin / Utility / Other).

    Source order: local snapshot file (Mac), Postgres mirror (Render).
    NEVER falls through to an in-process walk inside a request handler:
    a full ledger walk takes hours and would blow gunicorn's 60s timeout,
    surfacing as a Render "server failure" alert (2026-05-12 incident).
    When both snapshots are missing, we render a warming-up placeholder
    so the page stays responsive — the Mac mpt_snapshot worker will fill
    PG on its next run and the page becomes real on the next refresh.

    Set MPT_ALLOW_LIVE_FETCH=1 to opt back in to the synchronous walk
    (local dev only — never on Render).

    ?outstanding_min=N is a presentational threshold for the "Has supply"
    long-tail filter chip. Default 0 hides only never-minted MPTs; power
    users (researchers, journalists) bump it for a tighter view."""
    data = load_mpt_snapshot()
    if data is None:
        data = _cached_db_mpt_snapshot()
    if data is None and os.environ.get("MPT_ALLOW_LIVE_FETCH") == "1":
        data = fetch_mpt_data_cached()
    if data is None:
        data = {
            "ok": False,
            "warming": True,
            "issuances": [],
            "total": 0,
            "by_class": {"rwa": 0, "stablecoin": 0, "utility": 0, "other": 0},
            "by_status": {"live": 0, "prepared": 0, "test": 0},
        }
    else:
        data = _enrich_mpt_rows(data)

    # Long-tail filter threshold. Default 0 = hide rows with no circulating
    # supply (the 77% prepared-but-never-minted tail). Negative or junk
    # input falls back to 0.
    try:
        outstanding_min = max(0.0, float(request.args.get("outstanding_min") or 0))
    except (TypeError, ValueError):
        outstanding_min = 0.0

    rows = data.get("issuances") or []
    unnamed_total = sum(1 for r in rows if not r.get("name"))
    # Hide predicate matches the chip's stated meaning:
    #   min == 0  → "Has supply"     → hide rows where outstanding == 0
    #   min  > 0  → "Outstanding ≥ N" → hide rows where outstanding < N
    # The split avoids the off-by-one where "≥ 100" hides a row at exactly 100.
    def _below_supply_floor(r):
        n = r.get("normalized_outstanding") or 0
        return n <= 0 if outstanding_min == 0 else n < outstanding_min

    low_supply_total = sum(1 for r in rows if _below_supply_floor(r))
    # Combined = |unnamed ∪ low_supply|, not the sum (some rows fail both).
    # Computed once here so the template can't accidentally render an
    # additive count that doesn't match reality.
    combined_hidden_total = sum(
        1 for r in rows
        if (not r.get("name")) or _below_supply_floor(r)
    )

    # Compose the chip label server-side. Whole numbers render without a
    # trailing .0 ("Outstanding ≥ 100", not "Outstanding ≥ 100.0").
    if outstanding_min > 0:
        if outstanding_min == int(outstanding_min):
            threshold_str = str(int(outstanding_min))
        else:
            threshold_str = f"{outstanding_min:g}"
        supply_chip_label = f"{babel_gettext('Outstanding')} ≥ {threshold_str}"
    else:
        supply_chip_label = babel_gettext("Has supply")

    # Most-held live MPT for the lede sentence. Only rows with a completed
    # holder walk contribute — warming/partial rows would inflate the count.
    top_holder_count = max(
        (
            (r.get("holders") or {}).get("with_balance") or 0
            for r in rows
            if r.get("status") == "live"
            and (r.get("holders") or {}).get("reason") in ("complete", "no_holders")
        ),
        default=0,
    )

    # Page thesis is "holders as a leading indicator," so default sort is
    # holders desc. ?sort=outstanding preserves the supply-ranked view that
    # the helper-default produced (procurement/journalism scrapers may want it).
    sort_mode = (request.args.get("sort") or "holders").lower()
    if sort_mode == "holders":
        status_rank = {"live": 0, "prepared": 1, "test": 2}
        rows.sort(key=lambda r: (
            status_rank.get(r.get("status"), 3),
            -((r.get("holders") or {}).get("with_balance") or 0),
            -(r.get("normalized_outstanding") or 0),
        ))

    # Walker health for the staleness banner — surfaces silent failures
    # of the launchd mpt_snapshot walker (caught 2026-05-27: 11 of last 13
    # runs failed silently while /mpts kept rendering last-good as fresh).
    walker_health = db.read_walker_health("mpt_snapshot")

    return render_template(
        "mpts.html",
        data=data,
        outstanding_min=outstanding_min,
        unnamed_total=unnamed_total,
        low_supply_total=low_supply_total,
        combined_hidden_total=combined_hidden_total,
        supply_chip_label=supply_chip_label,
        top_holder_count=top_holder_count,
        sort_mode=sort_mode,
        walker_health=walker_health,
    )


@app.route("/api/mpts")
@limiter.limit("60 per minute")
def api_mpts():
    """Public JSON mirror of /mpts — same rows, same status badges, same
    sort. Procurement teams, journalists, and downstream tools will scrape
    this so they don't have to parse the HTML. Documented field names are
    stable; adding new fields is safe, renaming or removing is not."""
    data = load_mpt_snapshot()
    if data is None:
        data = _cached_db_mpt_snapshot()
    if data is None:
        return ({"ok": False, "warming": True, "issuances": [], "total": 0}, 503,
                {"Cache-Control": "no-store"})
    enriched = _enrich_mpt_rows(data)
    payload = {
        "ok": True,
        "total": enriched.get("total"),
        "by_class": enriched.get("by_class"),
        "by_status": enriched.get("by_status"),
        "snapshot_age_seconds": enriched.get("snapshot_age_seconds"),
        "issuances": [
            {
                "issuance_id": r.get("issuance_id"),
                "name": r.get("name"),
                "ticker": r.get("ticker"),
                "issuer": r.get("issuer"),
                "issuer_name": r.get("issuer_name"),
                "classification": r.get("classification"),
                "asset_subclass": r.get("asset_subclass"),
                "outstanding_amount": r.get("outstanding_amount"),
                "asset_scale": r.get("asset_scale"),
                "holders": r.get("holders"),
                "flags": r.get("flags"),
                "status": r.get("status"),
                "detail_url": f"/mpt/{r.get('issuance_id')}" if r.get("issuance_id") else None,
            }
            for r in (enriched.get("issuances") or [])
        ],
    }
    return payload


@app.route("/mpt/<issuance_id>")
def mpt_detail(issuance_id):
    """Per-MPT detail page. Minimal at launch: name, ticker, asset_class,
    status badge, issuer + curated label, outstanding amount, peer MPTs
    from the same issuer. Holders / supply-over-time / mint-burn velocity
    arrive once the holders worker and history table land.

    Test-shaped MPTs render with a noindex meta so we don't pollute the
    sitemap with junk pages. Real and prepared MPTs are fully indexable —
    they're the institutional discovery surface."""
    data = load_mpt_snapshot()
    if data is None:
        data = _cached_db_mpt_snapshot()
    if data is None:
        abort(503)

    enriched = _enrich_mpt_rows(data)
    rows = enriched.get("issuances") or []
    # Match case-insensitively because XRPL hex IDs are sometimes lowercased
    # in URLs even though the canonical form is uppercase.
    target_id = issuance_id.upper()
    mpt = next((r for r in rows if (r.get("issuance_id") or "").upper() == target_id), None)
    if mpt is None:
        abort(404)

    peer_issuer = mpt.get("issuer")
    peers = [r for r in rows
             if r.get("issuer") == peer_issuer
             and (r.get("issuance_id") or "").upper() != target_id]

    # Decode MPTokenIssuance flags here — Jinja doesn't have bitwise ops,
    # so the template only renders the resulting (label, on) list.
    # Bits per XLS-33 / MPTokenIssuance ledger entry definitions.
    flags = int(mpt.get("flags") or 0)
    flag_decoded = [
        ("Locked", bool(flags & 0x01)),
        ("Can be locked", bool(flags & 0x02)),
        ("Requires authorization", bool(flags & 0x04)),
        ("Can be escrowed", bool(flags & 0x08)),
        ("Can be traded", bool(flags & 0x10)),
        ("Transferable", bool(flags & 0x20)),
        ("Clawback enabled", bool(flags & 0x40)),
    ]

    # Concentration is derived from the v3 holders.top array. We compute it
    # here (not in the worker) because it's a detail-page-only metric and
    # avoids a schema bump. Denominator is OutstandingAmount — per XRPL
    # semantics that equals the sum of all non-issuer balances, so we don't
    # need to sum the (capped-at-20) top array ourselves.
    concentration = None
    holders = mpt.get("holders") or {}
    if holders.get("reason") == "complete":
        outstanding = int(mpt.get("outstanding_amount") or 0)
        top = holders.get("top") or []
        positive = [int(h.get("mpt_amount") or 0) for h in top]
        positive = [a for a in positive if a > 0]
        if outstanding > 0 and positive:
            concentration = {
                "top1_pct": round(positive[0] / outstanding * 100, 1),
            }
            if len(positive) >= 3:
                concentration["top3_pct"] = round(sum(positive[:3]) / outstanding * 100, 1)

    # Supply history sparkline. Reader is a single indexed lookup (no
    # joins, oldest-first). We materialize as dicts so the template doesn't
    # have to index into tuples, and cast Decimal to int up-front so SVG
    # path arithmetic never sees scientific notation downstream. Dates are
    # pre-formatted UTC strings (the rest of the app does the same — no
    # custom jinja filter).
    raw_history = db.read_mpt_supply_history(mpt.get("issuance_id") or "")
    history = []
    for (ts, outstanding, with_balance, top1, top3) in raw_history:
        if outstanding is None:
            continue
        history.append({
            "snapshot_ts": ts,
            "outstanding": int(outstanding),
            "with_balance": with_balance,
            "top1_share": top1,
            "top3_share": top3,
            "date_label": datetime.fromtimestamp(int(ts), tz=timezone.utc)
                .strftime("%Y-%m-%d %H:%M UTC"),
        })

    # Archive-depth label for the supply-trend heading chip. Bucketed by
    # magnitude so early-stage MPTs read "11h" rather than misleading "0.46d".
    # max(0, ...) guards against a reversed-history schema regression.
    archive_depth_seconds = 0
    archive_depth_label = None
    if len(history) >= 2:
        archive_depth_seconds = max(0, int(history[-1]["snapshot_ts"] - history[0]["snapshot_ts"]))
        h = archive_depth_seconds / 3600
        if h < 1:
            archive_depth_label = f"{max(int(archive_depth_seconds / 60), 1)}m"
        elif h < 48:
            archive_depth_label = f"{int(h)}h"
        else:
            archive_depth_label = f"{int(h / 24)}d"

    resp = make_response(render_template(
        "mpt_detail.html",
        mpt=mpt,
        peers=peers,
        peer_count=len(peers),
        flag_decoded=flag_decoded,
        concentration=concentration,
        history=history,
        archive_depth_seconds=archive_depth_seconds,
        archive_depth_label=archive_depth_label,
    ))
    # Force revalidation on Safari — prevents post-deploy stale HTML from
    # pinning after template fixes (2026-08-18 sparkline-diet incident).
    # ETag is snapshot-derived (id + written_at), not body-hashed — the nav
    # liveness chip injects a per-request epoch that would otherwise churn
    # every render and defeat revalidation.
    resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    resp.set_etag(f"{target_id}-{data.get('written_at') or 0}", weak=True)
    return resp.make_conditional(request)


@app.route("/mpt/issuer/<address>")
def mpt_issuer(address):
    """Per-issuer MPT roll-up: every MPT this r-address has minted, with
    aggregated supply/holders/concentration. Same data path as /mpts and
    /mpt/<id> (snapshot file → PG mirror), no extra RPC.

    Always renders the full shell — even for issuers with a single MPT or
    zero MPTs — so the surface is consistent regardless of issuer scale.
    A 404 only fires for syntactically invalid addresses; a valid address
    with no MPTs renders an "no MPTs issued" stub.

    Indexable when at least one live (non-test, non-prepared) issuance
    exists. Issuers with only test-shaped MPTs get noindex so test fixtures
    don't compete with real institutional pages in search."""
    if not _is_xrpl_address(address):
        abort(404)

    data = load_mpt_snapshot()
    if data is None:
        data = _cached_db_mpt_snapshot()
    if data is None:
        abort(503)

    enriched = _enrich_mpt_rows(data)
    all_rows = enriched.get("issuances") or []
    rows = [r for r in all_rows if r.get("issuer") == address]

    # Curated label takes priority; fall back to any per-MPT issuer_name
    # the metadata set; final fallback is the truncated hex (rendered in
    # the template). Matches the priority used by /mpts and /mpt/<id>.
    pg_label = db.read_account_label(address)
    header_label = None
    if pg_label and pg_label.get("name"):
        header_label = pg_label["name"]
        # 2026-10-08 (audit): a stale derived label can still carry the
        # issuer's JS "undefined" artifact — trim it for display here too.
        if "undefined" in header_label.lower():
            import re as _re
            header_label = _re.sub(r"\s*[-\u2013\u2014]?\s*undefined(?=[)\s]|$)", "",
                                   header_label, flags=_re.I).strip() or None
    else:
        for r in rows:
            if r.get("issuer_name"):
                header_label = r["issuer_name"]
                break

    # Hero stats. total_holders sums only rows whose walk completed cleanly
    # — a row with reason=incomplete has with_balance=None and can't be
    # summed honestly. We surface that gap via `holders_walk_clean_count`.
    total_holders = 0
    walks_clean = 0
    for r in rows:
        h = r.get("holders") or {}
        if h.get("reason") in ("complete", "no_holders") and h.get("with_balance") is not None:
            total_holders += int(h["with_balance"])
            walks_clean += 1

    # Combined outstanding only meaningful when all issuances share an
    # asset_scale. Mixed-scale issuers (e.g. one with scale=6, one with
    # scale=2) make a numeric sum lie about magnitude. In that case we
    # surface "mixed scales" instead of an arithmetic answer.
    scales = {int(r.get("asset_scale") or 0) for r in rows}
    if len(scales) <= 1 and rows:
        scale = next(iter(scales))
        combined_outstanding = sum(int(r.get("outstanding_amount") or 0) for r in rows)
        combined_display = (combined_outstanding / (10 ** scale)) if scale else combined_outstanding
        combined = {"value": combined_display, "scale": scale, "mixed": False}
    else:
        combined = {"value": None, "scale": None, "mixed": len(scales) > 1}

    # Classification + status breakdowns. Counter is fine but we sort by
    # count desc for a stable display order.
    from collections import Counter
    class_counts = Counter(r.get("classification") for r in rows)
    status_counts = Counter(r.get("status") for r in rows)
    class_breakdown = sorted(class_counts.items(), key=lambda kv: -kv[1])
    status_breakdown = sorted(status_counts.items(), key=lambda kv: -kv[1])

    # Indexability: any non-test row → indexable. "prepared" means real
    # on-ledger metadata with no holders yet (institutional staging, not
    # test fixture), so prepared issuers belong in the index. Only
    # all-test issuers + zero-MPT issuers are noindex'd.
    has_indexable = any(r.get("status") != "test" for r in rows)

    last_refresh_ts = (data.get("last_holders_refresh_at")
                       or data.get("written_at"))
    last_refresh_age_seconds = None
    if last_refresh_ts:
        last_refresh_age_seconds = max(0, int(time.time()) - int(last_refresh_ts))

    resp = make_response(render_template(
        "mpt_issuer.html",
        address=address,
        header_label=header_label,
        pg_label=pg_label,
        rows=rows,
        total_mpts=len(rows),
        total_holders=total_holders,
        walks_clean=walks_clean,
        combined=combined,
        class_breakdown=class_breakdown,
        status_breakdown=status_breakdown,
        has_indexable=has_indexable,
        last_refresh_ts=last_refresh_ts,
        last_refresh_age_seconds=last_refresh_age_seconds,
    ))
    # Force revalidation on Safari — prevents post-deploy stale HTML from
    # pinning after template fixes (2026-08-18 sparkline-diet incident).
    # ETag is snapshot-derived (address + last_refresh_ts), not body-hashed —
    # the nav liveness chip injects a per-request epoch that would otherwise
    # churn every render and defeat revalidation.
    resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    resp.set_etag(f"{address}-{last_refresh_ts or 0}", weak=True)
    return resp.make_conditional(request)


@app.route("/api/ledger-tip")
@limiter.limit("60 per minute")
def api_ledger_tip():
    """Lightweight JSON endpoint that the liveness chip in _nav.html polls
    every 30s. Same data the context_processor injects, but without a full
    page render."""
    p = fetch_pulse_cached()
    if not p or p.get("error"):
        return {"error": "unavailable"}, 503
    return {
        "ledger_index": p.get("ledger_index"),
        "last_close_age_seconds": max(0, p.get("last_close_age_seconds") or 0),
        "status": p.get("status"),
        "status_text": p.get("status_text"),
        "load_factor": p.get("load_factor"),
        "avg_close_seconds": p.get("avg_close_seconds"),
    }


_HEARTBEAT_ENDPOINT_STARTUP_TS = time.time()  # process-start marker — see grace-window logic below


@app.route("/api/heartbeat-age")
@limiter.limit("120 per minute")
def api_heartbeat_age():
    """Public liveness probe for the XRPL stream worker. Returns 200 only
    when the heartbeat row is fresh AND Postgres is reachable. Every
    failure mode (stale, missing, DB unreachable, env not set) returns 503
    so external monitors treat any break in the alarm chain as an outage —
    a silent 200 would mean we lost the ability to detect failure.

    Warm-up grace (2026-09-08 add, Charlie ruling — belt-and-suspenders
    with the BetterStack "2-of-3 must fail" config change): for the
    first WARMUP_SECONDS after this process started, config_error /
    db_error / no_heartbeat return 200 with status='warming_up' instead
    of 503. The hard 600s stale semantics stay unchanged — a legitimately
    stale stream will still page during warm-up. Purpose: absorb the
    ~60s Render container-swap window where BetterStack's probe can hit
    a fresh container before its first DB roundtrip finishes.

    Grace ONLY applies to the infrastructure-not-ready class (no DB,
    no heartbeat row yet, config missing) — not to stream_stale, which
    is always a real signal even if the process is fresh."""
    STALE_SECONDS = 600
    WARMUP_SECONDS = 60
    process_age = time.time() - _HEARTBEAT_ENDPOINT_STARTUP_TS
    warming = process_age < WARMUP_SECONDS
    headers = {"Cache-Control": "no-store"}

    if not db.pg_available():
        if warming:
            return ({"status": "warming_up",
                     "detail": "DATABASE_URL not yet available",
                     "process_age_seconds": round(process_age, 1)}, 200, headers)
        return ({"status": "config_error",
                 "detail": "DATABASE_URL not set"}, 503, headers)

    try:
        with db.pg_connect() as conn:
            with conn.cursor() as cur:
                # Host-tagged keys ('xrpl_stream:mac', future ':render') —
                # endpoint stays green if any worker is fresh.
                cur.execute(
                    "SELECT ts FROM worker_heartbeat "
                    "WHERE worker LIKE 'xrpl_stream%' "
                    "ORDER BY ts DESC LIMIT 1"
                )
                row = cur.fetchone()
    except Exception as e:
        if warming:
            return ({"status": "warming_up",
                     "detail": f"db_error:{type(e).__name__}",
                     "process_age_seconds": round(process_age, 1)}, 200, headers)
        return ({"status": "db_error",
                 "detail": type(e).__name__}, 503, headers)

    if not row:
        if warming:
            return ({"status": "warming_up",
                     "detail": "no_heartbeat_row_yet",
                     "process_age_seconds": round(process_age, 1)}, 200, headers)
        return ({"status": "no_heartbeat"}, 503, headers)

    age = int(time.time()) - int(row[0])
    if age < 0:
        age = 0
    if age > STALE_SECONDS:
        # Stream_stale is ALWAYS a real signal — even if we're still
        # warming, a real >600s gap means the writer is down. Do NOT
        # mask it under the grace window.
        return ({"status": "stale",
                 "age_seconds": age,
                 "threshold_seconds": STALE_SECONDS}, 503, headers)

    return ({"status": "ok",
             "age_seconds": age,
             "threshold_seconds": STALE_SECONDS}, 200, headers)


# Fields that are ONLY as good as the escrow census behind them. When the
# escrow half of xrp_supply_block is stale these are withheld from the JSON
# rather than served with a flag beside them.
#
# Charlie ruling 2026-11-28. The pages already withhold: the homepage
# constellation prints the word "paused" instead of the number, gated on the
# same escrow_stale check, and the ledger-wide pill line was pulled on
# 2026-11-13 because "a month-old figure sitting beside a 30-minute-old one
# reads as though both are current". /api/xrp-distribution was the one
# surface still publishing it: on 2026-11-28 it served escrowed_xrp from a
# row 45.3 days old, with escrow_stale:true beside it. Disclosure is not the
# same as not asserting it -- a consumer that reads the number and ignores
# the flag gets a month-and-a-half-old figure presented as current.
_ESCROW_DEPENDENT_FIELDS = (
    "escrowed_xrp",
    "escrowed_pct",
    "escrow_object_count",
    "escrow_account_count",
    # Superseded by escrow_live since 2026-11-13: these are the OLD Ripple
    # cohort headline, still carried in the payload from the same frozen row.
    "escrow_ripple_xrp",
    "escrow_ripple_object_count",
    # NOT in Charlie's list, added because the redaction is otherwise
    # cosmetic: wallets_xrp = max(0, total_xrp - (escrowed_xrp + amm_xrp)),
    # so publishing total, amm and wallets lets any consumer reconstruct the
    # withheld escrow figure exactly as total - amm - wallets. The wallets
    # number is ALSO wrong by however far the census has drifted in 45 days,
    # so serving it is a second assertion we cannot support. Revert these two
    # lines alone if the arithmetic leak is acceptable.
    "wallets_xrp",
    "wallets_pct",
)

# Kept even when stale, because they describe the staleness rather than
# assert a supply figure: the flag, the age, the as-of stamp, and the ledger
# the frozen read came from. A consumer needs these to understand WHY the
# numbers above are null.
_ESCROW_PROVENANCE_FIELDS = (
    "escrow_stale", "escrow_age_seconds", "escrow_as_of_utc",
    "escrow_ledger_index",
)


def _redact_stale_escrow(payload: dict) -> dict:
    """Null every escrow-dependent figure when the census is stale.

    Returns a NEW dict; never mutates the caller's payload, because the
    homepage builds its own view from the same function and must keep the
    values its template gates on.

    `escrow_live` is deliberately untouched: it comes from escrows_snapshot
    (escrow_walker, 30 min, our own node) and is the one escrow figure that
    is not stale. Nulling it would hide the good number along with the bad.
    """
    if not isinstance(payload, dict) or not payload.get("escrow_stale"):
        return payload
    out = dict(payload)
    for key in _ESCROW_DEPENDENT_FIELDS:
        if key in out:
            out[key] = None
    return out


@app.route("/api/xrp-distribution")
@limiter.limit("60 per minute")
def api_xrp_distribution():
    """Public JSON of the three XRP supply buckets (escrowed / AMM /
    circulating) with per-bucket age_seconds and is_stale flags.
    Currently has NO in-app UI consumer — the homepage reservoir
    gauge that consumed this was reverted (8c2d8b9 → HEAD) after a
    visual review. Endpoint retained deliberately: cheap (reads the
    same in-process caches the homepage already uses, no walker is
    triggered by a poll), well-scoped, and a natural fit for any
    future viz or third-party dashboard that wants a small honest
    supply-distribution feed. Delete if it's still unused after the
    next content pass."""
    try:
        ranked_full, _meta = _ranked_amm_snapshot()
    except Exception:
        ranked_full = []
    payload = _redact_stale_escrow(_build_xrp_distribution(ranked_full))
    return (payload, 200, {"Cache-Control": "no-store"})


@app.route("/api/xrp-price")
@limiter.limit("120 per minute")
def api_xrp_price():
    """Live XRP/USD price from the on-chain XRP/RLUSD AMM (xrplcluster.com).
    Single disclosed source — RLUSD only, not a median. 20s server cache."""
    p = fetch_xrp_price_cached()
    if p.get("error"):
        return {"error": p["error"]}, 503
    return (
        {
            "price": p["price"],
            "source": p["source"],
            "xrp_reserves": p.get("xrp_reserves"),
            "rlusd_reserves": p.get("rlusd_reserves"),
            "cached_age_seconds": p["cached_age_seconds"],
        },
        200,
        {"Cache-Control": "no-store"},
    )


@app.route("/api/xrp-usd")
@limiter.limit("60 per minute")
def api_xrp_usd():
    """USD-per-XRP, derived from the median of multiple XRP/stablecoin AMMs
    on the XRP Ledger itself. No external price APIs — the only source of
    truth is the ledger.

    Sources (each surfaces in `sources` so the methodology page and any
    consumer can audit which pools fed the median):
      • RLUSD (Ripple's USD stablecoin)
      • USD.GH (GateHub)
      • USD.Bitstamp (Bitstamp)
    Cached ~60s server-side."""
    from price_oracle import (xrp_usd, xrp_usd_sources, xrp_usd_fetched_at,
                              PRICE_TTL)
    rate = xrp_usd()
    # as_of FIRST-CLASS (2026-12-01). The endpoint previously published a
    # price with no timestamp at all, so no consumer could tell a 2-second
    # -old figure from a 59-second-old one -- or, during an outage, from one
    # that stopped moving entirely. A price without its own sample time is
    # an assertion with no expiry.
    #
    # This is the moment THIS worker last refreshed (int(time.time()) inside
    # xrp_usd()), not the ledger's own close time. Values are cached per
    # gunicorn worker, so two consecutive calls can legitimately differ by
    # up to ttl_seconds -- which is exactly why the field has to be here
    # rather than inferred from the response's Date header.
    fetched_at = xrp_usd_fetched_at()
    # Module-level names (line 18: from datetime import ... datetime, timezone).
    # `dt.` appears elsewhere in this file but only via LOCAL imports inside
    # those functions; there is no module-level `import datetime as dt`, so
    # using it here would raise NameError on the first request. ast.parse()
    # would not have caught that.
    as_of = (
        datetime.fromtimestamp(int(fetched_at), timezone.utc)
        .isoformat().replace("+00:00", "Z")
        if fetched_at else None
    )
    payload = {
        # NULL, not a stale number, when the check is failing closed. A
        # consumer that ignores `serving` still cannot read a price we are
        # declining to stand behind.
        "xrp_usd": round(rate, 6) if rate is not None else None,
        "serving": rate is not None,
        "as_of": as_of,
        "sources": [
            {"label": label, "xrp_usd": round(usd, 6)}
            for (label, usd) in xrp_usd_sources()
        ],
        "ttl_seconds": PRICE_TTL,
    }
    if rate is None:
        # 503 retained deliberately: existing consumers branch on the status
        # code, and a withheld price IS a service-unavailable condition. The
        # body now carries the full shape so they can also read WHY.
        payload["error"] = "no anchor pools resolved"
        return payload, 503
    return payload


@app.route("/api/pools/recent_events")
# 120/min, raised from 60 (Charlie, 2026-12-02). /pools polls this every 3s,
# so ONE open tab is 20 req/min. At 60 a visitor with three tabs -- or two
# people behind one office NAT or mobile CGNAT -- could collectively trip a
# limit none of them individually deserved, and the page then went silently
# dead because a 429 was swallowed. 120 leaves room for six concurrent tabs
# on a shared address.
#
# The key stays per client IP (_client_ip_key -> CF-Connecting-IP, which
# Cloudflare sets and a client cannot forge). NOTE the limiter is configured
# storage_uri="memory://", so the counter is PER GUNICORN WORKER, not shared:
# with 3 workers the real-world allowance is up to 3x this number if requests
# distribute evenly, but any single worker still refuses at 120. Moving to a
# shared store (Redis / Neon) is what would make this an exact global budget.
@limiter.limit("120 per minute")
def api_pools_recent_events():
    """Recent per-pool AMM activity (deposit/withdraw/swap), polled by the
    constellation on /pools to fire real comets at the matching star.

    Reads the worker-written amm_pool_events ring buffer in events.db. In
    production (no worker) this returns an empty list, so the constellation
    stays in standby — honest by construction."""
    try:
        seconds = int(request.args.get("seconds", "10"))
    except (TypeError, ValueError):
        seconds = 10
    seconds = max(1, min(seconds, 60))
    cutoff = int(time.time()) - seconds

    events = None

    # Prefer Postgres so /pools comets fire in prod where the worker is
    # remote; fall back to the local SQLite ring buffer otherwise.
    if db.pg_available():
        try:
            events = db.read_recent_amm_pool_events(seconds)
        except Exception:
            events = None

    if events is None and os.path.exists(EVENTS_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{EVENTS_DB_PATH}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT id, ts, amm_account, event_type, magnitude_xrp_drops "
                    "FROM amm_pool_events WHERE ts >= ? "
                    "ORDER BY id ASC LIMIT 200",
                    (cutoff,),
                ).fetchall()
                events = [
                    {"id": r[0], "ts": r[1], "amm_account": r[2],
                     "event_type": r[3], "magnitude_xrp_drops": r[4]}
                    for r in rows
                ]
            finally:
                conn.close()
        except sqlite3.OperationalError:
            events = []  # table not yet created
        except Exception:
            events = []

    if events is None:
        events = []

    return {"now": int(time.time()), "events": events}


@app.route("/api/whales/recent")
@limiter.limit("60 per minute")
def api_whales_recent():
    """Recent whale events as JSON. Polled by the homepage globe so each
    pulse is timed by a real on-ledger event (coordinates remain symbolic;
    see /methodology). Same source as the /whales feed and the mosaic card.

    Returns {"now": <unix>, "events": [...]} — empty list when the source
    is unavailable, so the consumer can fall silent rather than fake."""
    try:
        limit = int(request.args.get("limit", "10"))
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 50))

    events = _recent_whale_events(limit=limit)
    return (
        {"now": int(time.time()), "events": events},
        200,
        {"Cache-Control": "no-store"},
    )


@app.route("/api/whales/radar-stats")
@limiter.limit("120 per minute")
def api_whales_radar_stats():
    """Live 24h whale count and last whale amount for the /whales HUD.
    Polled every 60s by the client to keep the radar stats current."""
    radar_floor_drops = WHALE_XRP_THRESHOLD * 1_000_000
    stats = {"last_24h": 0, "last_amount_drops": None}
    if db.pg_available():
        try:
            stats = db.read_whale_radar_stats(radar_floor_drops)
        except Exception:
            pass
    last_drops = stats.get("last_amount_drops")
    if last_drops:
        xrp = last_drops / 1_000_000.0
        if xrp >= 1_000_000:
            last_label = f"{xrp / 1_000_000:.1f}M XRP"
        elif xrp >= 1_000:
            last_label = f"{xrp / 1_000:.0f}K XRP"
        else:
            last_label = f"{xrp:,.0f} XRP"
    else:
        last_label = None
    return (
        {"last_24h": stats["last_24h"], "last_label": last_label},
        200,
        {"Cache-Control": "no-store"},
    )


# ─────────────────────────────────────────────────────────────────────
# Phase 1b Coverage Register — internal-first surface.
#
# Charlie call at Gate 1: internal-first for one week of clean three-way
# diff before flipping to public /coverage. The register is the brand's
# boldest honesty claim; it should demonstrably not lie before it gets a
# public URL.
#
# Auth: HTTP Basic against INTERNAL_ADMIN_USER + INTERNAL_ADMIN_PASS.
# NOT a query-param secret — those leak into access logs, referrer
# headers, and pasted URLs, which is exactly the wrong look on the
# honesty page. When creds are unset OR wrong, return 404 (not 401) so
# the endpoint's existence isn't confirmed to unauthenticated pokes.
#
# Publishability: unknown-type samples show field NAMES only, never
# values. Memo/URI/Blob/Signature/TxnSignature explicitly excluded by
# name allowlist. Fails safe on novelty (unrecognized field name with
# unsafe-suffix pattern → blocked by name too).
# ─────────────────────────────────────────────────────────────────────

# Field names blocked from even name-level display for unknown-type
# rendering. Memos/URIs/Blobs can carry arbitrary user payload; even the
# field name is defensible to omit since the same content is available
# via public explorers if a genuine forensic need arises.
_UNKNOWN_TYPE_UNSAFE_FIELDS = frozenset({
    "Memos", "Memo", "URI", "Blob",
    "Signature", "TxnSignature", "Signers", "SigningPubKey",
})
_UNKNOWN_TYPE_UNSAFE_SUFFIXES = ("Memo", "URI", "Blob", "Signature", "Sig")


def _publishable_field_names(names):
    """Return the sanitized field-name list for an unknown-type sample.
    Blocks the explicit unsafe set and anything matching an unsafe
    suffix pattern (defense against a novel field name we haven't seen)."""
    safe = []
    for n in names or []:
        if n in _UNKNOWN_TYPE_UNSAFE_FIELDS:
            continue
        if any(n.endswith(suf) for suf in _UNKNOWN_TYPE_UNSAFE_SUFFIXES):
            continue
        safe.append(n)
    return sorted(safe)


def _internal_admin_ok():
    """HTTP Basic auth gate for /internal/*. Env-driven; when either var
    is unset the route acts as if it doesn't exist (returns 404 to the
    caller).

    Both hmac.compare_digest calls are evaluated unconditionally, then
    AND'd — Python's `and` short-circuits, so `check_user and check_pw`
    would run only ONE compare on wrong-user (fast) and TWO on
    valid-user+wrong-pass (slow), leaking username validity. Assigning
    both results first forces both calls every request.

    Note: hmac.compare_digest still leaks length via early exit on
    unequal-length inputs; mitigating that would require hashing both
    sides to a fixed width. For an env-configured credential shipped in
    Render's dashboard, treating the username length as semi-public is
    acceptable — the timing-parity fix here is what closes the
    actionable side-channel."""
    user = os.environ.get("INTERNAL_ADMIN_USER", "").strip()
    pw = os.environ.get("INTERNAL_ADMIN_PASS", "").strip()
    if not user or not pw:
        return False
    auth = request.authorization
    if not auth or not auth.username or not auth.password:
        return False
    user_ok = hmac.compare_digest(auth.username, user)
    pw_ok = hmac.compare_digest(auth.password, pw)
    return user_ok and pw_ok


@app.route("/coverage")
def coverage():
    """Coverage Register — three-way diff between the vocabulary the
    local rippled node advertises (Phase 0) and the types the live stream
    has actually observed (Phase 1a), cross-referenced against the
    curated coverage_labels and the walker_scope_declarations escrow-
    lesson inventory.

    Row states rendered:
      • defined-but-unseen — grey; awaiting first-ever XRPL sighting
      • seen-and-labeled — green; live count + last_seen + linked_page
      • seen-and-unlabeled — amber; curation debt (pressure to keep
        labels current)
      • seen-but-undefined — RED, persistent; the 1a SCREAM state
        finally gets its durable surface here
      • walker STALE — struck-through if walker_health.last_success_at
        is >2× cadence_seconds ago
      • walker UNDECLARED — RED; any walker in walker_health missing a
        walker_scope_declarations row (structural version of the escrow
        lesson: undeclared filter is undeclared coverage)

    Freshness: every row footprints its provenance chain and greys out
    when any hop is stale.

    Flipped public 2026-07-15 after 7d soak (all 5 evidence checks green).
    """
    state = db.read_coverage_register_state()
    if state is None:
        # Honest degrade — never claim awareness the sensors aren't
        # currently delivering.
        return render_template(
            "coverage_register.html",
            state=None,
            unavailable_reason=(
                "Postgres unreachable or Phase 0 singleton missing. "
                "Register cannot be computed. Check "
                "ledger_definitions_walker health first."
            ),
        )

    # Compose the render packet. Row-level provenance so the template
    # doesn't have to compute freshness inline.
    now = int(time.time())

    def _stale_for(walker_name):
        wh = state["walker_health"].get(walker_name)
        if wh is None:
            return {"stale": True, "reason": "no walker_health row",
                    "undeclared": walker_name not in state["walker_scopes"]}
        return {
            "stale": wh["is_stale"],
            "reason": None if not wh["is_stale"] else "past 2× cadence",
            "undeclared": wh["undeclared"],
        }

    # Enrich unknown-type rows (SCREAM state) with sanitized field-name
    # samples pulled from the seen_entry / seen_tx rows. First revision:
    # no per-object sample payload yet — Phase 1a doesn't archive
    # examples. When it does (backlog), the same _publishable_field_names
    # rule applies here.
    return render_template(
        "coverage_register.html",
        state=state,
        now=now,
        stale_for=_stale_for,
        publishable_field_names=_publishable_field_names,
        unavailable_reason=None,
    )


@app.route("/internal/coverage")
def internal_coverage_redirect():
    """Legacy internal path — kept as a 302 to preserve link continuity
    for anyone still pointing at the pre-flip URL."""
    return redirect(url_for("coverage"), code=302)


@app.route("/healthz")
@limiter.limit("120 per minute")
def healthz():
    """Render routing probe — PG-reachability only.

    Fires every 10s via render.yaml healthCheckPath. Returns 503 iff we
    cannot reach Postgres, since without PG the app cannot serve any
    dynamic page. Deliberately does NOT check walker freshness / stream
    liveness / mirror liveness: those are data-quality signals for
    /api/health and BetterStack, not routing signals. The 2026-08-07
    outage (project_healthz_outage_2026-08-07.md) proved that gating
    routing on walker liveness lets one Mac walker's silence take the
    whole public site down — the wrong tradeoff for users.

    Rate-limit: 120/min per client IP. Render's probe fires at 6/min
    (comfortable headroom) and comes from an internal source distinct
    from public CF-Connecting-IP buckets. Public curl-loop abusers get
    their own bucket and hit the limit at 2/sec sustained — probe stays
    green while attack surface shrinks."""
    try:
        db.ping()
        # geoip: informational only — never changes the routing verdict.
        # Makes a disabled state-level lookup visible (2026-09-26: MaxMind
        # daily download limit left region_code NULL for 5 h unseen).
        try:
            g = geoip_state.status()
            geo = {"available": g.get("available"), "source": g.get("source"),
                   "file_age_s": g.get("file_age_s"), "last_error": g.get("last_error")}
        except Exception:  # noqa: BLE001
            geo = {"available": None}
        return {"status": "ok", "db": "reachable", "geoip": geo, "commit": _GIT_COMMIT}, 200
    except Exception as e:
        return {"status": "unhealthy", "db": "unreachable", "error": str(e)[:120], "commit": _GIT_COMMIT}, 503


@app.route("/api/health")
def api_health():
    """Rich degrade JSON — per-check freshness booleans + 503 on degrade.

    External monitors (BetterStack, uptime checkers) should poll THIS,
    not /healthz. Returns 503 when any of scan/stream/mirror is stale,
    matching the pre-2026-08-07 /healthz semantics — but on this
    endpoint the 503 is a data-freshness signal, not a routing signal."""
    state = _health_degrade_state()
    body = {
        "status": state["overall"],
        "checks": {
            "scan": state["scan_alive"],
            "stream": state["stream_alive"],
            "mirror": state["mirror_alive"],
        },
    }
    return body, state["status_code"]


@app.route("/robots.txt")
@limiter.limit(agent_tier_limit_rate)
def robots_txt():
    """Tell crawlers what's indexable. Allow the public surface, exclude
    operational endpoints and the unbounded detail-page space (every
    valid wallet address would otherwise be a crawlable URL).

    /mpt/<id> is allow-listed: the universe of MPT issuance IDs is finite
    and curated, and indexing them is the point — issuers Google their
    own MPT name and find themselves here."""
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Allow: /mpt/\n"
        "Allow: /coverage\n"
        # /token/<cur>/<iss> unblocked 2026-09-06 per Charlie's NEW-1
        # ruling — the naming fix (ticker-collision + hex-decode + junk
        # fallback) means every crawlable token detail page now shows a
        # human-readable name and calls out ticker collisions, so an
        # imposter USDT can't hide behind a bare "5553445400…" in
        # search-engine results any more. Universe is finite and
        # curated (issuer set = distinct issuers in token_volume), same
        # justification as /mpt/.
        "Allow: /token/\n"
        "Disallow: /healthz\n"
        "Disallow: /api/\n"
        "Disallow: /lookup\n"
        "Disallow: /v2\n"
        "Disallow: /wallet/\n"
        # Steer machine clients to the JSON twin (2026-12-08). The Dec 2-4
        # fetcher took 20,306 human pageviews on the HTML /check while making
        # 4 external /check.json calls -- it scraped HTML because nothing
        # advertised the endpoint. robots.txt has no standard "alternate"
        # directive, so this is a comment: crawlers ignore it, and the humans
        # and agent authors who read robots.txt are exactly the audience.
        # The machine-readable form is the Link header on /check and the
        # llms.txt line.
        "\n# Machine clients: prefer the JSON twin for address/token lookups\n"
        f"# {SITE_URL}/check.json?q=<address|token|url> "
        "(same signals, no HTML, signed receipt)\n"
        f"\nSitemap: {SITE_URL}/sitemap.xml\n"
    )
    return Response(body, mimetype="text/plain")


@app.route("/.well-known/security.txt")
@limiter.limit(agent_tier_limit_rate)
def security_txt():
    body = (
        "Contact: mailto:contact@xrpldashboard.com\n"
        "Expires: 2027-05-12T00:00:00.000Z\n"
        "Preferred-Languages: en\n"
        f"Canonical: {SITE_URL}/.well-known/security.txt\n"
    )
    return Response(body, mimetype="text/plain")


# Machine-readable site directory for AI crawlers and agents, following
# the llmstxt.org convention (markdown, root-served). Title-is-contract
# with extra teeth: every URL listed here is a promise the file is
# executed literally by a machine reader. If a route is renamed or
# removed, this string moves in the same commit. Freshness stamp is
# interpolated from LAST_VERIFIED_AGENT_TIER_METHODOLOGY — one constant
# feeds three surfaces (llms.txt, agents.json, /methodology "For AI
# agents"). Bump the constant, all three refresh.
_LLMS_TXT = f"""# xrpldashboard

> Public read-only data for the XRP Ledger. Sourcing varies per surface, disclosed per page: (a) own-node — walkers on our infrastructure query our own xrpld node (LAN) and write DB rows the site reads (e.g. `/pools`, `/cold-storage`, `/whales` stream, the anchored metrics in the daily signed snapshot). (b) sovereign-tunnel — Render web app queries our own xrpld node via the CF-Access-authenticated tunnel `rpc.xrpldashboard.com` (currently wired for `/check`, `/lending`, `/mpts` cache lookups). (c) public-RPC — Render web app queries public XRPL infrastructure (`s1.ripple.com`, `s2.ripple.com`, `xrplcluster.com`) for the surfaces where the tunnel is not yet wired (`/amendments`, `/wallet` blurb, `/rlusd` XRPL side, `/api/xrp-price`, nav liveness chip). Browser-side live streams on `/tokens`, `/whales`, `/pools`, and `/wallet` connect to our own-node WSS relay at `wss://wss.xrpldashboard.com` (Lenovo → cloudflared tunnel → `ws://127.0.0.1:6011` → local rippled ledger stream). Live-feed sovereignty flipped 2026-09-22. `wss://xrplcluster.com` remains as a fallback only; any browser-side fallback event pings `/api/walker-node-fallback` and logs into the same `walker_node_fallback` table the server-side walkers use. (d) public-Ethereum — Alchemy or 1rpc.io for `/rlusd` Ethereum-side supply (we do not run our own Ethereum node). Every page carries a disclosure line naming which of (a)-(d) it uses; the anchored metrics in the daily signed snapshot are strictly (a). No third-party analytics APIs feed any metric — price, volume, TVL, balances are all computed from on-chain state. Free for humans and identified crawlers.

Independent project — not affiliated with Ripple, the XRP Ledger Foundation, any exchange, or with xrpdashboard.com (note: missing 'L' — that's a separate XRP portfolio product).

Catalogued claims are listed in [CLAIMS.yaml](https://github.com/Enkryptedx/xrpldashboard/blob/main/CLAIMS.yaml) (Layer 4 of the four-layer truth audit — see [/methodology]({SITE_URL}/methodology) and [docs/TRUTH_AUDIT_DESIGN.md](https://github.com/Enkryptedx/xrpldashboard/blob/main/docs/TRUTH_AUDIT_DESIGN.md)). Each claim carries a permanent URI at [/claims/xrpl.<domain>.<series>]({SITE_URL}/claims) with a traffic-light sovereignty tier (green = own infrastructure / signable, yellow = public XRPL RPC or unverified, red = third-party derived). Machine-readable index: [{SITE_URL}/claims/index.json]({SITE_URL}/claims/index.json). Signed integrity snapshots are published daily.

## Data pages
- [/rlusd]({SITE_URL}/rlusd): RLUSD supply history — cross-chain supply, mint/burn events (XRPL + Ethereum), computed live from both ledgers.
- [/whales]({SITE_URL}/whales): XRPL whale transfers live — every XRP payment above 100,000 XRP, streamed as it validates.
- [/rwa]({SITE_URL}/rwa): real-world-asset tokens on XRPL with issuer attestation.
- [/tokens]({SITE_URL}/tokens): verified XRPL token supply — full token registry with domain-attested labels and on-ledger activity.
- [/mpts]({SITE_URL}/mpts): MPT (Multi-Purpose Token) registry and issuer roll-ups.
- [/nfts]({SITE_URL}/nfts): XLS-20 NFT activity on XRPL — mints, burns, offers, and sales, with per-source labels (live: own node; historical backfill: Ripple's public Clio archive, disclosed and free-tier only under SELLABLE_REQUIRES_SOVEREIGN_SOURCE).
- [/pools]({SITE_URL}/pools): AMM pools ranked by TVL and volume.
- [/amendments]({SITE_URL}/amendments): current XRPL amendment status — enabled, voting, and vetoed amendments with validator support tallies.
- [/amendments/YYYY-MM-DD]({SITE_URL}/amendments/2026-09-25): dated, signed record of that day's amendment tallies (the leaf's amendments_block, since 2026-09-24) with leaf hash, chain root, Ed25519 signature and verifier verdict; majority events and roll-call counts for the day shown but labeled not inside the leaf. Machine twin at `/amendments/YYYY-MM-DD.json`. Cite this instead of the live page.
- [/analytics]({SITE_URL}/analytics): first-party page-view analytics, bot-filtered.
- [/coverage]({SITE_URL}/coverage): what this site covers versus the XRPL's canonical object-type inventory.
- [/lending]({SITE_URL}/lending): LendingProtocol amendment status.
- [/regulation]({SITE_URL}/regulation): plain-English CLARITY Act (H.R. 3633) status tracker.
- [/observatory]({SITE_URL}/observatory): AI Web Observatory — one-week-delayed weekly view of machine traffic by crawler and page family. Public narrative on how AI answer engines and search crawlers use this site. No human visitor data appears here.
- [/check]({SITE_URL}/check): typed triage for XRPL addresses, tokens, URLs, and pasted messages. Address/token inputs return OFAC SDN + identity + on-chain signals; URL inputs return domain-age + earliest-SSL-cert; message inputs extract and triage every subject inside. Facts-not-verdicts — every signal carries source + timestamp. **Machine clients should use the JSON twin [`{SITE_URL}/check.json?q=<address|token|url>`]({SITE_URL}/check.json) instead of scraping the HTML page** — identical signals, no markup to parse, and it returns a signed `proof.check_v09_signature` receipt. The HTML page advertises it as `Link: </check.json>; rel="alternate"; type="application/json"`.
- [/cold-storage]({SITE_URL}/cold-storage): known cold-wallet balances.

## How this is computed
- [/methodology]({SITE_URL}/methodology): per-surface freshness contracts, cache TTLs, data sources, known limitations. See especially the "For AI agents" section.
- [/glossary]({SITE_URL}/glossary): plain-English definitions for XRPL terms and xrpldashboard methodology concepts (AMM, amendment, trust line, signed snapshot, sovereignty tier, and more).
- [/thisweek]({SITE_URL}/thisweek): weekly Sunday post pairing the loudest XRP news with the on-chain reality — each item linked to the on-site page that shows it. RSS at [{SITE_URL}/thisweek.xml]({SITE_URL}/thisweek.xml); JSON twin per edition at `/thisweek/YYYY-MM-DD.json`.
- [/changes]({SITE_URL}/changes): daily machine-written XRPL changelog — one line per change, ledger-anchored, prove-URL-carrying. Sourced from signed_snapshot day-over-day deltas + UNL churn + registry snapshots. Humans write /thisweek; the machine writes /changes. RSS/Atom at [{SITE_URL}/changes.xml]({SITE_URL}/changes.xml); JSON twin per date at `/changes/YYYY-MM-DD.json`. Not covered: off-chain events, price movements, whale movements (v2).
- [/registry/taxonomy]({SITE_URL}/registry/taxonomy): the vocabulary the XRPL Token Registry uses — 12 real categories + 2 review-status values + 2 mechanical flags. Anchored via `registry_state` in the daily signed snapshot.
- [/about]({SITE_URL}/about): mission, funding, principles.
- [/health]({SITE_URL}/health): live infrastructure status endpoint.
- [/terms]({SITE_URL}/terms): terms of use.
- [/privacy]({SITE_URL}/privacy): privacy policy.

## Integrity and verification
- Signed snapshot chain: [{SITE_URL}/.well-known/snapshots/chain.json]({SITE_URL}/.well-known/snapshots/chain.json) — daily Ed25519-signed database snapshots, chain-linked.
- Snapshot public key: [{SITE_URL}/.well-known/snapshots/pubkey.pem]({SITE_URL}/.well-known/snapshots/pubkey.pem) — pin this for verification. Machine-friendly JSON equivalent (hex + base64 fields, same fingerprint) at [{SITE_URL}/.well-known/snapshots/pubkey.json]({SITE_URL}/.well-known/snapshots/pubkey.json) — added 2026-09-05 for clients that choke on `application/x-pem-file`.
- Verified-tokens manifest: [{SITE_URL}/.well-known/verified-tokens.json]({SITE_URL}/.well-known/verified-tokens.json) — hourly Ed25519-signed list of every (ticker, currency_hex, canonical_issuer) pair with a curator-confirmed provenance claim on XRPL. Signed with the SEPARATE receipt key at [{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem]({SITE_URL}/.well-known/snapshots/receipt_pubkey.pem) (fingerprint A4:0F:B1:0A:9D:33:64:03), domain-separator `xrpldashboard/receipt/v1`, envelope schema `xrpldashboard/verified-tokens/v1`. Each row carries `tier` (verified / self-described / labeled / bare / unknown / meme_name / informational / umbrella) resolved live from the site registry — matches what the site displays. Verify recipe: canonical_hash = sha256(canonical_json(envelope minus `signature` and `canonical_hash_hex`)); check Ed25519(signature.signature_ed25519_hex, DOMAIN_SEP + 0x00 + bytes.fromhex(canonical_hash)).
- Machine-readable anchor index: [{SITE_URL}/.well-known/anchors.json]({SITE_URL}/.well-known/anchors.json) — every anchor tx with tx hash, ledger index, close time, chain_root, memo, explorer URLs, and a chain.json cross-check (`roots_match: true|false`). Added 2026-09-05.
- On-ledger anchor of the snapshot chain (since 2026-08-07): each daily `chain_root` is additionally committed inside an XRPL Payment memo from anchor account `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` to ops account `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`. First anchor tx: `01D0BB9D230955F43DB35703E2EB7F5DFA43CEB69CCBBF57FBC8F17407E50DF8` at ledger 106140698 (2026-08-07 21:49:32 UTC). Cadence is weekly, manual today; language upgrades when automation lands. Memo format v1 (namespace-in-MemoData) and verifier rules (including the `.strip()` rule for wallet-appended newlines) documented at [{SITE_URL}/methodology#signed-snapshots-xrpl-anchor]({SITE_URL}/methodology#signed-snapshots-xrpl-anchor).
- Public claims manifest: [{SITE_URL}/claims]({SITE_URL}/claims) — catalogued claims have a permanent URI + traffic-light sovereignty tier; content-negotiated JSON via `Accept: application/json` or `.json` suffix on the URI.
- Copy-pasteable client snippets (curl, Python, JavaScript for fetching a claim envelope + a Python end-to-end verifier for the daily signed snapshots): [{SITE_URL}/claims#use-this-data]({SITE_URL}/claims#use-this-data). Every snippet on that page was executed against live prod before shipping.
- Security contact: [{SITE_URL}/.well-known/security.txt]({SITE_URL}/.well-known/security.txt).
- Source code: [github.com/Enkryptedx/xrpldashboard](https://github.com/Enkryptedx/xrpldashboard) (MIT-licensed Flask app).

## For agent authors
- Agent identification, rate limits, and preferred crawl behavior: [{SITE_URL}/.well-known/agents.json]({SITE_URL}/.well-known/agents.json).
- OpenAPI spec (machine-readable index of the LIVE free surface + envelope schema + MCP tool inventory): [{SITE_URL}/openapi.json]({SITE_URL}/openapi.json). Swagger UI: [{SITE_URL}/docs]({SITE_URL}/docs).
- Freshness contract for this file and the agent-tier surfaces (llms.txt, agents.json, openapi.json, /methodology#for-ai-agents): last verified {LAST_VERIFIED_AGENT_TIER_METHODOLOGY}. Bumped whenever the agent-tier surface changes.
- MCP server (public beta, no end date set): `https://mcp.xrpldashboard.com/mcp` — streamable-http transport, MCP protocol version 2025-06-18, no auth. Backed by our own xrpld node on the Lenovo box; source at `mcp_server.py` + `mcp_tools_*.py` in the repo. Tool inventory is machine-readable at `info.x-mcp-tools` in the OpenAPI spec above. Session rate limit: 600 tool calls/hour/session, enforced live (see `mcp_session_rate_limit.py`; 429 with Retry-After on breach). No payment rails; free for identified agents at reasonable volume.
- Connect an MCP client in 60 seconds — copy-paste config for Claude Desktop or the mcp-remote bridge, plus three sample prompts (primitive / aggregation / verify-signed-snapshot): [{SITE_URL}/connect#connect-in-60-seconds]({SITE_URL}/connect#connect-in-60-seconds). Dogfooded against the public URL on 2026-08-05 before publishing.
- Every response from the MCP server is wrapped in a proof-annotation envelope. Shape: `{{data, proof:{{source, as_of, freshness_contract, methodology_url, claims_ref?, cross_check_status, honest_partial, scope_note?}}, server:{{name, version, public_key_fingerprint, docs}}}}` — verify locally against the signed snapshot chain rather than trusting the score. Full JSON schema at `#/components/schemas/ProofAnnotationEnvelope` in the OpenAPI spec.
- Read-only HTTP API — live surface today: [{SITE_URL}/check.json]({SITE_URL}/check.json) (typed triage for XRPL addresses, tokens, URLs, and pasted messages). Accepts GET with `?q=<subject>` for one-shot triage and POST with `Content-Type: application/json` `{{"q": "<subject or full pasted message>"}}` for longer messages that extract multiple subjects. Signature envelope: v0.9 per-verdict Ed25519 signing is LIVE as of 2026-09-22 — every response carries `proof.check_v09_signature` with `sig_status`, `canonical_hash_sha256`, `sig_ed25519`, `domain_separator = "xrpldashboard/receipt/v1"`, `signed_at_utc`, and `signer` fingerprint. Verify recipe matches the verified-tokens manifest: canonical_hash over sorted-keys-no-whitespace JSON of the `data` object; Ed25519 over `domain_separator + 0x00 + bytes.fromhex(canonical_hash)` against the receipt pubkey at [{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem]({SITE_URL}/.well-known/snapshots/receipt_pubkey.pem) (fingerprint A4:0F:B1:0A:9D:33:64:03). Per-capability `source_label` + `checked_at_utc` fields are still present for field-level provenance.
- Read-only HTTP API — API breadth (2026-09-23): [{SITE_URL}/tokens.json]({SITE_URL}/tokens.json), [{SITE_URL}/whales.json]({SITE_URL}/whales.json), [{SITE_URL}/pools.json]({SITE_URL}/pools.json), [{SITE_URL}/amendments.json]({SITE_URL}/amendments.json). Each carries the same v0.9 signed envelope as `/check.json` — `data` payload plus `proof.check_v09_signature` (Ed25519 sig, canonical_hash, domain_separator `xrpldashboard/receipt/v1`, signer fingerprint `A4:0F:B1:0A:9D:33:64:03`, signed_at_utc). Verify recipe identical to `/check.json` and the verified-tokens manifest. Rate-tiered via the agent-tier callable. Priced in `pricing_catalog` at planned:true, currently `mode=off` (nothing charges).
- Directory listings for this MCP server (same endpoint + tool inventory as above; the directories are discovery aids, not different endpoints):
  - Anthropic MCP Registry: [registry.modelcontextprotocol.io/v0/servers?search=xrpldashboard](https://registry.modelcontextprotocol.io/v0/servers?search=xrpldashboard) — server id `com.xrpldashboard/xrpldashboard-mcp`, DNS-verified namespace, listed 2026-08-05.
  - Smithery: [smithery.ai/servers/xrpldashboard/xrpldashboard](https://smithery.ai/servers/xrpldashboard/xrpldashboard) — Smithery gateway URL `https://xrpldashboard--xrpldashboard.run.tools`, listed 2026-08-05.
"""


@app.route("/llms.txt")
@limiter.limit(agent_tier_limit_rate)
def llms_txt():
    """Machine-readable site directory for AI crawlers and agents,
    following the llmstxt.org convention. Every URL listed resolves to
    a live public surface — this is a title-is-contract file with extra
    teeth (first artifact written primarily for machine readers)."""
    resp = Response(_LLMS_TXT, mimetype="text/plain")
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


# Agent-discovery manifest (Wildcard-AI flavor). Served at the
# .well-known standard path. Declares site identity, rate limits,
# trust surfaces, and the proof-annotation envelope agents should
# expect. Status block is deliberately honest — each boolean flips
# to true only after the corresponding surface actually responds:
# openapi_ready=True (spec live at /openapi.json); mcp_ready=True
# (public daemon live at mcp.xrpldashboard.com/mcp since 2026-08-05,
# streamable HTTP protocol 2025-06-18, 15 read-only tools, no auth);
# flows_ready stays False until Wildcard-AI flows land. See
# docs/AGENT_TIER_DESIGN.md.
_AGENTS_JSON = {
    "name": "xrpldashboard",
    "description": (
        "Public read-only data for the XRP Ledger. Ledger-state data is read "
        "from our own xrpld node first (LAN for walkers, CF-Access tunnel "
        "for the web app); public XRPL RPC (s1/s2/xrplcluster) is a labeled "
        "fallback that flips the response's sourcing field and the page's "
        "disclosure banner when used. Public Ethereum RPC for the RLUSD "
        "Ethereum-side. Every response is proof-annotated with source, "
        "freshness stamp, and CLAIMS reference (MCP: full envelope; HTTP "
        "/check.json: per-capability source_label + checked_at_utc, full "
        "envelope migration in progress). Free for humans and identified "
        "agents at v1."
    ),
    # Source-disclosure block (Charlie ruling 2026-09-25: sourcing labeling
    # is data labeling, machine-readable here as on every human page).
    "data_sourcing": {
        "rule": (
            "own xrpld node first; public XRPL servers are a labeled "
            "fallback; any surface that used one says so"
        ),
        "classes": {
            "own-node": (
                "walkers on our infrastructure read our own xrpld node over "
                "LAN and write the rows the site serves (anchored signed-snapshot "
                "metrics, /pools, /cold-storage, /credentials, "
                "/sidechain, /nfts live path, /whales stream)"
            ),
            "sovereign-tunnel": (
                "the web app reads our own xrpld node through the CF-Access "
                "tunnel rpc.xrpldashboard.com (/check, /wallet, /lending, "
                "/amendments, /tokens, /mpts cache lookups, nav liveness chip)"
            ),
            "public-fallback": (
                "s1.ripple.com / s2.ripple.com / xrplcluster.com, used only when "
                "our node is unreachable; sourcing='fallback-public-rpc' in machine "
                "responses, disclosure banner on the page, one walker_node_fallback "
                "row per walker run"
            ),
            "third-party-history": (
                "Ripple's public Clio archive for NFT history before our node's "
                "window (2026-04-01 onward); labeled third-party at point of use"
            ),
            "public-ethereum": "Alchemy / 1rpc.io for /rlusd Ethereum-side supply",
        },
        "live_browser_streams": (
            "whales/tokens/pools/wallet subscribe to our own-node relay "
            "wss://wss.xrpldashboard.com (server-filtered named feeds: "
            "whale_transactions, token_top100_transactions + amm_transactions, "
            "amm_transactions, wallet_transactions); public wss://xrplcluster.com "
            "is fallback only — a page moves to it after repeated relay "
            "connections fail to prove live, and every such move is logged in "
            "walker_node_fallback"
        ),
        "sourcing_field_values": ["sovereign", "fallback-public-rpc", "stale-cache",
                                  "public-no-tunnel-configured"],
        "audit": f"{SITE_URL}/methodology and docs/SOVEREIGNTY_AUDIT.md in the source repo",
    },
    "disambiguation": (
        "Independent project — not affiliated with Ripple, the XRP Ledger "
        "Foundation, any exchange, or with xrpdashboard.com (note: missing "
        "'L' — that's a separate XRP portfolio product)."
    ),
    "site_url": SITE_URL,
    "documentation": f"{SITE_URL}/methodology#for-ai-agents",
    "contact": "contact@xrpldashboard.com",
    "source_code": "https://github.com/Enkryptedx/xrpldashboard",
    "license": "MIT (source); data derived from public XRPL and Ethereum ledgers",
    "last_verified": LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
    "policies": {
        "auth": "none",
        "cost": "free at v1 (no accounts, no API keys, no payment rails)",
        "retention": "no query retention",
        "backoff": "429 with Retry-After header; no silent throttling",
    },
    "rate_limits": {
        # Four documented tiers; ordering is invariant: verified > anon,
        # MCP > everything else on the agent side. Human-page tier is
        # separate (route-level, applies to HTML surfaces browsers hit).
        # Change ordering here and tests/test_agent_tier_rate_limit.py
        # will fail — see the ordering-assertion test.
        "anonymous": "agent tier — un-cookied API-shaped clients that don't claim a tracked crawler UA",
        "identified_ai_crawler": (
            "300 requests/hour by verified UA + rDNS (GPTBot, ChatGPT-User, "
            "OAI-SearchBot, ClaudeBot, Claude-User, PerplexityBot, Googlebot, "
            "AdsBot-Google, bingbot, Amazonbot, Applebot, Meta-ExternalAgent; "
            "rDNS PTR must match the crawler's published suffix — see "
            "crawler_identity_check._UA_RDNS_POLICY)"
        ),
        "mcp_session": "600 tool calls/hour/session, enforced live at https://mcp.xrpldashboard.com/mcp (see mcp_session_rate_limit.py; 429 with Retry-After on breach, walker_health surfaces block frequency)",
        "human_html_pages": "browser-page tier — HTML routes browsers fetch with assets; separate flask-limiter decorator, not the agent tier callable; covers /, /whales, /pools, /tokens, /rwa, etc.",
        "signed_snapshot_verify": "unlimited (stateless, cryptographic-only)",
    },
    "trust_surfaces": {
        "methodology": f"{SITE_URL}/methodology",
        "claims_manifest_repo": "https://github.com/Enkryptedx/xrpldashboard/blob/main/CLAIMS.yaml",
        "claims_index": f"{SITE_URL}/claims",
        "claims_index_json": f"{SITE_URL}/claims/index.json",
        "claims_uri_scheme": "/claims/xrpl.<domain>.<series> — permanent, additive-only. Fetch any URI with Accept: application/json (or append .json) for status JSON.",
        "signed_snapshot_chain": f"{SITE_URL}/.well-known/snapshots/chain.json",
        "signed_snapshot_pubkey": f"{SITE_URL}/.well-known/snapshots/pubkey.pem",
        "signed_snapshot_pubkey_json": f"{SITE_URL}/.well-known/snapshots/pubkey.json",
        "verified_tokens_manifest": f"{SITE_URL}/.well-known/verified-tokens.json",
        "verified_tokens_receipt_pubkey": f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.pem",
        "verified_tokens_receipt_pubkey_json": f"{SITE_URL}/.well-known/snapshots/receipt_pubkey.json",
        "verified_tokens_domain_separator": "xrpldashboard/receipt/v1",
        "verified_tokens_verify_recipe": (
            "1) GET the manifest. 2) GET the receipt_pubkey.pem. "
            "3) Compute canonical hash = sha256 over JSON.dumps(envelope minus "
            "['signature','canonical_hash_hex'], sort_keys=True, "
            "separators=(',',':')). 4) Verify Ed25519(signature.signature_ed25519_hex, "
            "b'xrpldashboard/receipt/v1' + 0x00 + bytes.fromhex(canonical_hash)) "
            "with the pubkey. 5) Cross-check signature.signing_key_fingerprint == "
            "sha256(pubkey_raw)[:8] as XX:XX:XX:XX:XX:XX:XX:XX (currently "
            "A4:0F:B1:0A:9D:33:64:03)."
        ),
        "onchain_anchors_json": f"{SITE_URL}/.well-known/anchors.json",
        "signed_snapshot_xrpl_anchor": {
            "anchor_account": "rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ",
            "ops_account": "rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd",
            "first_anchor_tx": "01D0BB9D230955F43DB35703E2EB7F5DFA43CEB69CCBBF57FBC8F17407E50DF8",
            "first_anchor_ledger": 106140698,
            "first_anchor_close_time_utc": "2026-08-07T21:49:32Z",
            "memo_format_v1": "xrpldashboard/anchor/v1|<ISO date>|<chain_root_hex>",
            "cadence": "weekly, manual (2026-08 through automation cutover)",
            "spec_url": f"{SITE_URL}/methodology#signed-snapshots-xrpl-anchor",
            "note": "A chain_root is committed inside an XRPL Payment memo from anchor→ops. Verifiers must .strip() MemoData before splitting/comparing (wallet UIs may append trailing newlines).",
        },
        "security_contact": f"{SITE_URL}/.well-known/security.txt",
        "llms_txt": f"{SITE_URL}/llms.txt",
        "daily_changelog": f"{SITE_URL}/changes",
        "daily_changelog_feed": f"{SITE_URL}/changes.xml",
        "daily_changelog_json_pattern": f"{SITE_URL}/changes/YYYY-MM-DD.json",
    },
    "receipts_envelope": {
        "shape": {
            "source": "string — data source identifier (e.g., 'local_rippled', 'neon_postgres', 'ethereum_1rpc')",
            "as_of": "ISO 8601 timestamp",
            "methodology_url": "string — deep link to the /methodology section describing this source",
            "claims_ref": "string? — CLAIMS.yaml claim id where one exists",
            "snapshot_signature": "string? — Ed25519 signature reference where the datum is snapshot-derived",
        },
        "spec_url": f"{SITE_URL}/methodology#for-ai-agents",
        "note": (
            "Envelope is normative for both the MCP server (public at "
            "https://mcp.xrpldashboard.com/mcp, backed by our own xrpld "
            "node on the Lenovo box) and the /check.json HTTP surface "
            f"({SITE_URL}/check.json). Since 2026-09-22, every /check.json "
            "response carries the full v0.9 proof envelope including "
            "`proof.check_v09_signature` with sig_ed25519, canonical_hash, "
            "domain_separator, signer fingerprint, and signed_at_utc — "
            "verify against the same receipt pubkey used by the "
            "verified-tokens manifest. HTML surfaces expose the same "
            "source metadata inline via per-page methodology chips and "
            "the /methodology page."
        ),
    },
    "http_endpoints": [
        {
            "url": f"{SITE_URL}/check.json",
            "method": "GET | POST",
            "params": {
                "q (GET)": "XRPL account address (r-address), token ID (currency+issuer), URL, or free-text — single subject",
                "q (POST body)": "same as GET but supports longer pasted messages that extract multiple subjects; send as JSON `{\"q\": \"<subject or pasted message>\"}` with Content-Type: application/json",
                "format": "'json' (optional; omit — the .json suffix implies it)",
            },
            "response_shape": {
                "data": "object — typed triage payload with capabilities[], checked_at_utc, kind, next_action, source_label per capability",
                "proof": "object — full v0.9 proof envelope with check_v09_signature (Ed25519 sig, canonical_hash, domain_separator, signer fingerprint, signed_at_utc), source, freshness_contract, methodology_url. Verify against receipt pubkey at /.well-known/snapshots/receipt_pubkey.pem (fingerprint A4:0F:B1:0A:9D:33:64:03).",
                "server": "object — server identity block (name, version, public_key_fingerprint, docs)",
            },
            "rate_limit_identified_bot": "300 requests/hour by verified UA",
            "auth": "none at v1",
            "kind_dispatch": "address → wallet triage; token_id → token triage; URL → domain-age + SSL; text → subject extraction + per-subject triage",
            "spec_url": f"{SITE_URL}/openapi.json",
        },
    ],
    "pricing_transition": {
        "current": "free at v1 (no accounts, no keys, no payment)",
        "future_paid_status": "planned",
        "future_effective_from": None,
        "future_notice_period_days": None,
        "future_grandfathering_policy": None,
        "future_payment_protocol": None,
        "future_billed_surface": "http",
        "future_billed_surface_rationale": (
            "HTTP first because /check.json is the product-shaped surface "
            "and x402 is HTTP-native. MCP billing considered later if "
            "there is demand; MCP stays free at v1 until then."
        ),
        "note": (
            "future_billed_surface = 'http' is a firm operator decision "
            "(2026-09-05). The remaining fields (effective_from, "
            "notice_period_days, grandfathering_policy, payment_protocol) "
            "are held null pending legal review — concrete pricing terms "
            "need attorney sign-off before machines can rely on them. "
            "Agents integrating today should treat 'planned' as a "
            "commitment to give notice, not a commitment to a specific "
            "date; check this section on each poll."
        ),
    },
    # Charlie ruling 2026-09-23 Wed 13:32 ET — paid-tier catalog, mode=off.
    # Machine-readable pricing packet the attorney can read alongside the
    # existing pricing_transition block. Every field is documentation; no
    # billing wire fires until pricing_transition.future_effective_from
    # is set AND status.pricing_catalog_mode flips to 'live'.
    "pricing_catalog": {
        "mode": "off",
        "spec_url": f"{SITE_URL}/methodology#pricing-catalog",
        "sourcing_billing_rule": {
            "predicate": "billed == (response.proof.sourcing == 'sovereign')",
            "explanation": (
                "A call is billed ONLY when the response is served from our "
                "own sovereign infrastructure (own xrpld node + CF-Access "
                "tunnel). Any fallback to public XRPL RPC (s1/s2/xrplcluster) "
                "sets billed=false + billing_reason='sourcing_not_sovereign' "
                "in the receipt envelope and does not consume a paid unit. "
                "Symmetry rule: free and paid responses carry identical "
                "sourcing fields — the price bit is the only difference."
            ),
            "receipt_fields": {
                "billed": "bool — whether this call consumed a paid unit",
                "billing_reason": (
                    "string — 'sourcing_sovereign' | 'sourcing_not_sovereign' "
                    "| 'free_by_design' | 'catalog_mode_off'"
                ),
                "sourcing": "string — 'sovereign' | 'fallback-public-rpc' | 'stale-cache'",
                "unbilled_calls_row_id": "int? — audit row when billed=false on a normally-paid endpoint",
            },
        },
        "billable_endpoints": [
            {
                "resource": f"{SITE_URL}/check.json",
                "kinds": ["address", "token_id", "url", "text"],
                "methods": ["GET", "POST"],
                "price": {"amount": "0.001", "unit": "call"},
                "accepted_assets": [
                    {"asset": "USDC", "chain": "ethereum",
                     "facilitator": "x402.io/facilitator",
                     "note": "x402 HTTP-native settlement"},
                    {"asset": "RLUSD", "chain": "xrpl",
                     "facilitator": f"{SITE_URL}/.well-known/x402-xrpl-facilitator",
                     "note": "XRPL facilitator planned; endpoint not yet live"},
                ],
                "billed_when": "sourcing=sovereign",
                "billed_currently": False,
                "billed_currently_reason": "catalog_mode_off",
            },
            {
                "resource": f"{SITE_URL}/tokens.json",
                "planned": True,
                "kinds": ["registry"],
                "methods": ["GET"],
                "price": {"amount": "0.001", "unit": "call"},
                "accepted_assets": [
                    {"asset": "USDC", "chain": "ethereum"},
                    {"asset": "RLUSD", "chain": "xrpl"},
                ],
                "billed_when": "sourcing=sovereign",
                "billed_currently": False,
            },
            {
                "resource": f"{SITE_URL}/whales.json",
                "planned": True,
                "kinds": ["stream_summary"],
                "methods": ["GET"],
                "price": {"amount": "0.001", "unit": "call"},
                "accepted_assets": [
                    {"asset": "USDC", "chain": "ethereum"},
                    {"asset": "RLUSD", "chain": "xrpl"},
                ],
                "billed_when": "sourcing=sovereign",
                "billed_currently": False,
            },
            {
                "resource": f"{SITE_URL}/pools.json",
                "planned": True,
                "kinds": ["amm"],
                "methods": ["GET"],
                "price": {"amount": "0.001", "unit": "call"},
                "accepted_assets": [
                    {"asset": "USDC", "chain": "ethereum"},
                    {"asset": "RLUSD", "chain": "xrpl"},
                ],
                "billed_when": "sourcing=sovereign",
                "billed_currently": False,
            },
            {
                "resource": f"{SITE_URL}/amendments.json",
                "planned": True,
                "kinds": ["governance"],
                "methods": ["GET"],
                "price": {"amount": "0.001", "unit": "call"},
                "accepted_assets": [
                    {"asset": "USDC", "chain": "ethereum"},
                    {"asset": "RLUSD", "chain": "xrpl"},
                ],
                "billed_when": "sourcing=sovereign",
                "billed_currently": False,
            },
        ],
        "free_by_design": [
            {
                "resource_pattern": f"{SITE_URL}/nfts",
                "reason": (
                    "NFT-activity backfill is a public-good ledger reconstruction; "
                    "billed access would gate a canonical historical view."
                ),
            },
            {
                "resource_pattern": f"{SITE_URL}/.well-known/snapshots/*",
                "reason": (
                    "Anchor / witness surfaces (chain.json, pubkey.pem, "
                    "anchors.json) are cryptographic public infrastructure — "
                    "verifying an anchored root must never cost."
                ),
            },
            {
                "resource_pattern": f"{SITE_URL}/.well-known/verified-tokens.json",
                "reason": (
                    "Hourly signed manifest — witness surface, same rule as "
                    "the daily chain."
                ),
            },
            {
                "resource_pattern": (
                    "Every HTML page: /, /whales, /pools, /tokens, /rwa, "
                    "/observatory, /methodology, /about, /regulation, "
                    "/thisweek, /changes, /check, /rlusd, /nfts, /mpts, "
                    "/lending, /amendments, /wallet/<addr>, /token/<..>/<..>, "
                    "/mpt/<..>, /claims, /coverage, /glossary, /connect, /docs"
                ),
                "reason": (
                    "Human-facing HTML tier stays free forever — the machine "
                    "surface (.json + MCP) is what carries the price signal."
                ),
            },
            {
                "resource_pattern": f"{SITE_URL}/check.json (triage-only text input)",
                "reason": (
                    "Triage of pasted messages (POST with {q:'<message>'}) "
                    "stays free as a safety utility — reporting suspected "
                    "scam or phishing subjects should never require payment. "
                    "Programmatic address / token / URL lookups are the "
                    "billable shape when catalog_mode='live'."
                ),
            },
        ],
        "receipt_example": {
            "note": (
                "Illustrative shape only; nothing charges while "
                "pricing_catalog.mode='off'. Every field in the receipt "
                "block would be present on a live billed response."
            ),
            "example_response": {
                "data": {"…": "endpoint-specific payload"},
                "proof": {
                    "source": "xrpldashboard/tokens-endpoint",
                    "as_of": "2026-09-23T17:32:00Z",
                    "sourcing": "sovereign",
                    "freshness_contract": "≤ 5min",
                    "methodology_url": f"{SITE_URL}/methodology#for-ai-agents",
                    "check_v09_signature": {
                        "sig_status": "signed",
                        "sig_ed25519": "…hex…",
                        "signer": "A4:0F:B1:0A:9D:33:64:03",
                        "domain_separator": "xrpldashboard/receipt/v1",
                        "canonical_hash_sha256": "…hex…",
                        "signed_at_utc": "2026-09-23T17:32:00.000Z",
                    },
                },
                "receipt": {
                    "resource": f"{SITE_URL}/tokens.json",
                    "billed": True,
                    "billing_reason": "sourcing_sovereign",
                    "sourcing": "sovereign",
                    "price": {
                        "amount": "0.001", "unit": "call",
                        "asset": "USDC", "chain": "ethereum",
                    },
                    "payment": {
                        "settled_tx": "0x…",
                        "facilitator": "x402.io/facilitator",
                        "settled_at_utc": "2026-09-23T17:32:00.500Z",
                    },
                    "catalog_version": "v0.9-mode-off-2026-09-23",
                },
                "server": {
                    "name": "xrpldashboard",
                    "version": "2.0.0",
                    "public_key_fingerprint": "A4:0F:B1:0A:9D:33:64:03",
                    "docs": f"{SITE_URL}/methodology#for-ai-agents",
                },
            },
            "example_response_fallback_public_rpc": {
                "data": {"…": "same endpoint-specific payload"},
                "proof": {
                    "source": "xrpldashboard/tokens-endpoint",
                    "as_of": "2026-09-23T17:32:00Z",
                    "sourcing": "fallback-public-rpc",
                    "freshness_contract": "≤ 5min",
                    "methodology_url": f"{SITE_URL}/methodology#for-ai-agents",
                    "check_v09_signature": {
                        "sig_status": "signed",
                        "sig_ed25519": "…hex…",
                        "signer": "A4:0F:B1:0A:9D:33:64:03",
                        "domain_separator": "xrpldashboard/receipt/v1",
                        "canonical_hash_sha256": "…hex…",
                        "signed_at_utc": "2026-09-23T17:32:00.000Z",
                    },
                },
                "receipt": {
                    "resource": f"{SITE_URL}/tokens.json",
                    "billed": False,
                    "billing_reason": "sourcing_not_sovereign",
                    "sourcing": "fallback-public-rpc",
                    "price": {"amount": "0.001", "unit": "call",
                              "asset": "USDC", "chain": "ethereum"},
                    "unbilled_calls_row_id": 123456,
                    "catalog_version": "v0.9-mode-off-2026-09-23",
                },
                "server": {
                    "name": "xrpldashboard",
                    "version": "2.0.0",
                    "public_key_fingerprint": "A4:0F:B1:0A:9D:33:64:03",
                    "docs": f"{SITE_URL}/methodology#for-ai-agents",
                },
            },
        },
    },
    "mcp_servers": [
        {
            "url": "https://mcp.xrpldashboard.com/mcp",
            "transport": "streamable-http",
            "protocol_version": "2025-06-18",
            "auth": "none",
            "tool_count": len(AGENT_TIER_MCP_INVENTORY),
            "tool_inventory_url": f"{SITE_URL}/openapi.json",  # tools listed at info.x-mcp-tools
            "session_rate_limit": "600 tool calls/hour/session (enforced)",
            "connect_docs": f"{SITE_URL}/connect#connect-in-60-seconds",
        },
    ],
    "discovery_backlinks": [
        {
            "registry": "anthropic_mcp_registry",
            "listing_url": "https://registry.modelcontextprotocol.io/v0/servers?search=xrpldashboard",
            "server_id": "com.xrpldashboard/xrpldashboard-mcp",
            "listed_at": "2026-08-05",
        },
        {
            "registry": "smithery",
            "listing_url": "https://smithery.ai/servers/xrpldashboard/xrpldashboard",
            "gateway_url": "https://xrpldashboard--xrpldashboard.run.tools",
            "listed_at": "2026-08-05",
        },
    ],
    "openapi": f"{SITE_URL}/openapi.json",
    "flows": [],
    "status": {
        "phase": f"Agent Tier live: discovery + OpenAPI + public MCP endpoint at mcp.xrpldashboard.com (public beta, no end date set, running against our own xrpld node on the Lenovo box). Signed snapshots + CLAIMS + envelope contract on every response. Since 2026-08-07, a chain_root is anchored on the XRP Ledger from account rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ (first anchor tx 01D0BB9D230955F43DB35703E2EB7F5DFA43CEB69CCBBF57FBC8F17407E50DF8, ledger 106140698); cadence is weekly, manual today. Public-daemonization freshness: {LAST_VERIFIED_AGENT_TIER_METHODOLOGY}.",
        "discovery_layer_ready": True,
        "mcp_ready": True,
        "mcp_stability": "public_beta_through_2026-09",
        "openapi_ready": True,
        "flows_ready": False,
        "reference": "docs/AGENT_TIER_DESIGN.md in the source repo",
    },
}


@app.route("/.well-known/agents.json")
@limiter.limit(agent_tier_limit_rate)
def agents_json():
    """Agent-discovery manifest at the standard well-known path.
    Wildcard-AI flavor. Every field is verifiable — status booleans
    stay false until the corresponding surface actually responds."""
    resp = make_response(jsonify(_AGENTS_JSON))
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


# ---------------------------------------------------------------------------
# /.well-known/x402 — free-tier discovery manifest (2026-08-30, v0.9-draft).
#
# Schema follows the x402 Bazaar discovery-resource shape documented at
# https://docs.x402.org/extensions/bazaar (accepts / extensions.bazaar.info /
# resource / type / x402Version). Bazaar listings normally get published by
# facilitators when a real payment settles with the `bazaar` extension echoed
# in the PaymentPayload — no submission form or PR exists as of 2026-08-30.
# We publish this static manifest as a discovery hint for crawler-based
# directories (t54, xrpl-utilities.io, etc.) and as source-of-truth for
# downstream tooling; when we flip x402 rails from mode=off to mode=live
# (Fence-#8 unblocking, target 2026-09-25), the same `accepts` array will
# populate with real pricing entries.
#
# Field parity with /.well-known/agents.json is deliberate — anything that
# names identity, trust surfaces, or the last_verified date is sourced from
# the same constants so a single edit keeps both manifests in sync. Fields
# that only make sense in the bazaar shape (resource, type, extensions,
# accepts) live only here.
#
# Free-tier scope (Charlie 2026-08-30 spec): /check.json v0.9 is the only
# resource listed. `accepts: []` communicates "no charge required" — a
# machine caller reads that as an unpriced endpoint gated only by IP-bucket
# rate limits. Pricing lands in a follow-up commit after Charlie's ruling.
# ---------------------------------------------------------------------------


_X402_CATALOG = {
    "x402Version": 1,
    # Bazaar-shape core resource entry — a directory ingesting this file
    # can read `resource`, `type`, `accepts`, `extensions.bazaar.info`
    # exactly as documented at docs.x402.org/extensions/bazaar.
    "resource": f"{SITE_URL}/check.json",
    "type": "http",
    "serviceName": "xrpldashboard",
    "iconUrl": f"{SITE_URL}/static/favicon.ico",
    "tags": [
        "xrpl", "verification", "provenance", "attestation", "identity",
        "credentials", "kyc", "signed-snapshot", "free-tier",
    ],
    "lastUpdated": f"{LAST_VERIFIED_AGENT_TIER_METHODOLOGY}T00:00:00Z",
    # Empty accepts = free tier, no payment required. IP-bucket rate limit
    # only. Populated with pricing entries when x402 rails flip live.
    "accepts": [],
    "extensions": {
        "bazaar": {
            "info": {
                "input": {
                    "type": "http",
                    "method": "GET",
                    "queryParams": {
                        "q": (
                            "string — XRPL wallet address (r...), "
                            "token (SYMBOL.rIssuer), URL, or bare domain"
                        ),
                    },
                    "description": (
                        "Free-tier identity + provenance verification for "
                        "XRPL wallets, tokens, URLs, and domains. Returns a "
                        "proof-annotation envelope with source, freshness, "
                        "methodology_url, cross_check_status, and (when the "
                        "/check hot signing key is configured) an Ed25519 "
                        "signature block for third-party verification. Anon "
                        "IP rate limited."
                    ),
                    "example": {
                        "url": f"{SITE_URL}/check.json?q=rEXAMPLE...",
                        "headers": {"Accept": "application/json"},
                    },
                },
                "output": {
                    "type": "application/json",
                    "schema": {
                        "$ref": (
                            f"{SITE_URL}/openapi.json"
                            "#/components/schemas/ProofAnnotationEnvelope"
                        ),
                    },
                    "example": {
                        "data": {
                            "kind": "wallet",
                            "address": "rEXAMPLE...",
                            "tier": "verified",
                            "signals": ["identity-credential", "on-chain-activity"],
                        },
                        "proof": {
                            "source": "xrpldashboard/check-endpoint",
                            "as_of": "2026-08-30T22:15:00Z",
                            "freshness_contract": "≤ 5min",
                            "methodology_url": f"{SITE_URL}/methodology#for-ai-agents",
                            "cross_check_status": "verified",
                            "honest_partial": False,
                        },
                        "server": {"signer_id": "check.xrpldashboard.com"},
                        "sig_ed25519": None,
                    },
                },
            },
        },
    },
    # --- Fields below are xrpldashboard-specific (non-bazaar) but useful
    # to any crawler that indexes /.well-known/x402 as a general discovery
    # hint. Kept in sync with /.well-known/agents.json for identity/trust
    # parity — see the shared LAST_VERIFIED / SITE_URL / _AGENTS_JSON
    # constants above.
    "identity": {
        "name": "xrpldashboard",
        "disambiguation": (
            "Independent project — not affiliated with Ripple, the XRP "
            "Ledger Foundation, any exchange, or with xrpdashboard.com "
            "(note: missing 'L' — that's a separate XRP portfolio product)."
        ),
        "site_url": SITE_URL,
        "contact": "contact@xrpldashboard.com",
        "source_code": "https://github.com/Enkryptedx/xrpldashboard",
        "license": "MIT (source); data derived from public XRPL and Ethereum ledgers",
        "agents_manifest": f"{SITE_URL}/.well-known/agents.json",
        "documentation": f"{SITE_URL}/methodology#for-ai-agents",
        "openapi": f"{SITE_URL}/openapi.json",
        "last_verified": LAST_VERIFIED_AGENT_TIER_METHODOLOGY,
    },
    "trust_surfaces": {
        "methodology": f"{SITE_URL}/methodology",
        "claims_index": f"{SITE_URL}/claims",
        "claims_index_json": f"{SITE_URL}/claims/index.json",
        "signed_snapshot_chain": f"{SITE_URL}/.well-known/snapshots/chain.json",
        "signed_snapshot_pubkey": f"{SITE_URL}/.well-known/snapshots/pubkey.pem",
        "security_contact": f"{SITE_URL}/.well-known/security.txt",
    },
    "policies": {
        "cost": "free at v0.9 (no accounts, no API keys, no payment rails wired)",
        "auth": "none",
        "retention": "no query retention — POST bodies and query params are NOT stored",
    },
    "disclaimer": (
        "Attestation, not safety. Every /check response carries per-signal "
        "source + freshness. The endpoint reports what identity claims exist "
        "on the ledger; it does NOT tell you whether a subject is safe to "
        "interact with. Signals are facts (KYC credential present, XRPL "
        "amendments voted, snapshot in chain), not verdicts. Human judgment "
        "is required."
    ),
    "status": {
        "phase": (
            "Free-tier verification live. x402 rails currently mode=off "
            "(middleware shipped in commit b406233, 2026-08-30, not "
            "settling payments). Fence-#8 sovereignty items (see "
            "docs/SOVEREIGNTY_COVENANT_VIOLATIONS_2026-08-30.md) must "
            "close before mode=live flip."
        ),
        "free_tier_ready": True,
        # Charlie ruling 2026-09-23 Wed 13:32 ET: paid-tier catalog is
        # published mode=off. Full pricing packet in
        # /.well-known/agents.json under `pricing_catalog`.
        "pricing_catalog_mode": "off",
        "pricing_catalog_ref": f"{SITE_URL}/.well-known/agents.json#pricing_catalog",
    },
}


@app.route("/.well-known/x402")
@limiter.limit(agent_tier_limit_rate)
def x402_catalog():
    """x402 Bazaar-shape free-tier discovery manifest. Schema per
    https://docs.x402.org/extensions/bazaar as of 2026-08-30. Cross-check
    with /.well-known/agents.json is enforced by
    tests/test_x402_catalog_parity.py."""
    resp = make_response(jsonify(_X402_CATALOG))
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600"
    return resp


# ---------------------------------------------------------------------------
# /changes — daily machine-written XRPL changelog (Charlie ruling 2026-09-08).
# One line per change, ledger-anchored, prove-URL-carrying. Derived diffs only
# from our own signed_snapshots + unl_snapshots. Humans write the weekly
# /thisweek post; the machine writes the daily ledger.
# ---------------------------------------------------------------------------

DISCLOSED_CORRECTIONS_PATH = os.path.join(HERE, "disclosed_corrections.json")


def _load_disclosed_corrections_for(date_iso: str) -> list:
    """Return hand-curated correction entries for `date_iso`, or [].
    File is hand-curated and checked into the repo (see
    disclosed_corrections.json). Overlaid onto the walker-built envelope
    at read time so a correction survives every subsequent walker
    rebuild. Filed 2026-09-11 after Circle's real USDC issuer was
    publicly labeled 'not Circle USDC' for 6 days — the disclosed
    correction went out with the fix per Charlie's ruling."""
    try:
        with open(DISCLOSED_CORRECTIONS_PATH) as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    entries = raw.get(date_iso) or []
    return [e for e in entries if isinstance(e, dict)]


def _overlay_disclosed_corrections(date_iso: str, envelope):
    """Overlay hand-curated disclosed corrections onto a RAW PG envelope.

    Extracted 2026-10-07 from _load_changes_envelope so the per-date path and
    the batched /changes.xml path share ONE implementation. If these two ever
    drifted, the feed would silently stop matching the per-date pages -- which
    is precisely the bug tests/test_changes_xml_batch.py pins against.
    """
    corrections = _load_disclosed_corrections_for(date_iso)
    if not corrections:
        return envelope
    if envelope is None:
        return {
            "date": date_iso,
            "generated_at_utc": (corrections[0].get("as_of_utc")
                                 if corrections else None),
            "changes": list(corrections),
            "source": "disclosed_correction_only",
        }
    envelope = dict(envelope)
    envelope["changes"] = list(corrections) + list(envelope.get("changes") or [])
    return envelope


def _load_changes_envelope(date_iso: str):
    """Read the envelope for `date_iso` from PG, or None if not written.
    Overlays any hand-curated disclosed corrections for that date (see
    disclosed_corrections.json). If PG has no envelope for the date but
    corrections exist, returns a corrections-only envelope so the
    disclosure still renders. Otherwise returns None."""
    return _overlay_disclosed_corrections(
        date_iso, db.read_changes_envelope(date_iso))


def _list_changes_dates(limit=90):
    """Return sorted (newest-first) list of ISO dates with envelopes in PG."""
    return db.read_changes_envelope_dates(limit=limit)


def _strip_for_envelope(envelope):
    """Compute the "On the ledger today" strip from a changes envelope.
    Wraps changes_builder.build_strip so template rendering never blows
    up if the builder raises — returns None so the strip block skips."""
    if not envelope:
        return None
    try:
        import changes_builder
        return changes_builder.build_strip(envelope, k=3)
    except Exception:
        return None


def _latest_changes_strip():
    """Fetch the strip for the most recent envelope in PG. Used by the
    homepage. Cheap (single PG read + dict math). No cache — the strip
    updates once a day when changes_walker fires; over-caching would
    hide fresh envelopes."""
    dates = _list_changes_dates(limit=1)
    if not dates:
        return None
    return _strip_for_envelope(_load_changes_envelope(dates[0]))


@app.route("/api/changes/strip.json")
@limiter.limit(agent_tier_limit_rate)
def api_changes_strip_json():
    """JSON twin of the homepage strip. Same shape build_strip() returns.
    Used by the route canary to verify the significance function is
    producing sane output post-deploy, and available for anyone who
    wants the "top of day" data without scraping HTML."""
    strip = _latest_changes_strip()
    if strip is None:
        abort(404)
    resp = make_response(jsonify(strip))
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    return resp


def _changes_neighbors(date_iso: str):
    """Return (prev_date, next_date) strings or None for a given date."""
    dates = _list_changes_dates()
    if date_iso not in dates:
        return (None, None)
    idx = dates.index(date_iso)
    prev_date = dates[idx + 1] if idx + 1 < len(dates) else None
    next_date = dates[idx - 1] if idx - 1 >= 0 else None
    return (prev_date, next_date)


@app.route("/changes")
@app.route("/changes/")
@limiter.limit(agent_tier_limit_rate)
def changes_latest():
    """Latest available changes envelope. Redirects to /changes/<date> for
    canonical URLs so RSS/sitemap/prev/next all share the same shape."""
    dates = _list_changes_dates(limit=1)
    if not dates:
        abort(404)
    return redirect(f"/changes/{dates[0]}", code=302)


@app.route("/changes/<date>")
@limiter.limit(agent_tier_limit_rate)
def changes_by_date(date):
    # Basic shape check — YYYY-MM-DD, no path traversal
    try:
        parsed = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        abort(404)
    envelope = _load_changes_envelope(parsed.isoformat())
    if envelope is None:
        abort(404)
    prev_date, next_date = _changes_neighbors(parsed.isoformat())
    return render_template(
        "changes.html",
        envelope=envelope,
        prev_date=prev_date,
        next_date=next_date,
        changes_strip=_strip_for_envelope(envelope),
    )


@app.route("/changes/<date>.json")
@limiter.limit(agent_tier_limit_rate)
def changes_by_date_json(date):
    try:
        parsed = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        abort(404)
    envelope = _load_changes_envelope(parsed.isoformat())
    if envelope is None:
        abort(404)
    resp = make_response(jsonify(envelope))
    # Serve day-of the changelog with a short cache; historical envelopes
    # never change so a longer cache is safe. Distinguish on age.
    today_iso = datetime.now(timezone.utc).date().isoformat()
    if date == today_iso:
        resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"
    else:
        resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400"
    return resp


# In-process cache for /changes.xml (Charlie 2026-10-03). The feed does up to
# 31 serial round-trips to remote Neon Postgres (one dates query + one envelope
# read per date), which made the live feed take ~14s on every hit because the
# HTTP Cache-Control header is bypassed at the edge (Cloudflare marks it
# DYNAMIC). The changes envelopes only change once a day when changes_walker
# fires, so a 15-minute in-process cache of the finished body is safe. Same
# cache + rebuild-lock shape as _WHALES_CACHE_* elsewhere in this file.
#   - Never caches a failure: a raised build only logs; the last good body (if
#     any) is served, otherwise the error propagates to normal handling.
#   - Single-flight: a rebuild holds _CHANGES_XML_REBUILD_LOCK so concurrent
#     requests don't all trigger the slow rebuild; waiters re-check the cache.
_CHANGES_XML_TTL_S = 15 * 60
_CHANGES_XML_CACHE_LOCK = threading.Lock()      # guards the cache dict
_CHANGES_XML_REBUILD_LOCK = threading.Lock()    # single-flight rebuild
_changes_xml_cache = {"body": None, "built_at": 0.0, "refreshing": False}


def _build_changes_atom_body():
    """Build the /changes.xml body string exactly as the route did before the
    cache, including disclosed corrections (via _load_changes_envelope). Pure
    function of the DB state; raises on DB failure so the caller can decide not
    to cache it."""
    # ONE batched round-trip (Charlie 2026-10-07). This used to be
    # _list_changes_dates() + _load_changes_envelope() per date = 1 + 30 = 31
    # SERIAL queries against remote Neon, ~450ms of latency each, so a cold
    # build took ~15s and raced the route canary's 15.0s timeout. The
    # corrections overlay stays in Python (it reads a local JSON file, not PG)
    # via the same _overlay_disclosed_corrections the per-date path uses, so
    # the body is byte-identical.
    pairs = db.read_changes_envelopes_batch(limit=30)
    dates = [d for d, _ in pairs]
    entries = []
    for d, raw_env in pairs:
        env = _overlay_disclosed_corrections(d, raw_env)
        if not env:
            continue
        change_lines = env.get("changes") or []
        no_change = env.get("categories_no_change") or []
        # Build a plain-text summary (Atom accepts type="text")
        parts = []
        for c in change_lines:
            parts.append(f"[{c.get('category','')}] {c.get('line','')}")
        if no_change:
            parts.append(f"No change: {', '.join(no_change)}")
        summary = "\n".join(parts) if parts else "No changes recorded."
        # Atom-safe XML escape
        def _esc(s):
            return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                    .replace(">", "&gt;").replace('"', "&quot;"))
        entries.append(
            f"  <entry>\n"
            f"    <id>{SITE_URL}/changes/{d}</id>\n"
            f"    <title>What&#39;s new — {d}</title>\n"
            f"    <link href='{SITE_URL}/changes/{d}'/>\n"
            f"    <updated>{d}T00:00:00Z</updated>\n"
            f"    <author><name>xrpldashboard</name></author>\n"
            f"    <summary type='text'>{_esc(summary)}</summary>\n"
            f"  </entry>"
        )
    latest_updated = (dates[0] + "T00:00:00Z") if dates else \
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        f'  <title>xrpldashboard — What&#39;s new</title>\n'
        f'  <link href="{SITE_URL}/changes"/>\n'
        f'  <link href="{SITE_URL}/changes.xml" rel="self"/>\n'
        f'  <id>{SITE_URL}/changes</id>\n'
        f'  <updated>{latest_updated}</updated>\n'
        f'  <subtitle>Daily machine-written XRPL changelog. '
        f'Humans write the weekly post; the machine writes the daily ledger.</subtitle>\n'
        + "\n".join(entries)
        + "\n</feed>\n"
    )


def _changes_xml_rebuild_blocking(now=None):
    """Rebuild under the single-flight lock and store the result.

    Never caches a failure: on a raised build, serve the last good body when
    one exists, else re-raise so normal error handling applies. Re-checks
    freshness after acquiring the lock so a thread that queued behind a
    rebuild returns that rebuild's result instead of doing the work twice.
    """
    _now = now if now is not None else time.monotonic()
    with _CHANGES_XML_REBUILD_LOCK:
        with _CHANGES_XML_CACHE_LOCK:
            body = _changes_xml_cache["body"]
            fresh = body is not None and (_now - _changes_xml_cache["built_at"]) < _CHANGES_XML_TTL_S
        if fresh:
            return body  # another thread rebuilt it while we waited
        try:
            new_body = _build_changes_atom_body()
        except Exception:
            app.logger.exception("changes.xml rebuild failed")
            with _CHANGES_XML_CACHE_LOCK:
                stale = _changes_xml_cache["body"]
            if stale is not None:
                return stale          # serve last good copy; do NOT cache failure
            raise                     # no good copy -> normal error behavior
        with _CHANGES_XML_CACHE_LOCK:
            _changes_xml_cache["body"] = new_body
            _changes_xml_cache["built_at"] = time.monotonic()
        return new_body


def _start_changes_xml_refresh():
    """Kick a background rebuild unless one is already in flight.

    The `refreshing` flag is the single-flight guard for the ASYNC path, the
    same way _CHANGES_XML_REBUILD_LOCK guards the sync path -- without it a
    burst of requests arriving on a stale cache would each spawn a thread.
    Daemon thread so it can never hold up interpreter shutdown.
    """
    with _CHANGES_XML_CACHE_LOCK:
        if _changes_xml_cache["refreshing"]:
            return
        _changes_xml_cache["refreshing"] = True

    def _worker():
        try:
            _changes_xml_rebuild_blocking()
        except Exception:
            app.logger.exception("changes.xml background refresh failed")
        finally:
            with _CHANGES_XML_CACHE_LOCK:
                _changes_xml_cache["refreshing"] = False

    threading.Thread(target=_worker, name="changes-xml-refresh",
                     daemon=True).start()


def _changes_atom_body_cached(now=None, block=False):
    """Return the feed body from the 15-minute in-process cache.

    Stale-while-revalidate (Charlie 2026-10-07): a stale-but-present body is
    served IMMEDIATELY and the rebuild happens on a background thread, so no
    request ever pays the build cost. Previously every request that landed on
    an expired cache blocked on ~31 serial Neon round-trips (~15s) and raced
    the route canary's 15.0s timeout.

    Only a cold process with nothing cached at all builds synchronously --
    there is no stale copy to serve, and an empty feed would be a lie. With
    the batched query that path is well under a second.

    `block=True` forces the synchronous path (used by tests).
    """
    _now = now if now is not None else time.monotonic()
    with _CHANGES_XML_CACHE_LOCK:
        body = _changes_xml_cache["body"]
        fresh = body is not None and (_now - _changes_xml_cache["built_at"]) < _CHANGES_XML_TTL_S
    if fresh:
        return body
    if body is not None and not block:
        _start_changes_xml_refresh()
        return body               # stale-while-revalidate: never block a request
    return _changes_xml_rebuild_blocking(_now)


@app.route("/changes.xml")
@limiter.limit(agent_tier_limit_rate)
def changes_atom_feed():
    """Atom/RSS feed of the last 30 days of /changes envelopes. One
    entry per date, with the full list of change lines in the summary
    so a feed reader can render the daily changelog without a click.

    Body is cached in-process for 15 minutes (see _changes_atom_body_cached):
    the envelopes change once a day, and the ~14s cost was the 30 serial remote
    PG round-trips on every hit. The HTTP Cache-Control below is unchanged."""
    body = _changes_atom_body_cached()
    resp = Response(body, mimetype="application/atom+xml")
    resp.headers["Cache-Control"] = "public, max-age=1800, s-maxage=1800"
    return resp


@app.route("/sitemap.xml")
@limiter.limit(agent_tier_limit_rate)
def sitemap_xml():
    """Static + dynamic sitemap. Curated public pages always included.
    Per-MPT detail pages (live/prepared only — test issuances carry a
    noindex meta and are excluded here too) extend the sitemap so issuers
    find their own MPT page via Google when they search the token name."""
    today = datetime.now(timezone.utc).date().isoformat()
    urls = []
    for path in PUBLIC_ROUTES:
        # Homepage gets daily/high; secondary pages weekly/medium.
        is_home = path == "/"
        urls.append(
            f"  <url>\n"
            f"    <loc>{SITE_URL}{path}</loc>\n"
            f"    <lastmod>{today}</lastmod>\n"
            f"    <changefreq>{'daily' if is_home else 'weekly'}</changefreq>\n"
            f"    <priority>{'1.0' if is_home else '0.7'}</priority>\n"
            f"  </url>"
        )

    # MPT detail pages — gated on having a snapshot. Failure to load is
    # silent: we just emit a sitemap without MPT entries that day rather
    # than 500 on a transient snapshot read.
    try:
        data = load_mpt_snapshot()
        if data is None:
            data = _cached_db_mpt_snapshot()
        if data:
            enriched = _enrich_mpt_rows(data)
            issuer_indexable = {}
            for r in (enriched.get("issuances") or []):
                if r.get("status") == "test":
                    continue
                iid = r.get("issuance_id")
                if not iid:
                    continue
                urls.append(
                    f"  <url>\n"
                    f"    <loc>{SITE_URL}/mpt/{iid}</loc>\n"
                    f"    <lastmod>{today}</lastmod>\n"
                    f"    <changefreq>daily</changefreq>\n"
                    f"    <priority>0.5</priority>\n"
                    f"  </url>"
                )
                issuer = r.get("issuer")
                if issuer:
                    issuer_indexable[issuer] = True
            # Per-issuer roll-up pages: one URL per distinct issuer with
            # at least one non-test issuance (mirrors the page's own
            # noindex rule — test-only issuers stay out of the sitemap).
            for issuer in sorted(issuer_indexable.keys()):
                urls.append(
                    f"  <url>\n"
                    f"    <loc>{SITE_URL}/mpt/issuer/{issuer}</loc>\n"
                    f"    <lastmod>{today}</lastmod>\n"
                    f"    <changefreq>daily</changefreq>\n"
                    f"    <priority>0.5</priority>\n"
                    f"  </url>"
                )
    except Exception:
        pass

    # /changes daily changelog: emit one URL per available date so the
    # daily historical envelopes are indexable. Failure is silent — a
    # missing changes/ dir means no entries, not a 500.
    try:
        for d in _list_changes_dates(limit=90):
            urls.append(
                f"  <url>\n"
                f"    <loc>{SITE_URL}/changes/{d}</loc>\n"
                f"    <lastmod>{d}</lastmod>\n"
                f"    <changefreq>never</changefreq>\n"
                f"    <priority>0.5</priority>\n"
                f"  </url>"
            )
    except Exception:
        pass

    # Dated signed amendment records (/amendments/<date>), one per signed
    # leaf that carries an amendments_block. Immutable once signed.
    try:
        import amendments_permalink as _ap
        for d in _list_signed_snapshots():
            if d < _ap.AMENDMENTS_BLOCK_SINCE:
                continue
            urls.append(
                f"  <url>\n"
                f"    <loc>{SITE_URL}/amendments/{d}</loc>\n"
                f"    <lastmod>{d}</lastmod>\n"
                f"    <changefreq>never</changefreq>\n"
                f"    <priority>0.5</priority>\n"
                f"  </url>"
            )
    except Exception:
        pass

    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + "\n</urlset>\n"
    )
    return Response(body, mimetype="application/xml")


@app.route("/analytics")
@limiter.limit("60 per minute")
def analytics():
    """Public visitor analytics dashboard. Shows page-view counts, top
    pages, country breakdown, and the last 100 visits (path + country code +
    browser/OS label — no IPs, no referrers rendered, no session data).

    PII posture: recent-visits table shows relative age, path, two-letter
    country code, and 'Browser · OS' label only. The combination is generic
    enough (comparable to Plausible.io public stats) that no individual
    visit is identifiable to third parties. Referrer is stored in the DB
    but intentionally not rendered here."""
    # 60s cache — heavy view (28 queries, 22 heavy _bot_filter_sql, 4
    # all-time scans) was blowing past Cloudflare's 25s origin timeout
    # under load 2026-07-21. Right-now counts move via /analytics/live
    # instead of a full re-render.
    _analytics_cache_key = "full"
    _analytics_now = time.time()
    _analytics_serve_stale = False
    _cached_body = None
    if not getattr(_CACHE_REBUILD_LOCAL, "bypass", False):
        with _ANALYTICS_CACHE_LOCK:
            _cached_entry = _ANALYTICS_CACHE.get(_analytics_cache_key)
            if _cached_entry:
                _cached_body = _cached_entry[1]
                if _cached_entry[0] > _analytics_now:
                    _ANALYTICS_CACHE_STATS["hits"] += 1
                else:
                    # SWR: expired but body exists — serve it now, rebuild
                    # in bg. Live-updating panels (right-now, last-hour,
                    # recent visits) get overwritten by /analytics/live JS
                    # every 15s, so a visitor only sees stale aggregates
                    # (24h / 7d / all-time) — inherently slow-moving.
                    _ANALYTICS_CACHE_STATS["stale_serves"] += 1
                    _analytics_serve_stale = True
    if _cached_body is not None:
        if _analytics_serve_stale:
            _trigger_analytics_rebuild()
        _maybe_flush_analytics_receipts(force=False)
        return _cached_body
    _analytics_render_start = time.perf_counter()

    # Bot classification tiers (fastest first):
    # 1. Table path (db._bot_hash_table_ready=True): _bot_filter_sql uses
    #    indexed subqueries against page_view_bot_hashes + scanner_combos.
    #    No Python params bound. Warmer refreshes tables every ~30s.
    # 2. Precomputed literals (fallback during first warmer cycle): bind
    #    visitor/ip_day hash sets as literal IN params — 2.5x faster than
    #    legacy subqueries but still ~13s cold.
    # 3. Legacy subquery form: if pg unavailable or precompute fails.
    _precomputed_bots = None
    # Skip precompute when the is_bot column is ready — _bot_filter_sql
    # short-circuits on it before checking `precomputed`, so the two
    # full-table HashAggregates here (5-15s/render) would be discarded.
    # Fossil: this path predated the is_bot column and survived the
    # migration silently until 2026-08-29.
    if (db.pg_available()
            and not db._bot_hash_table_ready
            and not db._is_bot_column_ready):
        try:
            with db.pg_connect() as _bot_conn:
                _precomputed_bots = db.compute_bot_hash_sets(_bot_conn)
        except Exception:
            _precomputed_bots = None  # falls back to legacy subquery form

    rollups = db.read_page_view_stats(kind="human",
                                      precomputed_bots=_precomputed_bots)
    top_24h = db.read_top_pages(24 * 60 * 60, limit=15, kind="human",
                                precomputed_bots=_precomputed_bots)
    top_7d = db.read_top_pages(7 * 24 * 60 * 60, limit=15, kind="human",
                               precomputed_bots=_precomputed_bots)
    # Fetch limit=500 for the 24h list ONCE; the top-10 table just slices
    # from it. Previously two separate queries hit the same window twice.
    countries_24h_all = db.read_country_breakdown(24 * 60 * 60, limit=500,
                                                  kind="human",
                                                  precomputed_bots=_precomputed_bots)
    countries_24h = countries_24h_all[:10]
    countries_24h_count = db.read_country_count(24 * 60 * 60, kind="human",
                                                precomputed_bots=_precomputed_bots)

    # All-time origin list. limit=500 is a no-op ceiling vs the ~250
    # ISO 3166-1 codes plus a handful of Cloudflare special codes
    # (T1 = Tor, ? = no header) — sized to never truncate in practice.
    countries_all = db.read_country_breakdown(None, limit=500, kind="human",
                                              precomputed_bots=_precomputed_bots)
    countries_all_count = db.read_country_count(None, kind="human",
                                                precomputed_bots=_precomputed_bots)

    # Reach panel — same bot filter, same population as the tables.
    # Continent counts exclude 'Unknown' (Tor + no-CF-header rows) because
    # their real continent is unknowable.
    continent_24h = _continent_aggregate(countries_24h_all)
    continent_all = _continent_aggregate(countries_all)
    continent_24h_count = sum(1 for c, _, _ in continent_24h if c != "Unknown")
    continent_all_count = sum(1 for c, _, _ in continent_all if c != "Unknown")

    external_refs_7d = db.read_external_referrers(7 * 24 * 60 * 60, limit=15)
    utm_landings_7d = db.read_utm_landings(7 * 24 * 60 * 60, limit=15)

    cta_stats = db.read_cta_click_stats(cta_id="institutional-contact")
    cta_recent_raw = db.read_recent_cta_clicks(limit=10,
                                               cta_id="institutional-contact")

    bot_rollups = db.read_page_view_stats(kind="bot",
                                          precomputed_bots=_precomputed_bots)
    bot_top_24h = db.read_top_pages(24 * 60 * 60, limit=15, kind="bot",
                                    precomputed_bots=_precomputed_bots)
    bot_countries_24h = db.read_country_breakdown(24 * 60 * 60, limit=10,
                                                  kind="bot",
                                                  precomputed_bots=_precomputed_bots)
    # Charlie ruling 2026-09-21: per-crawler counts read from the
    # SAME ai_crawler_hits table the standing-orders morning report
    # uses. Bot-top-pages above is raw is_bot=TRUE (mixed disguised-
    # Chrome + declared crawlers + self-probes); this table is
    # populated by `_agent_tier_audit_header`'s classify_ai_crawler()
    # pass, so it's a clean declared-crawler breakdown.
    ai_crawler_counts_24h = db.read_ai_crawler_counts(24 * 60 * 60)
    ai_crawler_counts_7d = db.read_ai_crawler_counts(7 * 24 * 60 * 60)

    recent = db.read_recent_page_views(limit=100)

    now = int(time.time())
    recent_view = []
    for r in recent:
        recent_view.append({
            "age": _humanize_seconds(now - r["ts"]),
            "path": r["path"],
            "country": r["country"] or "?",
            "ua_short": _short_ua(r.get("user_agent")),
        })

    cta_recent = [
        {
            "age": _humanize_seconds(now - r["ts"]),
            "ref_param": r.get("ref_param") or "—",
            "country": r.get("country") or "?",
            "ua_short": _short_ua(r.get("user_agent")),
        }
        for r in cta_recent_raw
    ]

    _analytics_body = render_template(
        "admin_stats.html",
        rollups=rollups,
        top_24h=top_24h,
        top_7d=top_7d,
        countries_24h=countries_24h,
        countries_24h_count=countries_24h_count,
        countries_all=countries_all,
        countries_all_count=countries_all_count,
        continent_24h=continent_24h,
        continent_all=continent_all,
        continent_24h_count=continent_24h_count,
        continent_all_count=continent_all_count,
        external_refs_7d=external_refs_7d,
        utm_landings_7d=utm_landings_7d,
        cta_stats=cta_stats,
        cta_recent=cta_recent,
        bot_rollups=bot_rollups,
        bot_top_24h=bot_top_24h,
        bot_countries_24h=bot_countries_24h,
        ai_crawler_counts_24h=ai_crawler_counts_24h,
        ai_crawler_counts_7d=ai_crawler_counts_7d,
        recent=recent_view,
        pg_ok=db.pg_available(),
    )
    _analytics_gen_ms = int(
        (time.perf_counter() - _analytics_render_start) * 1000
    )
    with _ANALYTICS_CACHE_LOCK:
        _ANALYTICS_CACHE[_analytics_cache_key] = (
            _analytics_now + _ANALYTICS_CACHE_TTL_S,
            _analytics_body,
            _analytics_gen_ms,
        )
        _ANALYTICS_CACHE_STATS["misses"] += 1
        _hits_total = _ANALYTICS_CACHE_STATS["hits"]
        _misses_total = _ANALYTICS_CACHE_STATS["misses"]
    app.logger.info(
        "analytics_cache: hit=%d miss=%d gen_ms=%d key=%s",
        _hits_total, _misses_total, _analytics_gen_ms, _analytics_cache_key,
    )
    _maybe_flush_analytics_receipts(force=True)
    return _analytics_body


@app.route("/analytics/live")
@limiter.limit("120 per minute")
def analytics_live():
    """Small JSON endpoint for the /analytics page's JS refresh interval.
    Returns only the truly-live sections: right-now counts (5min + 1h) and
    the last N recent visits. NOT cached — the whole point is delta polling
    that dodges the 60s /analytics cache. Uses _bot_filter_sql_lite (path
    LIKE + UA ILIKE only, no session subqueries) so it stays sub-100ms."""
    try:
        stats = db.read_page_view_stats_live(kind="human")
        recent = db.read_recent_page_views(limit=25)
        now = int(time.time())
        recent_view = [
            {
                "age": _humanize_seconds(now - r["ts"]),
                "path": r["path"],
                "country": r["country"] or "?",
                "ua_short": _short_ua(r.get("user_agent")),
            }
            for r in recent
        ]
        return jsonify({
            "ok": True,
            "as_of": now,
            "now": stats.get("now", {"views": 0, "uniques": 0}),
            "hour": stats.get("hour", {"views": 0, "uniques": 0}),
            "recent": recent_view,
        })
    except Exception:
        return jsonify({"ok": False}), 503


@app.route("/admin/stats")
def admin_stats():
    """Legacy path — redirect to the now-public /analytics page."""
    return redirect(url_for("analytics"), code=301)


_ADMIN_COOKIE_NAME = "admin_token"
_ADMIN_COOKIE_MAX_AGE = 86400   # 24h TTL — Charlie ruling 2026-09-08 for phone-friendly curation


def _admin_authed(req):
    """Gate for /admin/* routes. ADMIN_TOKEN env var is the shared secret,
    accepted via either:
      - Authorization: Bearer <t> header (headless / API path — desktop
        with a browser extension like ModHeader also uses this)
      - `admin_token` cookie (set by POST /admin/set-token, HttpOnly +
        Secure + SameSite=Strict + 24h TTL — the phone path for
        Charlie's away-window curation)

    Query-string auth is intentionally NOT accepted (Charlie ruling
    2026-09-07): a secret in a URL lands in Render access logs, browser
    history, referrers, and screenshots — header + cookie close those
    channels.

    If ADMIN_TOKEN is unset the console is disabled entirely — a fresh
    Render deploy without the env var configured returns 503, not "open
    by default." Constant-time compare via secrets.compare_digest.

    Returns (True, None) on auth success, (False, reason) on failure.
    """
    tok = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not tok:
        return False, "admin_disabled_no_token"
    # Try Bearer header first (existing header path).
    submitted = (req.headers.get("Authorization") or "").strip()
    if submitted.startswith("Bearer "):
        submitted = submitted[7:].strip()
        if submitted and secrets.compare_digest(submitted, tok):
            return True, None
    # Try cookie (phone-friendly path, Charlie ruling 2026-09-08).
    cookie = (req.cookies.get(_ADMIN_COOKIE_NAME) or "").strip()
    if cookie and secrets.compare_digest(cookie, tok):
        return True, None
    return False, "admin_unauthenticated"


@app.route("/admin/set-token", methods=["POST"])
def admin_set_token():
    """Cookie-set endpoint for phone-friendly /admin/* auth. Accepts a
    JSON body `{"token": "..."}`, validates via constant-time compare
    against ADMIN_TOKEN, and on success sets an HttpOnly + Secure +
    SameSite=Strict cookie with a 24h TTL. On failure returns 401 with
    no cookie set. Fingerprint the request in the response so Charlie
    can eyeball that his phone got the cookie (`{"ok": true}` vs
    `{"ok": false}`); no diagnostic details on failure to reduce
    guessing surface.

    Charlie ruling 2026-09-08 evening — the phone path for /admin/
    token-review during the away-window (post 2026-09-13 Sun publish).
    Bearer header still works for desktop + API paths; this endpoint
    only exists for the "type token once, then tap buttons for a week"
    phone flow."""
    tok = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not tok:
        return jsonify({"ok": False, "error": "admin_disabled_no_token"}), 503
    try:
        body = request.get_json(silent=True) or {}
    except Exception:
        body = {}
    submitted = (body.get("token") or "").strip()
    if not submitted or not secrets.compare_digest(submitted, tok):
        return jsonify({"ok": False}), 401
    resp = jsonify({"ok": True, "expires_in": _ADMIN_COOKIE_MAX_AGE})
    resp.set_cookie(
        _ADMIN_COOKIE_NAME, tok,
        max_age=_ADMIN_COOKIE_MAX_AGE,
        httponly=True, secure=True, samesite="Strict", path="/admin",
    )
    return resp


@app.route("/admin/clear-token", methods=["POST"])
def admin_clear_token():
    """Wipe the admin_token cookie (log-out equivalent). Always returns
    200 — clearing a non-existent cookie is a no-op. Charlie ruling
    2026-09-08: needed so a shared/borrowed phone can be de-authed
    intentionally."""
    resp = jsonify({"ok": True})
    resp.set_cookie(
        _ADMIN_COOKIE_NAME, "",
        max_age=0, httponly=True, secure=True, samesite="Strict", path="/admin",
    )
    return resp


def _highlight_diff_pairs(a, b):
    """Return two aligned lists of chars from strings a and b with each char
    tagged True if it differs from its counterpart. Used by the ticker-
    collision UI so the curator can spot which characters of a candidate
    r-address diverge from the canonical issuer's address at a glance.

    Strings of different lengths are padded on the right with a space so
    the alignment is preserved. This is a byte-by-byte compare — no
    smart-diff — because r-addresses are fixed-alphabet base58 and the
    common attack shape is a 1-4 character swap within the middle."""
    la, lb = len(a or ""), len(b or "")
    n = max(la, lb)
    a2 = (a or "").ljust(n)
    b2 = (b or "").ljust(n)
    out_a, out_b = [], []
    for i in range(n):
        diff = a2[i] != b2[i]
        out_a.append({"c": a2[i], "diff": diff})
        out_b.append({"c": b2[i], "diff": diff})
    return out_a, out_b


@app.route("/admin/token-review", methods=["GET"])
def admin_token_review():
    """Curator queue for the XRPL Token Registry (registry spec item 8).
    Renders the top-N rows of curator_review_queue ordered by impact
    score. Each card carries the evidence a curator needs to decide in
    <30s without external lookups:
      - decoded ticker + collision target (ticker match)
      - issuer address (with canonical side-by-side + char-diff when
        collision target has a canonical XRPL issuer)
      - issuer Domain + two-way toml status (from issuer_facts)
      - issuer age (first_ledger_seen)
      - trustline count (holder proxy)
      - 30d trade volume
      - look-alike distance ≤3 to any canonical / bridge / gateway
        issuer, labeled "look-alike of <name>" — flags the vanity-
        impostor attack shape (rfmS3ZFB… vs rfmS3zqr…, distance 1)

    Auth path: Bearer header (desktop / API) OR admin_token cookie
    (phone; set via POST /admin/set-token). On unauthed GET, serves a
    token-entry HTML form that sets the cookie, so a mobile browser
    doesn't need a header extension.

    Evidence layer added 2026-09-09 (Charlie ruling 2026-09-08 evening,
    item 4)."""
    tok_present = bool((os.environ.get("ADMIN_TOKEN") or "").strip())
    if not tok_present:
        return (
            "admin console disabled — ADMIN_TOKEN env not set on this "
            "deploy. Set it in the Render env config and redeploy.",
            503,
        )

    ok, _err = _admin_authed(request)
    if not ok:
        # Phone path: serve the token-entry form (JS sets cookie via
        # POST /admin/set-token, then reloads). Charlie's phone flow.
        return render_template("admin_token_review_login.html",
                                current_locale=(request.accept_languages.best_match(["en"]) or "en"))

    if not db.pg_available():
        return "postgres unavailable — cannot serve queue", 503

    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
    except Exception:
        limit = 100

    try:
        canonical_map = json.load(
            open("/Users/charliebruce/xrpl_test/ticker_canonical_issuers.json")
        )
    except Exception:
        canonical_map = {}

    from token_naming import lookalike_canonical_issuer

    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            # Join issuer_facts a second time to grab the evidence-layer
            # fields (first_ledger_seen, trustline_count, domain_two_way_
            # proof) that the view doesn't currently SELECT. Domain is
            # already in the view but we re-fetch here for consistency.
            cur.execute(
                """
                SELECT q.currency_hex, q.issuer, q.decoded_name, q.trades_30d,
                       q.ticker_collision, q.ticker_collision_of, q.domain,
                       q.blackholed, q.current_category, q.current_tier,
                       q.impact_score,
                       if.first_ledger_seen, if.trustline_count,
                       if.domain_two_way_proof
                FROM curator_review_queue q
                LEFT JOIN issuer_facts if ON if.issuer = q.issuer
                ORDER BY q.impact_score DESC NULLS LAST
                LIMIT %s
                """,
                (limit,),
            )
            raw = cur.fetchall()

            # Current max ledger — used to compute issuer age in days
            # (rough: XRPL ~4s per ledger → ~21600 ledgers/day).
            cur.execute("SELECT MAX(first_ledger_seen) FROM issuer_facts")
            max_ledger = cur.fetchone()[0] or 0

    rows = []
    for r in raw:
        (
            currency_hex, issuer, decoded_name, trades_30d,
            ticker_collision, ticker_collision_of, domain,
            blackholed, current_category, current_tier, impact_score,
            first_ledger_seen, trustline_count, domain_two_way_proof,
        ) = r
        row = {
            "currency_hex": currency_hex,
            "issuer": issuer,
            "decoded_name": decoded_name,
            "trades_30d": trades_30d or 0,
            "ticker_collision": bool(ticker_collision),
            "ticker_collision_of": ticker_collision_of,
            "domain": domain,
            "blackholed": bool(blackholed),
            "current_category": current_category or "unlabeled",
            "current_tier": current_tier or "bare",
            "impact_score": float(impact_score or 0),
            # Evidence-layer fields (2026-09-09 add):
            "first_ledger_seen": first_ledger_seen,
            "trustline_count": trustline_count or 0,
            "domain_two_way_proof": domain_two_way_proof or "unchecked",
            "issuer_age_days": (
                (max_ledger - first_ledger_seen) // 21600
                if first_ledger_seen and max_ledger else None
            ),
        }
        # Look-alike check — is this issuer 1-3 chars off from any
        # canonical/bridge/gateway issuer? Flags vanity-impostor shape.
        la = lookalike_canonical_issuer(issuer or "")
        if la:
            row["lookalike"] = la  # {name, source, distance, near_address}
        # Collision diff pairs (existing UI element).
        if ticker_collision and ticker_collision_of:
            canon = canonical_map.get(ticker_collision_of) or {}
            canon_issuers = canon.get("canonical_issuers") or []
            row["canonical_brand"] = canon.get("brand")
            row["canonical_note"] = canon.get("note")
            row["canonical_issuers"] = canon_issuers
            if canon_issuers:
                pairs = _highlight_diff_pairs(issuer, canon_issuers[0])
                row["diff_this"], row["diff_canon"] = pairs
            else:
                row["diff_this"], row["diff_canon"] = None, None
        rows.append(row)

    return render_template(
        "admin_token_review.html",
        rows=rows,
        limit=limit,
        total=len(rows),
        current_locale=(request.accept_languages.best_match(["en"]) or "en"),
        is_rtl=False,
    )


@app.route("/admin/token-review/decision", methods=["POST"])
def admin_token_review_decision():
    """One-click curator decision endpoint. Each POST writes exactly one
    row to token_category_history (or, for 'needs_review', skips the write
    but records a touch so the row falls off the queue heuristic).

    Body (JSON): {currency_hex, issuer, decision, note?, curator_id?}
    decision: 'confirm_collision' | 'dismiss' | 'needs_review'
    """
    ok, err = _admin_authed(request)
    if not ok:
        if err == "admin_disabled_no_token":
            return "admin console disabled — ADMIN_TOKEN env not set", 503
        return "unauthorized", 401
    if not db.pg_available():
        return jsonify({"error": "postgres unavailable"}), 503
    try:
        body = request.get_json(force=True, silent=True) or {}
    except Exception:
        return jsonify({"error": "body must be JSON"}), 400
    currency_hex = (body.get("currency_hex") or "").strip().upper()
    issuer = (body.get("issuer") or "").strip()
    decision = (body.get("decision") or "").strip()
    note = (body.get("note") or "").strip()[:500] or None
    curator_id = (body.get("curator_id") or "charlie").strip()

    import re as _re
    if not _re.match(r"^[0-9A-F]{40}$", currency_hex):
        return jsonify({"error": "currency_hex must be 40 uppercase hex"}), 400
    if not _is_xrpl_address(issuer):
        return jsonify({"error": "issuer must be a valid r-address"}), 400
    if decision not in ("confirm_collision", "dismiss", "needs_review"):
        return jsonify({"error": "decision must be one of confirm_collision, dismiss, needs_review"}), 400

    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            if decision == "confirm_collision":
                # Charlie ruling 2026-09-22 Tue PM: use canonical tier
                # 'labeled' (per shared_tier_verifier._DB_TIER_TO_CANONICAL,
                # legacy 'curator-inferred' maps to 'labeled' anyway — this
                # stops MINTING new drift-tier rows). Regression test in
                # tests/test_no_curator_inferred_new_rows.py guards it.
                cur.execute(
                    """
                    INSERT INTO token_category_history
                        (currency_hex, issuer, category, tier, source,
                         citation_url, curator_id, curator_authority,
                         taxonomy_version, note)
                    VALUES (%s, %s, 'unlabeled', 'labeled', 'curator',
                            NULL, %s, 'owner', '1.0.0', %s)
                    RETURNING id
                    """,
                    (currency_hex, issuer, curator_id,
                     f"curator: confirm_collision · {note or 'ticker_collision flag stands'}"),
                )
            elif decision == "dismiss":
                cur.execute(
                    """
                    INSERT INTO token_category_history
                        (currency_hex, issuer, category, tier, source,
                         citation_url, curator_id, curator_authority,
                         taxonomy_version, note)
                    VALUES (%s, %s, 'unlabeled', 'verified', 'curator',
                            NULL, %s, 'owner', '1.0.0', %s)
                    RETURNING id
                    """,
                    (currency_hex, issuer, curator_id,
                     f"curator: dismiss · {note or 'collision flag reviewed and dismissed'}"),
                )
            else:  # needs_review
                cur.execute(
                    """
                    INSERT INTO token_category_history
                        (currency_hex, issuer, category, tier, source,
                         citation_url, curator_id, curator_authority,
                         taxonomy_version, note)
                    VALUES (%s, %s, 'unlabeled', 'bare', 'curator',
                            NULL, %s, 'owner', '1.0.0', %s)
                    RETURNING id
                    """,
                    (currency_hex, issuer, curator_id,
                     f"curator: needs_review · {note or 'flagged for follow-up'}"),
                )
            new_id = cur.fetchone()[0]
            conn.commit()
    return jsonify({
        "ok": True,
        "decision": decision,
        "landed_history_id": new_id,
        "curator_id": curator_id,
    })


def _short_ua(ua):
    """Best-effort browser/OS label from a User-Agent string. We don't ship
    a UA-parser dep; this just pattern-matches the common shapes so the
    recent-visits feed reads at a glance instead of a 200-char blob."""
    if not ua:
        return "?"
    s = ua
    browser = "?"
    for token in ("Edg/", "OPR/", "Chrome/", "Firefox/", "Safari/"):
        if token in s:
            browser = token.rstrip("/")
            if browser == "Safari" and "Chrome" in s:
                continue
            break
    os_ = "?"
    for needle, label in (
        ("iPhone", "iPhone"), ("iPad", "iPad"),
        ("Android", "Android"), ("Macintosh", "Mac"),
        ("Windows", "Windows"), ("Linux", "Linux"),
    ):
        if needle in s:
            os_ = label
            break
    return f"{browser} · {os_}"


@app.errorhandler(429)
def _rate_limit_429(e):
    """Day 6: guarantee Retry-After on every 429, per the design doc
    'never silent throttling' rule. flask-limiter's default response
    omits the header unless headers_enabled=True, which would decorate
    ALL responses. Targeted handler leaves non-429 responses untouched.

    flask-limiter raises RateLimitExceeded with a .description like
    '2 per 1 minute' and a `.limit.limit.get_expiry()` giving seconds
    until reset. Fall back to 60s if the shape changes upstream so
    the header is never absent."""
    retry_after = None
    try:
        limit = getattr(e, "limit", None)
        if limit is not None:
            expiry = getattr(getattr(limit, "limit", None), "get_expiry", None)
            if callable(expiry):
                retry_after = int(expiry())
    except Exception:
        retry_after = None
    if not retry_after or retry_after < 1:
        retry_after = 60
    resp = jsonify({"error": "rate_limit_exceeded", "detail": str(e.description)})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after)
    return resp


@app.errorhandler(404)
def not_found(e):
    """Branded 404 instead of Flask's default. Sends visitors back into
    the public navigation rather than into a dead end."""
    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):
    """Branded 500. The committed SQLite snapshots make most pages
    survive partial outages, so a 500 means a real bug — point users
    to /health so they can see if workers are paused."""
    return render_template("500.html"), 500


# Register OpenAPI path items for the LIVE discovery + well-known
# surfaces. Runs after every @app.route decorator so url_map is
# fully populated and _rule_for() can find each rule. See the
# Agent Tier / OpenAPI decoration block near the top of this file
# for the fence list and the design behind this decoration.
_register_agent_tier_openapi_paths(app, api.spec)


if __name__ == "__main__":
    # Local dev only. Production uses gunicorn (see Procfile / render.yaml).
    port = int(os.environ.get("PORT", "5001"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="127.0.0.1", port=port, debug=debug)
