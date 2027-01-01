"""Daily /changes builder — computes the machine-written daily ledger changelog.

Charlie ruling 2026-09-08 evening: the site needs a daily "what changed"
feed sourced from our own walkers. No LLM-generated prose — derived diffs
only, one line per change, ledger-index-anchored, prove-URL-carrying.
Humans write the weekly post; the machine writes the daily ledger.

Sources this v1 covers:
  1. Signed-snapshot day-over-day deltas on every anchored metric
     (xrpl_validated_ledger_index, amm_pools_count, amm_pools_total_tvl_usd,
      mpt_total_count, named_accounts_count, rlusd_xrpl_supply, rwa_total_aum_usd)
  2. Registry_state delta — new tokens flagged, collision count, taxonomy version
  3. UNL churn — validators added/removed (via unl_snapshots table)
  4. Chain events — chain_root advancement (proves the snapshot chain
     is intact), leaf_index advance, pubkey_fp changes

Not yet covered (v2 additions):
  - Amendments: reads live from rippled; will pull via amendments_state
    module once its historical-state table exists
  - Whales: needs the whales_cache_daily table + a per-day top-mover query
  - Registry curator decisions: needs a count per day from token_category_history

Output shape (JSON twin; HTML renders the same list):
  {
    "date": "2026-09-08",
    "generated_at_utc": "...",
    "changes": [
      {"category": "chain", "line": "...", "before": ..., "after": ...,
       "prove_url": "/anchors", "source": "signed_snapshot", "as_of_utc": "..."},
      ...
    ],
    "categories_no_change": ["amendments", "whales", "curator"],
    "disclosure": "..."
  }

The disclosure line names what is NOT covered so a reader knows the ceiling.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo
import json
import os
import sys
from typing import Any, Optional

HERE = os.path.abspath(os.path.dirname(__file__))
sys.path.insert(0, HERE)


DISCLOSURE = (
    "Coverage: on-chain state changes captured by our own walkers, plus our "
    "signing/anchor events. NOT covered by this feed: off-chain events (Ripple "
    "corporate news, exchange listings), XRP price movements, amendment votes "
    "and majority gains or losses (only activations are listed), whale movements "
    "(daily whale line pending — v2), and any external attestations. "
    "Homepage strip floors (per Charlie ruling 2026-09-08): USD metrics "
    "qualify if |Δ| ≥ max($10,000, 0.1% × prior value); count metrics if "
    "|Δ| ≥ 10 units AND |Δ%| ≥ 1%. Changes below floor still appear on this "
    "page with their exact deltas, just not on the homepage strip. Anomalies "
    "(chain discontinuity, signing-key rotation, UNL churn, taxonomy version "
    "bump, amendment status change) always take priority over scalar deltas "
    "in the strip. Chain-leaf advance + ledger-index advance are always true "
    "and never take a strip slot — they live in the strip header instead. "
    "See /methodology for how each metric is derived."
)


# Ordered list of scalar metric names from signed_snapshot envelopes.
# metric_type controls how significant_changes() treats it:
#   'header_only' → never slot, feeds the strip header only
#   'usd'         → USD floor: max($10K, 0.1% × prior)
#   'count'       → count floor: |Δ| ≥ 10 units AND |Δ%| ≥ 1%
_SCALAR_METRICS: list[tuple[str, str, str, str]] = [
    # (metric_name, human_label, prove_url, metric_type)
    ("xrpl_validated_ledger_index", "XRPL validated ledger index", "/.well-known/snapshots/", "header_only"),
    ("amm_pools_count", "AMM pools count", "/pools", "count"),
    ("amm_pools_total_tvl_usd", "AMM total TVL (USD)", "/pools", "usd"),
    ("mpt_total_count", "MPT total count", "/mpts", "count"),
    ("named_accounts_count", "Named accounts count", "/network", "count"),
    ("rlusd_xrpl_supply", "RLUSD XRPL supply", "/rlusd", "usd"),
    # Charlie ruling 2026-09-21 Mon PM: the field is named
    # `rwa_total_aum_usd` in the signed leaf (chain continuity from
    # schema_v3+), but its value is actually AMM pool TVL for
    # XRP-paired pools attributed to verified RWA families, NOT
    # true AUM. Human-facing label updated to reflect that. Ondo
    # OUSG (1.64M outstanding on-XRPL) contributes $0 because it
    # has no attributed AMM pool. See /rwa methodology.
    ("rwa_total_aum_usd", "RWA AMM-attributed pool TVL (USD)", "/rwa", "usd"),
]

# Floor constants (Charlie ruling 2026-09-08 "scaled floor").
USD_ABS_FLOOR = 10_000.0     # $10,000
USD_PCT_FLOOR = 0.001        # 0.1% of prior value
COUNT_ABS_FLOOR = 10         # 10 units
COUNT_PCT_FLOOR = 0.01       # 1% of prior value


# Charlie ruling 2026-09-08 evening: verb pair per metric_type. USD
# metrics "grew by / shrank by"; count metrics "rose by / fell by"
# (because "Named accounts shrank" reads wrong; "fell by 3" is right).
_VERB_PAIR = {
    "usd":   ("grew by",  "shrank by"),
    "count": ("rose by",  "fell by"),
}

# "What this means" clause per metric_name — factual identity, never
# speculation about causes (Charlie ruling 2026-09-08). Some metrics
# use direction-conditioned clauses (RLUSD: issuance vs redemption is
# an on-chain event), others use a single static definitional clause.
# Shape: metric_name → ("up_clause", "down_clause") — if both strings
# are identical the metric has a single static clause.
_MEANING = {
    "rlusd_xrpl_supply": (
        "more issued on-chain than redeemed.",
        "more redeemed than newly issued.",
    ),
    "amm_pools_total_tvl_usd": (
        "value held in AMM liquidity pools.",
        "value held in AMM liquidity pools.",
    ),
    "amm_pools_count": (
        "the count of live AMM instances.",
        "the count of live AMM instances.",
    ),
    "rwa_total_aum_usd": (
        "AMM-pool liquidity attributed to verified RWA families "
        "(not on-ledger issuer supply).",
        "AMM-pool liquidity attributed to verified RWA families "
        "(not on-ledger issuer supply).",
    ),
    "mpt_total_count": (
        "the count of Multi-Purpose Tokens on XRPL.",
        "the count of Multi-Purpose Tokens on XRPL.",
    ),
    "named_accounts_count": (
        "accounts we've catalogued with an entity name.",
        "accounts we've catalogued with an entity name.",
    ),
}

# Short display name per metric_name — used as the lead word in the
# strip headline. "RWA AUM grew by $50K" not "rwa_total_aum_usd..."
_SHORT_LABEL = {
    # Chain-scoped on purpose: this metric is the XRPL issuer obligation
    # total only. "RLUSD supply" alone read as cross-chain and invited the
    # comparison with /rlusd's two-chain rolling cell, which measures a
    # different thing over a different window.
    "rlusd_xrpl_supply":       "RLUSD XRPL supply",
    "amm_pools_total_tvl_usd": "AMM TVL",
    "amm_pools_count":         "AMM pools",
    "rwa_total_aum_usd":       "RWA AMM liquidity",
    "mpt_total_count":         "MPTs",
    "named_accounts_count":    "Named accounts",
}


def _fmt_num(v: Any) -> str:
    if isinstance(v, (int, float)):
        if isinstance(v, float) and abs(v) >= 1000:
            return f"{v:,.2f}"
        if isinstance(v, int):
            return f"{v:,}"
        return f"{v:.4f}"
    return str(v)


def _fmt_rounded_usd(v: float) -> str:
    """Round a USD delta for the strip headline. Charlie ruling
    2026-09-08: "Rounded figure + direction + percent". Exact number
    stays in the .detail field for /changes body + JSON twin.
        ≥ 1,000,000  → $9.8M (one decimal)
        ≥ 1,000      → $110K (whole thousands)
        < 1,000      → $9    (whole dollars)"""
    absv = abs(v)
    if absv >= 1_000_000:
        return f"${absv/1_000_000:.1f}M"
    if absv >= 1_000:
        return f"${round(absv/1_000):,}K"
    if absv >= 1:
        return f"${round(absv)}"
    return f"${absv:.2f}"


def _fmt_rounded_count(v: float) -> str:
    """Round a count delta for the strip headline. Whole units."""
    absv = abs(v)
    if absv >= 1_000_000:
        return f"{absv/1_000_000:.1f}M"
    if absv >= 1_000:
        return f"{round(absv/1_000):,}K"
    return f"{int(round(absv)):,}"


def _metric_by_name(envelope: dict, name: str) -> Optional[Any]:
    """Return the value of a named metric in an envelope, or None if absent."""
    for m in envelope.get("metrics", []) or []:
        if m.get("name") == name:
            return m.get("value")
    return None


def _metric_source_by_name(envelope: dict, name: str) -> Optional[str]:
    """Return the raw `source` string of a named metric, or None if absent."""
    if not envelope:
        return None
    for m in envelope.get("metrics", []) or []:
        if m.get("name") == name:
            return m.get("source")
    return None


def _source_base(source: Optional[str]) -> Optional[str]:
    """Strip a trailing parenthetical qualifier off a metric `source`
    string, e.g. 'amm_ranked.json (sum of tvl_usd)' -> 'amm_ranked.json'.
    Two sources with the same base are the same extraction pipeline; a
    differing base means the method that produced the number changed
    between the two readings being compared."""
    if not source:
        return None
    return source.split(" (", 1)[0].strip()


def _load_envelope_for_date(cur, date: dt.date) -> Optional[dict]:
    """Read one signed_snapshot envelope from PG for the given date, or None."""
    cur.execute(
        "SELECT envelope FROM signed_snapshots WHERE snapshot_date = %s "
        "ORDER BY written_at DESC LIMIT 1",
        (date,),
    )
    row = cur.fetchone()
    if not row:
        return None
    env = row[0]
    if isinstance(env, str):
        env = json.loads(env)
    return env


def _scalar_metrics_map(envelope: dict) -> dict:
    """Return {metric_name: value} for the scalar metrics that drive
    change detection. Used to compare two envelopes for distinctness.

    2026-09-11: excludes header-only metrics like `xrpl_validated_ledger_index`
    (always monotonically increasing, so it always registers as "different"
    even when the substantive source data hasn't changed — that would
    defeat the whole find-previous-distinct point).
    """
    substantive_names = {
        n for n, _, _, mtype in _SCALAR_METRICS if mtype != "header_only"
    }
    out = {}
    if not envelope:
        return out
    for m in envelope.get("metrics") or []:
        if isinstance(m, dict) and m.get("name") in substantive_names:
            out[m["name"]] = m.get("value")
    return out


def _find_previous_distinct_envelope(
    cur, today_envelope: dict, today_date: dt.date, max_lookback_days: int = 30
) -> tuple[Optional[dict], Optional[dt.date], list[str]]:
    """Walk back day-by-day to find the last snapshot whose scalar metrics
    differ from today's. Charlie ruling 2026-09-11: prevents diffing
    identical duplicates (root cause of the exact-three-zeros bug —
    two signed_snapshot fires 2h12min apart on 2026-09-09 with no
    source-data change created 09-09.json and 09-10.json with byte-
    identical metrics; naive prev_date=today-1day diffed 09-10 vs 09-09
    and reported "AMM: no change today / MPT: no change today / RWA: no
    change today" — three exact zeros on a day when AMM TVL moved).

    Returns (envelope, actual_prev_date, skipped_dates_iso).
    - envelope: previous DISTINCT envelope or None if search exhausted.
    - actual_prev_date: date of the returned envelope (may be != today-1).
    - skipped_dates_iso: dates skipped because they had identical scalars
      (transparency — logged in the envelope so a reader can see the
      duplicate-suppression path took effect).
    """
    today_scalars = _scalar_metrics_map(today_envelope)
    look_date = today_date - dt.timedelta(days=1)
    skipped: list[str] = []
    for _ in range(max_lookback_days):
        prev_env = _load_envelope_for_date(cur, look_date)
        if prev_env is None:
            look_date -= dt.timedelta(days=1)
            continue
        prev_scalars = _scalar_metrics_map(prev_env)
        if prev_scalars != today_scalars:
            return prev_env, look_date, skipped
        # Identical-scalars duplicate — walk past it.
        skipped.append(look_date.isoformat())
        look_date -= dt.timedelta(days=1)
    return None, None, skipped


def _load_unl_snapshot_for_date(cur, date: dt.date) -> Optional[dict]:
    """Read one unl_snapshot payload for the given date, or None."""
    cur.execute(
        "SELECT payload FROM unl_snapshots WHERE snapshot_date = %s "
        "ORDER BY fetched_at_iso DESC LIMIT 1",
        (date,),
    )
    row = cur.fetchone()
    if not row:
        return None
    payload = row[0]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return payload


def _unl_validator_set(payload: Optional[dict]) -> set[str]:
    """Extract the set of validator public keys from a UNL snapshot payload.
    Returns empty set if payload shape unfamiliar."""
    if not isinstance(payload, dict):
        return set()
    # Various UNL formats — try common shapes. Drop blank/empty keys: a
    # payload entry with no validation_public_key must NEVER become an empty
    # string in the set (bug 2026-09-27: an unkeyed entry injected '' into the
    # set, so the daily diff manufactured a phantom '' added/removed every day
    # — surfaced on the homepage as "UNL: 1 validator removed" with an empty
    # preview, no real list change behind it).
    for key in ("validators", "public_validation_keys", "pubkeys"):
        vals = payload.get(key)
        if isinstance(vals, list):
            out = set()
            for v in vals:
                k = v if isinstance(v, str) else (v.get("validation_public_key") or v.get("pubkey") or "")
                k = (k or "").strip()
                if k:
                    out.add(k.upper())
            return out
    return set()


def _plain_english_scalar_line(metric_name: str, before: float, after: float,
                                metric_type: str) -> str:
    """Charlie ruling 2026-09-08: strip and /changes body both lead with
    plain-English "grew by / shrank by" (USD) or "rose by / fell by"
    (count) + rounded delta + percent + "— what this means" clause."""
    delta = after - before
    if not before:
        return f"{_SHORT_LABEL.get(metric_name, metric_name)}: appeared"
    pct = (delta / abs(before)) * 100
    up_verb, down_verb = _VERB_PAIR.get(metric_type, ("grew by", "shrank by"))
    verb = up_verb if delta > 0 else down_verb
    if metric_type == "usd":
        rounded = _fmt_rounded_usd(delta)
    else:
        rounded = _fmt_rounded_count(delta)
    sign = "+" if delta > 0 else "−"
    pct_str = f"({sign}{abs(pct):.2f}%)"
    lead = f"{_SHORT_LABEL.get(metric_name, metric_name)} {verb} {rounded} {pct_str}"
    up_clause, down_clause = _MEANING.get(metric_name, ("", ""))
    meaning = up_clause if delta > 0 else down_clause
    if meaning:
        return f"{lead} — {meaning}"
    return lead


_ET = ZoneInfo("America/New_York")

# Which chain a metric actually covers, where the short label alone doesn't
# say. Appended to the detail line so an XRPL-only figure can't be mistaken
# for a cross-chain one.
_CHAIN_SCOPE = {
    "rlusd_xrpl_supply": "XRPL only",
}


def _fmt_instant(unix_ts: Any) -> Optional[str]:
    """"9:00 PM ET Oct 4 (01:00 UTC Oct 5)" — Eastern first, UTC in parens.

    Why this exists: a signed leaf is taken at 21:00 ET, which is 01:00 UTC
    the NEXT day, so the leaf's own date is its WRITE date and sits one
    calendar day ahead of the evening whose value it carries. Naming the
    instants rather than the leaf dates is the only way to state the window
    without implying the wrong day.
    """
    if not unix_ts:
        return None
    utc = dt.datetime.fromtimestamp(int(unix_ts), dt.timezone.utc)
    et = utc.astimezone(_ET)
    return (f"{et.strftime('%-I:%M %p')} ET {et.strftime('%b')} {et.day} "
            f"({utc.strftime('%H:%M')} UTC {utc.strftime('%b')} {utc.day})")


def _fmt_as_of_et_first(iso_utc: Optional[str]) -> Optional[str]:
    """"Dec 31, 10:45 PM ET (2027-01-01 03:45 UTC)" — Eastern first, with the
    ET DATE, and the full UTC stamp in parentheses.

    Fix 3 (Charlie ruling 2026-11-03). The strip previously printed only
    "· 01:23 UTC", which reads as the middle of the night to a US reader
    when it is in fact the previous evening. ET is derived from the zone,
    never month arithmetic, so it stays correct across both DST switches.

    2027-01-01: the date was added because a bare time is read as TODAY. The
    strip shows the most recent daily envelope, which is up to ~24h old, so at
    9:17 PM ET a reader saw "10:45 PM ET" and took it for a stamp 1.5h in the
    future. An outside audit reported exactly that, alongside a ledger index
    ~23.6h behind. Not a clock bug -- a missing date qualifier on a
    stale-by-design summary.

    THE DATE IS DERIVED FROM THE TIMESTAMP, NOT FROM envelope["date"].
    header.date is the envelope's UTC label: for a run at 2027-01-01T03:45Z it
    reads "2027-01-01", while that instant is 10:45 PM ET on 2026-12-31.
    Pairing the UTC date with the ET time would misstate it by a full day --
    and changes_walker always fires between 00:00 and 05:00 UTC, so it would
    be wrong every single time. Same rule as the /cold-storage escrow labels:
    a date and a time shown together must describe one instant.

    The UTC side now carries its own date too, so the two clocks are
    self-describing rather than implying a shared calendar day.
    """
    if not iso_utc:
        return None
    try:
        utc = dt.datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc)
    except (ValueError, TypeError):
        return None
    et = utc.astimezone(_ET)
    et_day = f"{et.strftime('%b')} {et.strftime('%-d')}"
    return (f"{et_day}, {et.strftime('%-I:%M %p')} ET "
            f"({utc.strftime('%Y-%m-%d %H:%M')} UTC)")


def _detail_line(before: float, after: float, metric_type: str,
                 before_taken: Any = None, after_taken: Any = None,
                 metric_name: Optional[str] = None) -> str:
    """Exact before → after — never removed per Charlie's rule, just
    demoted from the headline. Homepage strip omits this; /changes
    page shows it below each headline.

    When both snapshot instants are known the line names them, because the
    leaf dates alone mislead — see _fmt_instant.
    """
    unit = "$" if metric_type == "usd" else ""
    b_at = _fmt_instant(before_taken)
    a_at = _fmt_instant(after_taken)
    if b_at and a_at:
        line = (f"was {unit}{_fmt_num(before)} at {b_at}, "
                f"now {unit}{_fmt_num(after)} at {a_at}")
    else:
        line = f"was {unit}{_fmt_num(before)}, now {unit}{_fmt_num(after)}"
    scope = _CHAIN_SCOPE.get(metric_name or "")
    if scope:
        line += f" \u2014 {scope}"
    return line


def _scalar_delta_line(name: str, label: str, prove_url: str,
                       before: Any, after: Any,
                       metric_type: str = "count",
                       before_taken: Any = None,
                       after_taken: Any = None) -> Optional[dict]:
    """Return a change dict for a scalar metric delta, or None if unchanged."""
    if before is None or after is None:
        if before != after:
            return {
                "category": _category_for_metric(name),
                "line": f"{label} {'appeared' if before is None else 'went missing'} "
                        f"(now={_fmt_num(after)}, was={_fmt_num(before)})",
                "before": before, "after": after,
                "prove_url": prove_url, "source": "signed_snapshot",
                "metric_name": name, "metric_type": metric_type,
            }
        return None
    if before == after:
        return None
    # Compute magnitude
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        delta = after - before
        # `line` = plain-English headline (Charlie ruling 2026-09-08).
        # `detail` = exact before → after, shown on /changes body,
        # available in JSON twin. Never removed — just not the headline.
        return {
            "category": _category_for_metric(name),
            "line": _plain_english_scalar_line(name, before, after, metric_type),
            "detail": _detail_line(before, after, metric_type,
                                   before_taken, after_taken, name),
            "before": before, "after": after, "delta": delta,
            "prove_url": prove_url, "source": "signed_snapshot",
            "metric_name": name, "metric_type": metric_type, "label": label,
        }
    return {
        "category": _category_for_metric(name),
        "line": f"{label}: {before} → {after}",
        "before": before, "after": after,
        "prove_url": prove_url, "source": "signed_snapshot",
        "metric_name": name, "metric_type": metric_type, "label": label,
    }


def _source_change_line(name: str, label: str, prove_url: str,
                        before_source: str, after_source: str) -> dict:
    """Plain source-changed notice (Charlie ruling 2026-10-01), emitted
    instead of a normal scalar delta line when the metric's extraction
    pipeline (envelope `source` field, base stripped of any parenthetical
    qualifier) differs between the two days being compared. `metric_type`
    is deliberately NOT 'usd'/'count' so build_strip can't slot it as a
    scalar delta and misrepresent a methodology change as a real move;
    it IS flagged as an anomaly (see _is_anomaly) so it still gets a strip
    slot instead of silently vanishing into quiet-day fill."""
    return {
        "category": _category_for_metric(name),
        "line": (f"{label}: data source changed ({before_source} → "
                 f"{after_source}) — today's day-over-day comparison is not "
                 f"reliable and is withheld. See /methodology."),
        "before_source": before_source, "after_source": after_source,
        "prove_url": prove_url, "source": "signed_snapshot",
        "metric_name": name, "metric_type": "source_change", "label": label,
    }


def _category_for_metric(name: str) -> str:
    """Map a signed-snapshot metric name to a top-level /changes category."""
    if name == "xrpl_validated_ledger_index":
        return "chain"
    if name.startswith("amm_"):
        return "amm"
    if name.startswith("mpt_"):
        return "mpt"
    if name == "rlusd_xrpl_supply":
        return "rlusd"
    if name.startswith("rwa_"):
        return "rwa"
    if name == "named_accounts_count":
        return "network"
    return "other"


def _registry_state_deltas(before: Optional[dict], after: Optional[dict]) -> list[dict]:
    """Diff the registry_state dict metric between two snapshots. Emits at
    most a handful of lines (row counts, taxonomy version, merkle root
    advance)."""
    if not before and not after:
        return []
    b = before or {}
    a = after or {}
    lines: list[dict] = []
    # Taxonomy version transition
    b_tax = b.get("taxonomy_version")
    a_tax = a.get("taxonomy_version")
    if b_tax and a_tax and b_tax != a_tax:
        lines.append({
            "category": "registry",
            "line": (f"Registry taxonomy bumped: {b_tax} → {a_tax} — "
                     f"the vocabulary curators can classify tokens against."),
            "before": b_tax, "after": a_tax,
            "prove_url": "/registry/taxonomy", "source": "signed_registry_snapshot",
        })
    # Merkle root advance is proof of new curator writes today
    b_mr = b.get("history_merkle_root_hex") or b.get("history_merkle_root")
    a_mr = a.get("history_merkle_root_hex") or a.get("history_merkle_root")
    if a_mr and b_mr and b_mr != a_mr:
        lines.append({
            "category": "registry",
            "line": f"Registry history merkle root advanced ({(a_mr or '')[:12]}…, prior {(b_mr or '')[:12]}…)",
            "before": (b_mr or "")[:16], "after": (a_mr or "")[:16],
            "prove_url": "/.well-known/registry/", "source": "signed_registry_snapshot",
        })
    # Row-count deltas
    b_counts = (b.get("row_counts") or {}) if isinstance(b.get("row_counts"), dict) else {}
    a_counts = (a.get("row_counts") or {}) if isinstance(a.get("row_counts"), dict) else {}
    for k in sorted(set(b_counts) | set(a_counts)):
        bv, av = b_counts.get(k) or 0, a_counts.get(k) or 0
        if bv != av:
            sign = "+" if av > bv else ""
            lines.append({
                "category": "registry",
                "line": f"Registry {k}: {_fmt_num(bv)} → {_fmt_num(av)} ({sign}{_fmt_num(av - bv)})",
                "before": bv, "after": av, "delta": av - bv,
                "prove_url": "/registry/taxonomy", "source": "signed_registry_snapshot",
                "metric_name": f"registry_{k}", "metric_type": "count",
                "label": f"Registry {k}",
            })
    return lines


def _chain_lineage_delta(before: Optional[dict], after: Optional[dict]) -> list[dict]:
    """Chain-of-snapshots proof events — leaf advance, chain root change,
    fingerprint (never should change; if it does, it's a paging event)."""
    if not after:
        return []
    lines: list[dict] = []
    b = before or {}
    a = after
    # leaf_index MUST advance by exactly 1 per day; call it out explicitly
    b_leaf = b.get("leaf_index")
    a_leaf = a.get("leaf_index")
    if a_leaf is not None:
        if b_leaf is None:
            lines.append({
                "category": "chain",
                "line": f"Signed-snapshot chain leaf #{a_leaf} written",
                "before": None, "after": a_leaf,
                "prove_url": "/.well-known/snapshots/", "source": "signed_snapshot",
            })
        elif a_leaf - b_leaf == 1:
            lines.append({
                "category": "chain",
                "line": f"Signed-snapshot chain advanced: leaf #{b_leaf} → #{a_leaf}",
                "before": b_leaf, "after": a_leaf,
                "prove_url": "/.well-known/snapshots/", "source": "signed_snapshot",
            })
        elif a_leaf - b_leaf != 1:
            # Charlie ruling 2026-09-08: no ops language on a public
            # page. What happened + what we're doing + where to read
            # more. No internal component names.
            lines.append({
                "category": "chain",
                "line": (f"⚠ The signed-snapshot chain skipped from leaf "
                         f"#{b_leaf} to #{a_leaf} (expected +1). "
                         f"We're investigating — see /methodology."),
                "detail": f"leaf {b_leaf} → {a_leaf}",
                "before": b_leaf, "after": a_leaf,
                "prove_url": "/methodology", "source": "signed_snapshot",
            })
    # Signing pubkey fingerprint change = key rotation event
    b_fp = b.get("signing_pubkey_fingerprint")
    a_fp = a.get("signing_pubkey_fingerprint")
    if b_fp and a_fp and b_fp != a_fp:
        lines.append({
            "category": "chain",
            "line": (f"⚠ Our signing key was rotated. Verify the new key "
                     f"before trusting today's snapshot — see /methodology."),
            "detail": f"fingerprint {b_fp} → {a_fp}",
            "before": b_fp, "after": a_fp,
            "prove_url": "/methodology", "source": "signed_snapshot",
        })
    return lines


# Raw signed-list URLs so a reader can decode the before/after themselves.
# Keyed by the unl_snapshots `source` value.
_UNL_RAW_URLS = {
    "ripple": "https://vl.ripple.com/",
    "xrplf": "https://unl.xrpl.foundation/",
}


def _unl_seq(payload: Optional[dict]):
    """Signed-list sequence from a UNL snapshot payload, or None."""
    if not isinstance(payload, dict):
        return None
    return payload.get("sequence")


def _unl_delta(before: Optional[dict], after: Optional[dict],
               source: Optional[str] = None) -> list[dict]:
    """UNL validator churn between two signed-list snapshots.

    TRUTH GATE (Charlie 2026-09-27): a UNL change item is emitted ONLY when a
    real signed-list transition is provable — i.e. the sequence actually
    changed between before/after AND we can name the added/removed validator
    key(s). No sequence change, or an empty key set, => NOTHING is emitted.
    This closes the 2026-09-27 phantom-removal bug where an empty-string key
    and/or a same-sequence re-sign produced a daily "1 validator removed" line
    with no evidence a reader could check.
    """
    b_set = _unl_validator_set(before)
    a_set = _unl_validator_set(after)
    if not a_set and not b_set:
        return []
    added = sorted(a_set - b_set)
    removed = sorted(b_set - a_set)
    if not added and not removed:
        return []

    # Require a captured before/after sequence AND a real sequence change.
    b_seq = _unl_seq(before)
    a_seq = _unl_seq(after)
    if b_seq is None or a_seq is None:
        # No captured before/after sequence -> we cannot prove a transition.
        return []
    if str(b_seq) == str(a_seq):
        # Same signed-list sequence: any set difference here is a parse/data
        # artifact, not a real list change. A genuine add/remove bumps the
        # sequence. Emit nothing.
        return []

    raw_url = _UNL_RAW_URLS.get((source or "").lower())
    # Charlie ruling 2026-09-08 evening: readers don't run a node.
    UNL_MEANING = " — the default list of validators the network trusts."
    lines: list[dict] = []

    def _item(kind: str, keys: list[str]) -> dict:
        preview = ", ".join(v[:10] + "…" for v in keys[:3])
        rest = f" (+{len(keys) - 3} more)" if len(keys) > 3 else ""
        item = {
            "category": "unl",
            "line": f"UNL: {len(keys)} validator(s) {kind} ({preview}{rest}){UNL_MEANING}",
            "before": removed or None,
            "after": added or None,
            # Proof payload so the item can be checked, not just claimed.
            "unl_source": source,
            "before_sequence": b_seq,
            "after_sequence": a_seq,
            "validator_keys": keys,
            "raw_list_url": raw_url,
            "prove_url": "/network",
            "source": "unl_snapshot",
        }
        return item

    if added:
        lines.append(_item("added", added))
    if removed:
        lines.append(_item("removed", removed))
    return lines


# ---------------------------------------------------------------------------
# Amendment activations (Charlie 2026-10-07)
#
# Source: amendment_majority_history.enabled_* — stamped by
# scripts/amendment_majority_walker.py the first time our own node shows an
# amendment's hash in the ledger's Amendments array (i.e. the 14-day majority
# window completed and the amendment turned on). An activation is the
# strongest "real, provable transition" this feed has: one row, one ledger,
# one timestamp, verifiable on /amendments/<date>. Emit one item per
# activation whose enabled instant falls inside the day's leaf-to-leaf
# window; emit nothing otherwise (the category then reads "No change").
# ---------------------------------------------------------------------------

def _load_enabled_amendments(cur) -> list[dict]:
    """Every history row that carries an enabled_* stamp. Best-effort: any
    error (older schema, cursor without fetchall) returns [] so the feed
    never fails to build because of this emitter."""
    try:
        cur.execute(
            "SELECT amendment_name, amendment_hash, enabled_iso, "
            "enabled_seen_ledger, majority_close_iso "
            "FROM amendment_majority_history "
            "WHERE enabled_iso IS NOT NULL "
            "ORDER BY enabled_iso ASC, amendment_name ASC",
            (),
        )
        rows = cur.fetchall() or []
    except Exception:  # noqa: BLE001 — render-killer rule
        return []
    out = []
    for r in rows:
        try:
            out.append({
                "name": r[0], "hash": r[1], "enabled_iso": r[2],
                "enabled_seen_ledger": r[3], "majority_close_iso": r[4],
            })
        except Exception:  # noqa: BLE001
            continue
    return out


def _iso_to_unix(iso: Any) -> Optional[int]:
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return int(d.timestamp())
    except ValueError:
        return None


def _load_escrow_month_totals(cur, date: dt.date) -> Optional[dict]:
    """Totals for the UTC month `date` falls in, from escrow_unlock_events.

    MUST be called inside build_changes_for_date's `with conn.cursor()`
    block. The delta assembly further down sits at function-body
    indentation -- outside that scope -- and calling a cursor there is
    exactly the bug that made 2026-11-03 render "Comparison unavailable" on
    a day with 7 real changes. So this loads, and _escrow_release_deltas()
    stays pure.

    Deliberately NOT added to _PRODUCER_INPUTS: a monthly release exists on
    one day a month, so requiring it would make every other day report
    inputs_missing and suppress the whole strip. This is enrichment, not an
    input the diff depends on.
    """
    try:
        cur.execute(
            "SELECT "
            "  COALESCE(SUM(amount_drops) FILTER (WHERE tx_type='EscrowFinish'),0), "
            "  COALESCE(SUM(amount_drops) FILTER (WHERE tx_type='EscrowCreate'),0), "
            "  COUNT(*) "
            "  FROM escrow_unlock_events "
            " WHERE unlock_month = date_trunc('month', %s::date)",
            (date,),
        )
        row = cur.fetchone()
    except Exception:  # noqa: BLE001 -- enrichment must never break the build
        return None
    if not row or not row[2]:
        return None
    return {"released_drops": int(row[0]), "re_escrowed_drops": int(row[1]),
            "tx_count": int(row[2])}


def _escrow_release_deltas(totals: Optional[dict], date: dt.date) -> list[dict]:
    """Pure. One line on the 1st of a UTC month reporting that month's
    realized escrow release, linking to the /cold-storage history.

    Fires only on day 1 because the cohort unlock executes at 00:00:1x UTC
    on the 1st; on any other day there is no release to announce and the
    category reports no change. Net is released minus re-escrowed and is
    NOT clamped: a month where the cohort re-locked more than it released
    is a real outcome and is labelled as such.
    """
    if date.day != 1 or not totals:
        return []
    rel = totals["released_drops"] / 1_000_000
    re_esc = totals["re_escrowed_drops"] / 1_000_000
    net = rel - re_esc
    if rel <= 0 and re_esc <= 0:
        return []
    if net >= 0:
        line = (f"Escrow: {rel:,.0f} XRP released, {re_esc:,.0f} re-escrowed "
                f"— net {net:,.0f} XRP into circulation.")
    else:
        line = (f"Escrow: {rel:,.0f} XRP released, {re_esc:,.0f} re-escrowed "
                f"— net {abs(net):,.0f} XRP re-locked.")
    return [{
        "category": "escrow",
        "line": line,
        "detail": (f"Observed from {totals['tx_count']} escrow transactions "
                   f"by the tracked Ripple accounts this month."),
        "prove_url": "/cold-storage#monthly-release-history",
        "source": "escrow_unlock_events",
        "metric_name": "escrow_month_net_released_xrp",
        "metric_type": "count",
    }]


def _amendment_enabled_deltas(rows: list[dict], before_taken: Any,
                              after_taken: Any) -> list[dict]:
    """Pure. One item per amendment whose enabled instant satisfies
    before_taken < enabled <= after_taken (unix seconds; the previous distinct
    leaf and today's leaf). With no previous leaf the window is the 24h
    ending at today's leaf. No today leaf -> nothing (can't place a window).
    Sorted by enabled time, so two activations on one day (the Friday
    case) appear in ledger order."""
    if not after_taken:
        return []
    end = int(after_taken)
    start = int(before_taken) if before_taken else end - 86400
    items: list[dict] = []
    for r in sorted(rows or [], key=lambda x: (_iso_to_unix(x.get("enabled_iso")) or 0,
                                               x.get("name") or "")):
        when = _iso_to_unix(r.get("enabled_iso"))
        if when is None or not (start < when <= end):
            continue
        name = r.get("name") or (str(r.get("hash") or "")[:8] + "…")
        ledger = r.get("enabled_seen_ledger")
        ledger_txt = f"{int(ledger):,}" if ledger else "unknown"
        when_txt = _fmt_instant(when)
        utc_day = dt.datetime.fromtimestamp(when, dt.timezone.utc).date().isoformat()
        reached_unix = _iso_to_unix(r.get("majority_close_iso"))
        detail = (f"Majority reached {_fmt_instant(reached_unix)}; the 14-day window "
                  f"completed and the amendment is live on mainnet."
                  if reached_unix else
                  "The 14-day majority window completed and the amendment is live on "
                  "mainnet.")
        items.append({
            "category": "amendments",
            "line": (f"Amendment enabled: {name} is live on mainnet — recorded by our "
                     f"node at ledger {ledger_txt}, {when_txt}."),
            "detail": detail,
            "before": "majority (14-day window)",
            "after": "enabled",
            "amendment_name": r.get("name"),
            "amendment_hash": r.get("hash"),
            "enabled_iso": r.get("enabled_iso"),
            "enabled_seen_ledger": ledger,
            "majority_close_iso": r.get("majority_close_iso"),
            # metric_type outside usd/count so build_strip never ranks it as a
            # scalar delta; _is_anomaly() slots it on the strip by category.
            "metric_type": "amendment_enabled",
            "prove_url": f"/amendments/{utc_day}",
            "source": "amendment_majority_history",
        })
    return items


# The three producers build_changes_for_date diffs. Each entry is
# (label, table, date_column, written_column). A producer whose row for
# `date` does not exist yet -- or was written AFTER this build started --
# cannot have been compared, so emitting "no change" for it would be a
# false statement rather than a quiet day.
# NOTE on the registry entry: changes_walker's plist comment calls this
# producer "registry_state", but there is NO registry_state table -- that is
# the name of the dict METRIC inside the signed envelope
# (_registry_state_deltas diffs it). The actual producer row lives in
# signed_registry_snapshots, and its date column is snapshot_date_utc, not
# snapshot_date. Verified against information_schema before wiring this up;
# guessing "registry_state" would have made the assertion fail-safe on every
# single build and permanently replaced the strip with "comparison
# unavailable".
_PROBE_SAVEPOINT = "changes_input_probe"

_PRODUCER_INPUTS = (
    ("signed_snapshot", "signed_snapshots", "snapshot_date"),
    ("unl_snapshot", "unl_snapshots", "snapshot_date"),
    ("signed_registry_snapshot", "signed_registry_snapshots",
     "snapshot_date_utc"),
)

# Which categories each producer actually feeds (2026-11-13).
#
# WHY THIS EXISTS. `comparable` used to be `not inputs_missing` -- any one
# missing producer voided the WHOLE envelope, and build_strip then replaced
# every slot with "Comparison unavailable: we have no prior-day snapshot".
# On 2026-11-11 and 2026-11-12 that fired because `unl_snapshot` had not
# written yet (it was a drifting StartInterval job landing ~4h after its
# consumer), and the homepage told readers there was nothing to compare
# while the SAME envelope carried 7 correctly-derived changes and named its
# prev_snapshot_date. /changes listed all 7; the strip said none. The box
# contradicted the page it linked to.
#
# A missing UNL row cannot invalidate an AMM TVL delta. Only the leaf that
# the diff is computed FROM can do that.
class _Basis:
    """Sentinel: this producer IS the comparison basis.

    A plain `None` cannot be used here. `dict.get()` returns None for an
    UNKNOWN key too, so a producer added to _PRODUCER_INPUTS without a
    category entry would read as the basis and silently void every
    envelope -- reintroducing the exact all-or-nothing failure this map
    exists to remove. Caught by test_unknown_producer_is_not_treated_as_basis.
    """
    def __repr__(self):  # pragma: no cover - debugging aid
        return "<comparison basis>"


_BASIS = _Basis()

_PRODUCER_CATEGORIES = {
    # signed_snapshot is the comparison BASIS, not one category among
    # several: every scalar metric is diffed out of this leaf. Missing it
    # means nothing can be compared, so it alone sets comparable=False.
    "signed_snapshot": _BASIS,
    "unl_snapshot": ("unl",),
    "signed_registry_snapshot": ("registry",),
}


def _categories_unavailable(inputs_missing: list[str]) -> list[str]:
    """Categories we cannot speak to, given which producers are missing.

    Returns [] when the only missing producer is the basis -- in that case
    nothing is comparable at all and `comparable` carries the message, so
    listing categories would imply the rest were fine.
    """
    out: list[str] = []
    for label in inputs_missing:
        cats = _PRODUCER_CATEGORIES.get(label)
        # basis -> comparable carries it; unknown -> claim nothing, but the
        # label still shows in inputs_missing and diff_suspect_reason.
        if cats is _BASIS or not cats:
            continue
        for c in cats:
            if c not in out:
                out.append(c)
    return out


def _basis_missing(inputs_missing: list[str]) -> bool:
    """True when the leaf the diff is computed from is absent."""
    return any(_PRODUCER_CATEGORIES.get(l) is _BASIS for l in inputs_missing)


def _assert_producer_inputs(cur, date: dt.date) -> list[str]:
    """Return the labels of producers with no row for `date`.

    Empty list means every input was present and a zero result is a real
    observation. A non-empty list means the build raced its producers and
    any "no change" conclusion is unsupported.

    Deliberately fails SAFE: a table that cannot be queried at all counts as
    missing, because an unreadable input is also an uncompared one.
    """
    missing: list[str] = []
    for label, table, date_col in _PRODUCER_INPUTS:
        # Each probe gets its OWN SAVEPOINT so that a failure here cannot
        # poison the caller's transaction, and -- just as important -- so a
        # transaction already broken by an EARLIER unrelated query cannot
        # make every probe report "missing" and manufacture a false
        # "Comparison unavailable". Rolling back to the savepoint restores a
        # usable transaction either way.
        try:
            cur.execute(f"SAVEPOINT {_PROBE_SAVEPOINT}")
        except Exception:  # noqa: BLE001 -- no savepoint support/txn broken
            pass
        try:
            cur.execute(
                f"SELECT 1 FROM {table} WHERE {date_col} = %s LIMIT 1", (date,)
            )
            if cur.fetchone() is None:
                missing.append(label)
            try:
                cur.execute(f"RELEASE SAVEPOINT {_PROBE_SAVEPOINT}")
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 -- unreadable == uncompared
            missing.append(label)
            try:
                cur.execute(f"ROLLBACK TO SAVEPOINT {_PROBE_SAVEPOINT}")
            except Exception:  # noqa: BLE001
                pass
    return missing


def build_changes_for_date(date: dt.date, *, pg_connect=None) -> dict:
    """Build a /changes envelope for `date` by diffing today's snapshot
    against yesterday's. Fails soft when yesterday's snapshot is missing —
    the envelope still renders with 'first day of chain' semantics."""
    if pg_connect is None:
        import db as _db
        pg_connect = _db.pg_connect

    with pg_connect() as conn:
        with conn.cursor() as cur:
            # 2026-11-03 FIX: run the producer probe FIRST, inside this
            # cursor's scope, and carry the result forward.
            #
            # The original placement was next to the suspect_reason block
            # further down -- which is at function-body indentation, OUTSIDE
            # both `with` blocks. By then `cur` and `conn` are CLOSED, so
            # every probe query raised, the fail-safe marked all three
            # producers missing, and a day with 7 real changes rendered as
            # "Comparison unavailable". A fail-safe that fires on a closed
            # handle is worse than no guard: it hides real data.
            #
            # It was NOT an aborted transaction. That was the first theory
            # and it is disproved: _load_enabled_amendments() returns 3 rows
            # cleanly and `SELECT 1` still works after it. The bug was scope,
            # not transaction state.
            inputs_missing = _assert_producer_inputs(cur, date)
            today = _load_envelope_for_date(cur, date)
            # 2026-09-11 fix: walk back to previous DISTINCT snapshot so
            # duplicate-metric days (two signed_snapshot fires with no
            # source-data change) don't produce exact-zero-delta envelopes.
            if today:
                yesterday, prev_date, skipped_dup_dates = _find_previous_distinct_envelope(cur, today, date)
            else:
                yesterday, prev_date, skipped_dup_dates = None, date - dt.timedelta(days=1), []
            today_unl = _load_unl_snapshot_for_date(cur, date)
            yesterday_unl = _load_unl_snapshot_for_date(cur, prev_date) if prev_date else None
            # 2026-10-07 (Charlie): amendments that turned ON inside this
            # window. Read here, inside the same connection; filtered in
            # Python by _amendment_enabled_deltas below.
            enabled_rows = _load_enabled_amendments(cur) if today else []
            # Loaded HERE, inside the cursor scope; differed purely below.
            escrow_month = _load_escrow_month_totals(cur, date)

    changes: list[dict] = []
    categories_no_change: list[str] = []

    if today is None:
        # No snapshot for this date at all — bail with an empty envelope
        return {
            "date": date.isoformat(),
            "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "changes": [],
            "categories_no_change": ["all"],
            "disclosure": DISCLOSURE + (
                f" No signed_snapshot for {date.isoformat()} was found — the chain "
                "did not fire that day or the walker was down. See /health."
            ),
        }

    # Chain lineage delta
    changes.extend(_chain_lineage_delta(yesterday, today))

    # Scalar metric diffs — one line per changed metric
    for name, label, prove, mtype in _SCALAR_METRICS:
        b = _metric_by_name(yesterday, name) if yesterday else None
        a = _metric_by_name(today, name)
        # 2026-10-01 fix (Charlie): a scalar metric's own extraction
        # pipeline is named by its `source` string in the envelope (e.g.
        # 'amm_ranked.json' vs 'amm_ranked_finished.json'). The 2026-09-11
        # duplicate-suppression only catches a byte-identical scalar — it
        # does NOT catch a baseline that is numerically distinct but wrong
        # (a leaf that caught a resumable walker pass mid-run records a
        # true-at-that-instant but badly incomplete value). If the source
        # base changed between the two days being compared, the normal
        # delta line would report a fabricated jump (or drop) that is
        # really just a measurement-method change. Suppress the delta and
        # emit one plain source-changed notice instead.
        b_src_base = _source_base(_metric_source_by_name(yesterday, name)) if yesterday else None
        a_src_base = _source_base(_metric_source_by_name(today, name))
        if (yesterday is not None and b is not None and a is not None
                and b_src_base and a_src_base and b_src_base != a_src_base):
            changes.append(_source_change_line(name, label, prove, b_src_base, a_src_base))
            continue
        line = _scalar_delta_line(
            name, label, prove, b, a, metric_type=mtype,
            before_taken=(yesterday or {}).get("snapshot_taken_unix"),
            after_taken=(today or {}).get("snapshot_taken_unix"))
        if line:
            changes.append(line)

    # Registry_state delta
    b_reg = _metric_by_name(yesterday, "registry_state") if yesterday else None
    a_reg = _metric_by_name(today, "registry_state")
    changes.extend(_registry_state_deltas(b_reg, a_reg))
    if not any(c["category"] == "registry" for c in changes):
        categories_no_change.append("registry")

    # UNL churn
    changes.extend(_unl_delta(yesterday_unl, today_unl))
    if not any(c["category"] == "unl" for c in changes):
        categories_no_change.append("unl")

    # Amendment activations (Charlie 2026-10-07): an amendment whose
    # enabled_iso falls inside this day's leaf-to-leaf window (previous
    # distinct leaf's snapshot_taken_unix < enabled <= today's) is a real,
    # provable transition recorded by the majority walker from our own
    # node. Otherwise the category stays "no change".
    changes.extend(_amendment_enabled_deltas(
        enabled_rows,
        (yesterday or {}).get("snapshot_taken_unix") if yesterday else None,
        (today or {}).get("snapshot_taken_unix")))
    if not any(c["category"] == "amendments" for c in changes):
        categories_no_change.append("amendments")

    # Monthly escrow release (2026-11-04). Only the 1st of a UTC month can
    # carry one; every other day reports no change.
    changes.extend(_escrow_release_deltas(escrow_month, date))
    # Deliberately NOT appended to categories_no_change (owner ruling
    # 2026-11-04). A monthly release exists on one day in thirty, so "Escrow:
    # no change today" would be true-but-useless noise on the other 29 and
    # would occupy a homepage slot that a real change should have. On a
    # non-release day the category simply does not render.

    # v2 slots — explicitly flag what we don't cover yet
    for missing in ("whales", "curator_decisions"):
        if missing not in categories_no_change:
            categories_no_change.append(missing)

    # If no scalar-metric change fired, mark those quiet categories
    scalar_categories_seen = {c["category"] for c in changes if c["source"] == "signed_snapshot"}
    for cat in ("amm", "mpt", "rlusd", "rwa", "network"):
        if cat not in scalar_categories_seen and cat not in categories_no_change:
            categories_no_change.append(cat)

    # 2026-09-11 fix: zero-scalar-delta suspect guard. If today's snapshot
    # produced NO scalar changes AND we didn't find a distinct-previous
    # (or the only "changes" are the always-present chain/ledger-index
    # heartbeats), that's the exact-zero-deltas signature Charlie flagged
    # 2026-09-11 morning ("AMM: no change today / MPT: no change today /
    # RWA: no change today" on a day AMM TVL had actually moved). Mark as
    # SUSPECT rather than confidently publishing "no change" — a reader
    # should see "diff suspect" and know we didn't confirm zero motion.
    # 2026-11-03 ROOT-CAUSE GUARD (Charlie ruling): assert the three
    # producers were actually WRITTEN BEFORE this build ran. The 11-02/11-03
    # zero-change outage was not a diff bug -- the diff was fine. A
    # UTC-drifting consumer (changes_walker, StartInterval 86400, landing
    # 01:23 UTC) overtook its ET-pinned producers when DST ended on Nov 1:
    # signed_snapshot fires 21:00 ET, which moved from 01:00 UTC to 02:00
    # UTC, so the leaf landed 37 min AFTER the diff. The builder read a day
    # whose inputs did not exist yet and confidently published
    # "no change today" across AMM/MPT/RWA for two days.
    #
    # Scheduling alone cannot fix this: unl_snapshot is StartInterval 86400
    # and drifts, so no fixed slot can be guaranteed to sit after it, and
    # the March switch would re-break any ET ordering. This assertion is the
    # durable guard -- it makes "we could not compare" a FIRST-CLASS state
    # that is never rendered as "no change".
    scalar_change_count = sum(1 for c in changes if c.get("metric_type") in ("usd", "count"))
    suspect_reason = None
    if inputs_missing:
        suspect_reason = (
            "inputs not yet written when this build ran: "
            + ", ".join(inputs_missing)
            + (" — cannot distinguish 'no change' from 'nothing to compare'."
               if _basis_missing(inputs_missing)
               else " — affects only: "
                    + ", ".join(_categories_unavailable(inputs_missing))
                    + "; other categories compared normally.")
        )
    if scalar_change_count == 0 and not suspect_reason:
        if prev_date is None and skipped_dup_dates:
            suspect_reason = (
                f"walked back {len(skipped_dup_dates)} day(s) "
                f"({', '.join(skipped_dup_dates)}) — all had identical scalars to today; "
                "no distinct previous snapshot within lookback window."
            )
        elif yesterday and prev_date and prev_date == (date - dt.timedelta(days=1)):
            # We diffed against calendar-yesterday and got zero. Not
            # duplicate-suppression path — could be legitimately quiet, but
            # 5 of 5 scalar metrics all-zero on a live chain is unusual.
            # Mark suspect if EVERY scalar metric matched exactly.
            today_scalars = _scalar_metrics_map(today)
            yesterday_scalars = _scalar_metrics_map(yesterday)
            if today_scalars and today_scalars == yesterday_scalars:
                suspect_reason = (
                    "all 5 scalar metrics identical between today's snapshot "
                    "and yesterday's — data-source silence suspect."
                )

    return {
        "date": date.isoformat(),
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "changes": changes,
        # When inputs are missing we must NOT claim per-category silence --
        # but only for the categories those producers actually feed. A
        # missing UNL row says nothing about AMM TVL.
        "categories_no_change": (
            [] if _basis_missing(inputs_missing)
            else [c for c in categories_no_change
                  if c not in _categories_unavailable(inputs_missing)]
        ),
        # Categories we cannot speak to this build. Empty when the basis
        # itself is missing, because then `comparable` carries the message.
        "categories_unavailable": _categories_unavailable(inputs_missing),
        "prev_snapshot_date": prev_date.isoformat() if prev_date else None,
        "prev_skipped_duplicate_dates": skipped_dup_dates,
        "diff_suspect_reason": suspect_reason,
        # Auditability (fix 1): record the BASIS, not just the output, so a
        # zero can be checked after the fact instead of taken on trust.
        "inputs_missing": inputs_missing,
        # Comparable means "we had a leaf to diff FROM", not "every
        # producer wrote". A missing side-category producer leaves the
        # comparison intact and is reported via categories_unavailable.
        "comparable": not _basis_missing(inputs_missing),
        "disclosure": DISCLOSURE,
    }


CHANGES_DIR = os.path.join(HERE, "changes")


def write_changes_file(date: dt.date, envelope: dict) -> str:
    """Write the envelope to changes/YYYY-MM-DD.json (creates dir if missing)."""
    os.makedirs(CHANGES_DIR, exist_ok=True)
    path = os.path.join(CHANGES_DIR, f"{date.isoformat()}.json")
    with open(path, "w") as f:
        json.dump(envelope, f, indent=2, sort_keys=False)
        f.write("\n")
    return path


def _is_anomaly(c: dict) -> bool:
    """Anomaly = something worth flagging vs the daily heartbeat.
    Charlie ruling 2026-09-08: chain discontinuity, signing-key rotation,
    amendment status change, UNL churn, taxonomy bump."""
    line = c.get("line", "") or ""
    cat = c.get("category")
    if line.startswith("⚠"):        # chain discontinuity, key rotation
        return True
    if c.get("metric_type") == "source_change":  # 2026-10-01: methodology
        return True                                # change, not a real move
    if cat == "unl":
        return True
    if cat == "registry" and "taxonomy" in line.lower():
        return True
    # amendment activation (2026-10-07): emitted by _amendment_enabled_deltas
    if cat == "amendments":
        return True
    return False


def _is_routine_heartbeat(c: dict) -> bool:
    """Routine daily 'we wrote today' proofs — chain leaf advance,
    registry merkle root advance. Never slot; live in header/page body."""
    line = c.get("line", "") or ""
    if line.startswith("Signed-snapshot chain advanced"):
        return True
    if line.startswith("Registry history merkle root advanced"):
        return True
    return False


def _scalar_floor_check(c: dict) -> tuple[bool, str]:
    """Return (qualifies, reason_when_below). Charlie ruling 2026-09-08:
        USD:   |Δ| ≥ max($10,000, 0.1% × prior)
        count: |Δ| ≥ 10 units AND |Δ%| ≥ 1%
    """
    mtype = c.get("metric_type")
    b, a = c.get("before"), c.get("after")
    if mtype not in ("usd", "count"):
        return (False, "not a scalar metric")
    if not isinstance(b, (int, float)) or not isinstance(a, (int, float)):
        return (False, "non-numeric delta")
    if not b:
        return (False, "zero prior value")
    delta = a - b
    abs_delta = abs(delta)
    pct = abs_delta / abs(b)
    if mtype == "usd":
        rel_floor = USD_PCT_FLOOR * abs(b)
        floor = max(USD_ABS_FLOOR, rel_floor)
        if abs_delta >= floor:
            return (True, "")
        # Human-readable reason (Charlie ruling 2026-09-08 evening —
        # exact voice match to his example: "(+$9, below the $10K floor)".
        # No Δ prefix, rounded dollars, comma before "below the".
        sign = "+" if delta > 0 else "−"
        rounded = _fmt_rounded_usd(abs_delta)
        if floor <= USD_ABS_FLOOR:
            return (False, f"{sign}{rounded}, below the $10K floor")
        return (False, f"{sign}{rounded}, below the "
                       f"{_fmt_rounded_usd(floor)} floor (0.1% × prior)")
    # count — same voice: "(−5, below the 10-unit / 1% floor)"
    if abs_delta >= COUNT_ABS_FLOOR and pct >= COUNT_PCT_FLOOR:
        return (True, "")
    sign = "+" if delta > 0 else "−"
    rounded = _fmt_rounded_count(abs_delta)
    return (False, f"{sign}{rounded}, below the 10-unit / 1% floor")


def _pct_signed(c: dict) -> float:
    """Signed % change for ranking; robust to zero prior."""
    b, a = c.get("before"), c.get("after")
    if not isinstance(b, (int, float)) or not isinstance(a, (int, float)) or not b:
        return 0.0
    return (a - b) / abs(b)


def _label_for_line(c: dict) -> str:
    """Short label for quiet-day fill ('AMM', 'RWA', 'MPT', ...)."""
    lab = c.get("label")
    if lab:
        # Strip the "(USD)" trailer and "total" filler for the fill text
        return (lab.replace(" total TVL (USD)", " TVL")
                    .replace(" total AUM (USD)", "")
                    .replace(" XRPL supply", " supply")
                    .replace(" total count", "")
                    .strip())
    return c.get("category", "").upper()


def build_strip(envelope: dict, k: int = 3) -> dict:
    """Homepage strip data. Charlie ruling 2026-09-08 (scaled floor):
    header carries the heartbeat (ledger index + UTC time), slots go to
    anomalies (newest first) then scalar deltas that clear the floor
    (ranked by |%|), quiet-day fill for empty slots (below-floor category
    first, with reason). Chain-leaf + ledger-index advances never slot.

    Corrected items (Charlie 2026-09-27) never reach the homepage strip: an
    item flagged corrected / exclude_from_homepage is retained in the stored
    envelope for the record but is filtered out here so a known-wrong line
    (e.g. the phantom "validator removed") can't slot.
    """
    changes = [c for c in (envelope.get("changes") or [])
               if not c.get("exclude_from_homepage") and not c.get("corrected")]

    # Header: latest validated ledger index (from the ledger-index change if
    # present, else best-effort None so the template can render dashes).
    ledger_index = None
    for c in changes:
        if c.get("metric_name") == "xrpl_validated_ledger_index":
            ledger_index = c.get("after")
            break

    # Classify
    anomalies = [c for c in changes if _is_anomaly(c)]
    scalar_candidates = [c for c in changes
                         if c.get("metric_type") in ("usd", "count")
                         and c.get("metric_name") != "xrpl_validated_ledger_index"
                         and not _is_anomaly(c)]

    # Split scalars into qualifiers and below-floor
    qualifiers, below_floor = [], []
    for c in scalar_candidates:
        ok, reason = _scalar_floor_check(c)
        (qualifiers if ok else below_floor).append(
            dict(c, _below_floor_reason=reason) if not ok else c
        )
    qualifiers.sort(key=lambda c: abs(_pct_signed(c)), reverse=True)
    # Below-floor also ranked by |%| — the "biggest near-miss" is the most
    # informative quiet-day fill (2.91% RWA reads more interesting than a
    # 0.02% AMM-count drift).
    below_floor.sort(key=lambda c: abs(_pct_signed(c)), reverse=True)

    slots: list[dict] = []
    # Tier 1: anomalies (newest first — envelope already emits in a stable
    # deterministic order; we treat that as "newest first"). The
    # anomaly lines are pre-worded by the builder now (Charlie edit
    # 2026-09-08 evening: "what happened + what we're doing + where to
    # read more, no internal component names").
    for c in anomalies:
        if len(slots) >= k:
            break
        slots.append({
            "category": c.get("category"),
            "line": c.get("line"),
            "detail": c.get("detail"),
            "prove_url": c.get("prove_url"),
            "source": c.get("source"),
            "kind": "anomaly",
        })
    # Tier 2: scalar qualifiers by |%| — line already carries the
    # plain-English lead + "what this means" clause per Charlie's
    # ruling. detail carries the exact before → after for the /changes
    # body and JSON twin.
    for c in qualifiers:
        if len(slots) >= k:
            break
        slots.append({
            "category": c.get("category"),
            "line": c.get("line"),
            "detail": c.get("detail"),
            "prove_url": c.get("prove_url"),
            "source": c.get("source"),
            "kind": "scalar",
            "metric_name": c.get("metric_name"),
            "metric_type": c.get("metric_type"),
            "delta_pct": _pct_signed(c),
            # Same source the strip header already uses. An earlier draft
            # read snapshot_taken_unix here, which is a SIGNED-LEAF field —
            # build_strip receives the CHANGES envelope, which carries
            # generated_at_utc instead, so that key was silently always null.
            "as_of_utc": envelope.get("generated_at_utc"),
        })
    # Tier 3: quiet-day fill — below-floor categories first. Charlie
    # ruling 2026-09-08: "RWA: no material change today (+$9, below the
    # $10K floor)." — one sentence, same voice as the leads.
    for c in below_floor:
        if len(slots) >= k:
            break
        reason = c.get("_below_floor_reason", "below floor")
        prefix = _SHORT_LABEL.get(c.get("metric_name") or "",
                                   _label_for_line(c))
        slots.append({
            "category": c.get("category"),
            "line": f"{prefix}: no material change today ({reason}).",
            "prove_url": c.get("prove_url"),
            "source": c.get("source"),
            "kind": "quiet_day_below_floor",
            "metric_name": c.get("metric_name"),
        })
    # Tier 4: pure quiet-day fill (no candidate at all in a category)
    if len(slots) < k:
        seen_cats = {s.get("category") for s in slots}
        _CAT_LABEL = {
            "amm": "AMM", "mpt": "MPT", "rwa": "RWA", "rlusd": "RLUSD",
            "network": "Network", "registry": "Registry", "unl": "UNL",
            # Label kept for the real release line; "escrow" is absent from
            # the quiet-day tuple below on purpose, so it never fills a slot.
            "escrow": "Escrow",
        }
        for cat in ("amm", "mpt", "rwa", "rlusd", "network", "registry", "unl"):
            if len(slots) >= k:
                break
            if cat in seen_cats:
                continue
            slots.append({
                "category": cat,
                "line": f"{_CAT_LABEL.get(cat, cat.upper())}: no change today.",
                "prove_url": None,
                "source": None,
                "kind": "quiet_day_no_candidate",
            })
            seen_cats.add(cat)

    # Fix 2 (Charlie ruling 2026-11-03): "nothing to compare" is its own
    # state and must never render as "no change today". When the envelope
    # reports missing inputs, replace the quiet-day fill entirely -- a
    # reader seeing three "no change" lines on a day we never compared is
    # being told something false.
    # Read the basis verdict the builder recorded. Fall back to
    # recomputing it for envelopes stored before 2026-11-13, which carry
    # inputs_missing but no categories_unavailable.
    _missing = envelope.get("inputs_missing") or []
    _comparable = envelope.get("comparable")
    if _comparable is None:
        _comparable = not _basis_missing(_missing)
    _unavailable = envelope.get("categories_unavailable")
    if _unavailable is None:
        _unavailable = _categories_unavailable(_missing)

    if not _comparable:
        # The leaf we diff FROM is absent: nothing can be compared, so the
        # whole strip is replaced. This is the only case that earns it.
        slots = [{
            "category": "status",
            "line": "Comparison unavailable: we have no prior-day snapshot "
                    "to compare against.",
            "prove_url": "/changes",
            "source": None,
            "kind": "comparison_unavailable",
        }]
    elif _unavailable:
        # A side-category producer is missing. Drop ONLY its slots and let
        # the rest render -- suppressing everything here is what made the
        # homepage contradict /changes on 2026-11-11 and 11-12.
        slots = [sl for sl in slots if sl.get("category") not in _unavailable]

    return {
        "header": {
            "date": envelope.get("date"),
            "validated_ledger_index": ledger_index,
            "as_of_utc": envelope.get("generated_at_utc"),
        },
        # Charlie ruling 2026-09-08: one-line explainer under the header
        # for first-time visitors. Verbatim from the ruling.
        #
        # Fix 4 (2026-11-03): "the biggest things that moved" must not sit
        # above a box that reports nothing moving, or nothing comparable.
        "explainer": (
            None if not _comparable
            else "No changes detected in this window." if not changes
            else ("The biggest things that moved on the XRP Ledger "
                  "in the last 24 hours, measured from our own node. "
                  "Every line links to its proof.")),
        # Fix 3 support: hand the template an ET-first stamp.
        "as_of_display": _fmt_as_of_et_first(envelope.get("generated_at_utc")),
        "comparable": _comparable,
        "categories_unavailable": _unavailable,
        "slots": slots[:k],
        "total_changes": len(changes),
        "changes_url": f"/changes/{envelope.get('date')}" if envelope.get("date") else "/changes",
    }


# Backward-compat shim — the earlier significant_changes() name is kept
# so external callers (route canary, /changes template historically) still
# resolve while everything migrates to build_strip().
def significant_changes(envelope: dict, k: int = 3) -> list[dict]:
    return build_strip(envelope, k=k).get("slots", [])


if __name__ == "__main__":  # pragma: no cover
    # CLI: print today's envelope to stdout
    date = dt.date.today()
    if len(sys.argv) > 1:
        date = dt.date.fromisoformat(sys.argv[1])
    env = build_changes_for_date(date)
    print(json.dumps(env, indent=2, sort_keys=False))
