"""
Signed integrity snapshot — daily cryptographic commitment of headline metrics.

What this gives us that no other XRPL analytics product offers: every chart
xrpldashboard has ever shown becomes independently verifiable forever. A
visitor who screenshots a number today can, in March, fetch the signed
snapshot file for today's date, verify the Ed25519 signature against our
published public key, and prove we did not silently change the value.

Daily flow:
  1. Pull canonical metrics (ledger index, pool count + TVL, MPT count,
     watchlist totals) — small, deterministic, every reader can recompute
     these from public on-chain data plus our git-versioned methodology.
  2. Canonical-serialise into a leaf payload (sorted keys, no whitespace).
  3. SHA-256 the leaf → leaf_hash.
  4. Append leaf_hash to the append-only chain.json.
  5. Recompute Merkle root over the entire chain (Certificate-Transparency
     style: balanced binary tree, RFC 6962 hashing rules).
  6. Sign {date, leaf_payload, leaf_hash, chain_root, previous_root} with
     the Ed25519 private key.
  7. Write signed_snapshots/YYYY-MM-DD.json (date-deterministic name; same-
     day re-runs overwrite — the chain still extends correctly because we
     remove yesterday's leaf if it had this date before re-appending).

Why one global tree (not per-month): single canonical root commits every
historical snapshot in one number. A visitor verifying any past snapshot
only needs (a) the snapshot file, (b) the Merkle audit path, (c) today's
root, (d) our public key. Four artifacts, one verification flow.

Key custody: private key lives at ~/.config/xrpldashboard/snapshot_ed25519_enc.pem,
PEM-encoded, AES-256 encrypted with passphrase from $SIGNING_KEY_PASSPHRASE
(sourced by run_signed_snapshot.sh from ~/.config/xrpldashboard/env, same
pattern as DATABASE_URL). Public key is committed to the repo and pinned in
DNS TXT for triangulation.

Run modes:
  python3 signed_snapshot.py --generate-keys     # one-time keygen
  python3 signed_snapshot.py --print-pubkey      # show pubkey + DNS TXT draft
  python3 signed_snapshot.py                     # build + sign today's snapshot
  python3 signed_snapshot.py --dry-run           # build + sign, write nothing

TESTING RULE (Charlie, 2026-09-29): NEVER sign a test/pretend/fixture leaf with the
production key or passphrase. Use a throwaway Ed25519 keypair (--generate-keys into a
temp dir, or cryptography.Ed25519PrivateKey.generate()) and point the verifier at that
public key. Production signatures come only from the scheduled 21:00 ET launchd run.
  python3 signed_snapshot.py --verify YYYY-MM-DD # verify a stored snapshot file
"""

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.exceptions import InvalidSignature

from xrpl.clients import JsonRpcClient
from xrpl.models.requests import Ledger

# GAP-4 fix (Charlie ruling 2026-09-25): own-node-first as CODE default, not
# just env. The signing path commits the anchored metrics that the covenant
# says "originate from our own node" — so the DEFAULT must be our own node, with
# s1 an explicit LABELED fallback. Previously XRPL_NODE defaulted to
# s1.ripple.com; if a plist dropped the env var (the 2026-09-24 rwa=0 incident)
# the signer silently stamped s1-sourced metrics with no disclosure. Now:
#   OWN_NODE  = XRPL_LOCAL_NODE || XRPL_NODE (if it points at a LAN/loopback host)
#   S1_NODE   = labeled public fallback
# _resolve_signing_node() probes own-node health and returns (url, is_own,
# label) so every metric's source string names the ACTUAL node used.
_OWN_NODE = (
    os.environ.get("XRPL_LOCAL_NODE")
    or (os.environ.get("XRPL_NODE") or "")
    or "http://localhost:5005"
)
_S1_FALLBACK = os.environ.get("XRPL_PUBLIC_PRIMARY", "https://s1.ripple.com:51234")


def _is_own_node(url: str) -> bool:
    """True if url points at a LAN/loopback host (our own rippled), not public."""
    u = (url or "").lower()
    return (
        "192.168." in u or "10." in u.split("://")[-1][:3] or
        "127." in u or "localhost" in u or u.startswith("http://10.")
    )


def _resolve_signing_node():
    """Own-node-first with s1 labeled fallback. Returns (url, is_own, label).
    Probes the own node's server_state; only falls back to s1 if the own node
    is unreachable or not 'full'. A fallback on the SIGNING path is a loud
    disclosure event (logged), never silent — unlike the pre-GAP-4 default.
    """
    own = _OWN_NODE
    if own and _is_own_node(own):
        try:
            from xrpl.clients import JsonRpcClient as _JC
            from xrpl.models.requests import ServerInfo as _SI
            r = _JC(own).request(_SI())
            state = ((r.result or {}).get("info") or {}).get("server_state")
            if state == "full":
                return own, True, "own-node (LAN)"
            _sign_node_fallback_reason = f"own-node state={state}"
        except Exception as e:  # noqa: BLE001
            _sign_node_fallback_reason = f"own-node unreachable:{type(e).__name__}"
        try:
            import db as _db
            _db.write_walker_node_fallback("signed_snapshot", _sign_node_fallback_reason)
        except Exception:
            pass
        return _S1_FALLBACK, False, f"s1-fallback ({_sign_node_fallback_reason})"
    # env pointed at a non-LAN host — treat as public fallback, labeled honestly
    return (own or _S1_FALLBACK), False, "public-fallback (own-node not configured)"


# Back-compat: XRPL_NODE still resolves for any legacy reference, but the
# signing path uses _resolve_signing_node() so it can label the source.
XRPL_NODE = _OWN_NODE or _S1_FALLBACK
HERE = os.path.dirname(os.path.abspath(__file__))

# Public artefacts (committed to the repo so anyone can verify offline)
PUBKEY_PEM_PATH = os.path.join(HERE, "snapshot_pubkey.pem")
PUBKEY_FP_PATH = os.path.join(HERE, "snapshot_pubkey_fingerprint.txt")
SNAPSHOTS_DIR = os.path.join(HERE, "signed_snapshots")
CHAIN_PATH = os.path.join(SNAPSHOTS_DIR, "chain.json")

# Private artefact (lives in the per-user config dir, not the repo)
SECRETS_DIR = os.path.join(os.path.expanduser("~"), ".config", "xrpldashboard")
PRIVKEY_ENC_PATH = os.path.join(SECRETS_DIR, "snapshot_ed25519_enc.pem")

# Sources for canonical metrics. Kept narrow on v1 — anything we can't
# verify from a public artefact today gets added in a future schema_version.
AMM_RANKED_PATH = os.path.join(HERE, "amm_ranked.json")
# Only a completed rank_amms.py pass ever writes this path (atomically).
# The signer must never read AMM_RANKED_PATH directly — it live-fills
# during an in-progress pass. (Charlie 2026-10-01, AMM leaf undercount bug.)
AMM_RANKED_FINISHED_PATH = os.path.join(HERE, "amm_ranked_finished.json")
# Sidecar written ONLY alongside a promoted finished copy, holding THAT
# pass's finished_at. Never read amm_rank_state.json for as_of — its
# finished_at is blank for the ~2.5h/night a pass is running, which is
# exactly when the leaf signs (Charlie 2026-10-01 ruling).
AMM_RANKED_FINISHED_META_PATH = os.path.join(HERE, "amm_ranked_finished_meta.json")
NAMED_ACCOUNTS_PATH = os.path.join(HERE, "named_accounts.json")
CLAIMS_YAML_PATH = os.path.join(HERE, "CLAIMS.yaml")
APP_PY_PATH = os.path.join(HERE, "app.py")

# SCHEMA_VERSION bumps to 7 as the machine-readable marker for TWO
# additions (Charlie, 2026-12-05):
#   1. amendments_block carries `roll_call_round` plus a per-amendment
#      `roll_call` tally derived from roll_call_recorder's observation of a
#      whole flag-ledger round, with `trusted_available` as the denominator
#      and `unl_size` recorded alongside for display only.
#   2. a new `rwa_onledger_supply_units` metric carrying per-family supply
#      units, deliberately with no summed total.
# Same role the 5 bump played for amendments_block itself and the 6 bump for
# `votes_needed`. The leaf_payload structure is unchanged, so every older
# reader can still verify v7 leaves, and the v5/v6 leaves dated
# 2026-09-22.. remain valid byte-for-byte: they are never rewritten, only
# re-rendered.
SCHEMA_VERSION = 7

# Pre-sign gate — Charlie ruling 2026-09-23:
# schema metrics are code, never env toggles. The full 14-key set is
# hardcoded here. Any code path that produces a leaf missing one of these
# keys, or with a zero/null scalar outside the allowlist, BLOCKS the sign.
# Motivating incident: 2026-09-24 01:00 UTC leaf carried rwa_onledger_supply_usd=0
# because a plist edit dropped SIGNED_SNAPSHOT_AMENDMENTS_BLOCK_ENABLED and
# RWA_SUPPLY_NAV_IN_LEAF from the launchd env; my draft gate would have PASSED
# it because it computed "expected" as code-set ∪ current-envs.
EXPECTED_METRIC_KEYS_SCHEMA_5 = frozenset({
    "xrpl_validated_ledger_index",
    "amm_pools_count",
    "amm_pools_total_tvl_usd",
    "mpt_total_count",
    "named_accounts_count",
    "rlusd_xrpl_supply",
    "rwa_total_aum_usd",
    "rwa_amm_attributed_tvl_usd",
    "rwa_onledger_supply_usd",
    # Per-family supply UNITS (no summed total — units are per-asset).
    # Added in schema 7; a leaf missing it blocks, same as any other key.
    "rwa_onledger_supply_units",
    "amendments_block",
    "walker_health_summary",
    "claims_index_state",
    "editorial_state",
    "registry_state",
})

# Metrics allowed to be zero without blocking. rwa_total_aum_usd is a
# deprecated legacy alias of rwa_amm_attributed_tvl_usd; when no pools are
# RWA-attributed it is legitimately 0. Any addition here requires a
# written reason above the entry.
PRE_SIGN_ZERO_ALLOWLIST_SCHEMA_5 = frozenset({
    "rwa_total_aum_usd",
})

# Metric names whose value is a nested dict / block (not a scalar number).
# The zero-check is skipped for these; presence is verified separately.
PRE_SIGN_NON_SCALAR_SCHEMA_5 = frozenset({
    "amendments_block",
    "rwa_onledger_supply_units",
    "walker_health_summary",
    "claims_index_state",
    "editorial_state",
    "registry_state",
})

# v4 walker-health-summary thresholds (mirror /walker_health severity buckets;
# if these drift from the app-side page the digest becomes worthless as
# cross-check evidence, so any change here MUST update the /walker_health
# code path in the same commit — anti-Layer-4 lesson from the design doc).
WALKER_STATE_GREEN_MAX_CADENCE_MULTIPLE = 2   # age ≤ 2×cadence AND ok=true
WALKER_STATE_STALE_MAX_CADENCE_MULTIPLE = 8   # 2×cadence < age ≤ 8×cadence
WALKER_STATE_DEAD_CONSECUTIVE_FAILURES = 3    # ≥3 failures → dead regardless of age
SIGNING_DOMAIN = "xrpldashboard.com/signed_snapshot/v1"
WALKER_CADENCE_SECONDS = 86400  # run_signed_snapshot.sh called daily via launchd

# Self-describing verification URLs published inside every signed artifact
# (schema_version 3+) and inside chain.json. A verifier landing on any single
# JSON reaches both the key and the spec in one hop — no external navigation
# needed. Added 2026-08-09 in response to external-audit finding that the
# fingerprint was present but the key location and canonical-serialization
# spec were not reachable from the artifact itself.
PUBKEY_URL = "https://xrpldashboard.com/.well-known/snapshots/pubkey.pem"
VERIFIER_SPEC_URL = "https://xrpldashboard.com/methodology#signed-snapshots"


# ---------------------------------------------------------------------------
# Cryptography
# ---------------------------------------------------------------------------

def _canonical_json(obj):
    """Deterministic JSON: sorted keys, no whitespace, no NaN tolerance.
    Two readers serialising the same dict will produce byte-identical output."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _hash_leaf(payload_bytes: bytes) -> bytes:
    """RFC 6962-style leaf hash: prepend 0x00 domain-separator.
    Prevents an attacker from finding a leaf whose value collides with an
    internal node hash."""
    return _sha256(b"\x00" + payload_bytes)


def _hash_internal(left: bytes, right: bytes) -> bytes:
    """RFC 6962-style internal node hash: prepend 0x01 domain-separator."""
    return _sha256(b"\x01" + left + right)


def _merkle_root(leaves: list[bytes]) -> bytes:
    """Standard Merkle root over leaf hashes (already domain-separated).
    Odd nodes are duplicated at each level (Bitcoin-style) to keep the
    code simple; RFC 6962 leaves them un-duplicated. We document the
    choice publicly so verifiers can implement identically."""
    if not leaves:
        return b"\x00" * 32
    layer = list(leaves)
    while len(layer) > 1:
        if len(layer) % 2 == 1:
            layer.append(layer[-1])
        layer = [_hash_internal(layer[i], layer[i + 1]) for i in range(0, len(layer), 2)]
    return layer[0]


def _merkle_audit_path(leaves: list[bytes], index: int) -> list[dict]:
    """Inclusion proof for leaves[index]. Returns ordered list of siblings
    so a verifier can rebuild the root by repeated hashing."""
    if not (0 <= index < len(leaves)):
        raise IndexError("leaf index out of range")
    path = []
    layer = list(leaves)
    idx = index
    while len(layer) > 1:
        if len(layer) % 2 == 1:
            layer.append(layer[-1])
        sibling_idx = idx ^ 1
        side = "right" if sibling_idx > idx else "left"
        path.append({"side": side, "hash": layer[sibling_idx].hex()})
        layer = [_hash_internal(layer[i], layer[i + 1]) for i in range(0, len(layer), 2)]
        idx //= 2
    return path


def _verify_audit_path(leaf_hash: bytes, path: list[dict], root: bytes) -> bool:
    """Recompute the root from a leaf + audit path, compare to expected."""
    h = leaf_hash
    for step in path:
        sib = bytes.fromhex(step["hash"])
        if step["side"] == "left":
            h = _hash_internal(sib, h)
        else:
            h = _hash_internal(h, sib)
    return h == root


def _fingerprint(pubkey_bytes: bytes) -> str:
    """8-byte SHA-256 prefix as colon-separated hex pairs. Short enough to
    eyeball, long enough to defeat casual collision."""
    digest = hashlib.sha256(pubkey_bytes).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, 16, 2)).upper()


# ---------------------------------------------------------------------------
# Key management
# ---------------------------------------------------------------------------

def _get_passphrase(prompt_if_missing: bool) -> bytes:
    pw = os.environ.get("SIGNING_KEY_PASSPHRASE", "").strip()
    if pw:
        return pw.encode("utf-8")
    if prompt_if_missing and sys.stdin.isatty():
        pw = getpass.getpass("SIGNING_KEY_PASSPHRASE not set. Enter passphrase: ")
        return pw.encode("utf-8")
    raise SystemExit(
        "ERROR: SIGNING_KEY_PASSPHRASE not set in env and stdin is not a TTY.\n"
        "Set it in ~/.config/xrpldashboard/env and source via the launchd wrapper."
    )


def generate_keys():
    """One-time keygen. Refuses to overwrite an existing key — rotation is
    a separate, deliberate operation (would invalidate the chain)."""
    if os.path.exists(PRIVKEY_ENC_PATH):
        raise SystemExit(f"ERROR: {PRIVKEY_ENC_PATH} already exists — refusing to overwrite.")
    if os.path.exists(PUBKEY_PEM_PATH):
        raise SystemExit(f"ERROR: {PUBKEY_PEM_PATH} already exists — refusing to overwrite.")

    os.makedirs(SECRETS_DIR, mode=0o700, exist_ok=True)

    passphrase = _get_passphrase(prompt_if_missing=True)
    if len(passphrase) < 12:
        raise SystemExit("ERROR: passphrase must be at least 12 bytes.")

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()

    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(passphrase),
    )
    pub_pem = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    # Atomic writes with restrictive perms
    tmp = PRIVKEY_ENC_PATH + ".tmp"
    with open(tmp, "wb") as f:
        f.write(priv_pem)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PRIVKEY_ENC_PATH)

    with open(PUBKEY_PEM_PATH, "wb") as f:
        f.write(pub_pem)

    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fp = _fingerprint(pub_raw)
    with open(PUBKEY_FP_PATH, "w") as f:
        f.write(fp + "\n")

    print(f"Generated Ed25519 keypair.")
    print(f"  Private (encrypted): {PRIVKEY_ENC_PATH}")
    print(f"  Public PEM:          {PUBKEY_PEM_PATH}")
    print(f"  Fingerprint:         {fp}")
    print()
    print("DNS TXT record to publish (verifier-side pinning):")
    print(f"  Name:  _xrpld-snapshot-key")
    print(f"  Type:  TXT")
    print(f"  Value: \"v=ed25519; fp={fp}; pub={pub_raw.hex()}\"")
    print()
    print("Next steps:")
    print("  1. Back up the encrypted private key to 1Password / cold storage.")
    print("  2. Add the DNS TXT record above.")
    print("  3. Commit snapshot_pubkey.pem and snapshot_pubkey_fingerprint.txt.")
    print("  4. Update /about and /methodology with the fingerprint.")
    return 0


def load_private_key() -> Ed25519PrivateKey:
    if not os.path.exists(PRIVKEY_ENC_PATH):
        raise SystemExit(
            f"ERROR: private key not found at {PRIVKEY_ENC_PATH}.\n"
            "Run: python3 signed_snapshot.py --generate-keys"
        )
    passphrase = _get_passphrase(prompt_if_missing=False)
    with open(PRIVKEY_ENC_PATH, "rb") as f:
        data = f.read()
    try:
        priv = serialization.load_pem_private_key(data, password=passphrase)
    except (ValueError, TypeError) as e:
        raise SystemExit(f"ERROR: could not decrypt private key ({type(e).__name__}). Wrong passphrase?")
    if not isinstance(priv, Ed25519PrivateKey):
        raise SystemExit(f"ERROR: key at {PRIVKEY_ENC_PATH} is not Ed25519.")
    return priv


def load_public_key() -> Ed25519PublicKey:
    if not os.path.exists(PUBKEY_PEM_PATH):
        raise SystemExit(f"ERROR: public key not found at {PUBKEY_PEM_PATH}.")
    with open(PUBKEY_PEM_PATH, "rb") as f:
        return serialization.load_pem_public_key(f.read())


def print_pubkey():
    pub = load_public_key()
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fp = _fingerprint(pub_raw)
    print(f"Fingerprint:    {fp}")
    print(f"Pubkey (hex):   {pub_raw.hex()}")
    print(f"Pubkey (PEM):")
    with open(PUBKEY_PEM_PATH) as f:
        print(f.read().rstrip())
    print()
    print(f"DNS TXT (_xrpld-snapshot-key TXT):")
    print(f'  "v=ed25519; fp={fp}; pub={pub_raw.hex()}"')
    return 0


# ---------------------------------------------------------------------------
# Metric collection (v1 — narrow, only what's reliably verifiable)
# ---------------------------------------------------------------------------

def _safe_xrpl_request(client, request):
    try:
        resp = client.request(request)
        if "error" in resp.result:
            return None
        return resp.result
    except Exception:
        return None


def _validated_ledger_index(client):
    result = _safe_xrpl_request(client, Ledger(ledger_index="validated"))
    if not result:
        return None
    return result.get("ledger_index") or (result.get("ledger") or {}).get("ledger_index")


# ---------------------------------------------------------------------------
# v4 metric collectors — walker_health_summary, claims_index_state,
# editorial_state. Each takes an explicit `now_utc` (frozen at build-time by
# `build_snapshot`) so two dry-runs within one wall-clock second produce
# byte-identical digests (acceptance gate 4d). Each RAISES on SoT failure
# (strict-refuse per §5 ruling — never stamp a guess).
# ---------------------------------------------------------------------------

def _walker_state(row: dict, now_utc: dt.datetime) -> tuple[str, float | None]:
    """Classify one walker_health row into (state, age_multiples_of_cadence).

    state ∈ {"green", "stale", "dead"}. Cadence-less rows collapse to dead
    with age_multiples=None so the digest flips immediately if a walker is
    ever registered without declaring its cadence (schema violation that
    should be visible on-chain, not silently averaged in)."""
    cadence = row.get("cadence_seconds")
    consecutive = row.get("consecutive_failures") or 0
    ok = bool(row.get("last_run_ok"))
    last_success = row.get("last_success_at")

    if consecutive >= WALKER_STATE_DEAD_CONSECUTIVE_FAILURES:
        return "dead", None if cadence in (None, 0) else round(
            _age_multiples(now_utc, last_success, cadence), 1
        )

    if cadence in (None, 0) or last_success is None:
        return "dead", None

    multiples = _age_multiples(now_utc, last_success, cadence)
    multiples_1dp = round(multiples, 1)

    if ok and multiples <= WALKER_STATE_GREEN_MAX_CADENCE_MULTIPLE:
        return "green", multiples_1dp
    if multiples > WALKER_STATE_STALE_MAX_CADENCE_MULTIPLE:
        return "dead", multiples_1dp
    return "stale", multiples_1dp


def _age_multiples(now_utc: dt.datetime, last_success: dt.datetime, cadence_seconds: int) -> float:
    """Age in units of the walker's declared cadence. now_utc is frozen at
    build-time; last_success comes from the row. Any tz-naive datetime is
    treated as UTC (walker_health stores TIMESTAMPTZ but read_walker_health_all
    surfaces naive datetimes in some code paths — defensive coercion)."""
    if last_success.tzinfo is None:
        last_success = last_success.replace(tzinfo=dt.timezone.utc)
    age_seconds = (now_utc - last_success).total_seconds()
    if age_seconds < 0:
        age_seconds = 0.0
    return age_seconds / float(cadence_seconds)


def collect_walker_health_summary(now_utc: dt.datetime, read_walker_health_all=None) -> dict:
    """v4 metric collector. Reads the full walker_health table via
    db.read_walker_health_all() (dependency-injected for tests), classifies
    each row against the same thresholds /walker_health uses, and returns
    the {name, value, unit, source} metric. Raises SystemExit on strict-
    refuse (empty read, PG unavailable, unreadable) — the whole point of
    this metric is proof-of-our-own-machinery-health; stamping without it
    would lie about the very thing it commits to."""
    if read_walker_health_all is None:
        import db
        if not db.pg_available():
            raise SystemExit(
                "STRICT-REFUSE (v4 §5a): walker_health_summary requires PG; "
                "DATABASE_URL not set / pg_available()=False"
            )
        read_walker_health_all = db.read_walker_health_all

    try:
        rows = read_walker_health_all()
    except Exception as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5a): walker_health_summary read failed: "
            f"{type(e).__name__}: {e}"
        )

    if not rows:
        raise SystemExit(
            "STRICT-REFUSE (v4 §5a): walker_health_summary got 0 rows — "
            "either walker_health table is empty or the read silently failed"
        )

    detail = []
    for row in sorted(rows, key=lambda r: r["walker_name"]):
        state, multiples = _walker_state(row, now_utc)
        detail.append({
            "walker": row["walker_name"],
            "state": state,
            "consecutive_failures": int(row.get("consecutive_failures") or 0),
            "age_multiples_of_cadence": multiples,
        })

    digest = hashlib.sha256(_canonical_json(detail)).hexdigest()
    counts = {"green": 0, "stale": 0, "dead": 0}
    for entry in detail:
        counts[entry["state"]] += 1

    return {
        "name": "walker_health_summary",
        "value": {
            "total_walkers": len(detail),
            "green_count": counts["green"],
            "stale_count": counts["stale"],
            "dead_count": counts["dead"],
            "walkers_digest_sha256": digest,
        },
        "unit": "walkers",
        "source": "walker_health table via db.read_walker_health_all()",
    }


def collect_claims_index_state(claims_yaml_path: str = None, git_short_reader=None) -> dict:
    """v4 metric collector. SHA of CLAIMS.yaml + git-short of the last
    commit that touched it + structural counts (page_count, claim_count).
    Raises SystemExit on strict-refuse (file missing, unparseable, git
    unavailable). Byte-hash + counts are redundant on purpose — defense
    in depth per §1b ruling."""
    path = claims_yaml_path or CLAIMS_YAML_PATH
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state cannot read "
            f"{path}: {type(e).__name__}: {e}"
        )

    sha = hashlib.sha256(raw).hexdigest()

    try:
        import yaml
    except ImportError as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state needs PyYAML "
            f"to parse {path}: {e}"
        )

    try:
        doc = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state cannot parse "
            f"{path}: {type(e).__name__}: {e}"
        )

    pages = doc.get("pages") or {}
    if not isinstance(pages, dict):
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state got non-dict "
            f"'pages' key in {path}"
        )

    page_count = len(pages)
    claim_count = 0
    for page in pages.values():
        if isinstance(page, dict):
            claims = page.get("claims") or []
            if isinstance(claims, list):
                claim_count += len(claims)

    if git_short_reader is None:
        def git_short_reader(p):
            try:
                out = subprocess.check_output(
                    ["git", "log", "-n1", "--format=%h", "--", p],
                    cwd=HERE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=10,
                )
                return out.strip()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
                raise RuntimeError(f"git log failed: {type(e).__name__}: {e}")

    try:
        git_short = git_short_reader(path)
    except Exception as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state cannot read "
            f"git-short for {path}: {e}"
        )

    if not git_short:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5b): claims_index_state got empty "
            f"git-short for {path}"
        )

    return {
        "name": "claims_index_state",
        "value": {
            "page_count": page_count,
            "claim_count": claim_count,
            "claims_yaml_sha256": sha,
            "claims_yaml_git_short": git_short,
        },
        "unit": "claims",
        "source": "CLAIMS.yaml file hash + git log",
    }


_LAST_VERIFIED_RE = re.compile(
    r'^LAST_VERIFIED_(\w+)\s*=\s*"(\d{4}-\d{2}-\d{2})"',
    flags=re.M,
)


def collect_editorial_state(app_py_path: str = None) -> dict:
    """v4 metric collector — FRESHNESS-ONLY (§1c ruling 2026-08-27 22:22 ET).
    Regex-enumerates every `LAST_VERIFIED_* = "YYYY-MM-DD"` constant in
    app.py source and commits them as a sort_keys-ordered nested dict.

    New LAST_VERIFIED_* constants added later are picked up automatically
    without touching this file. Correction/wound registries are deferred
    to v5 (separate design sitting).

    Raises SystemExit on strict-refuse (app.py unreadable OR zero stamps
    found — a codebase that lost all its freshness stamps between v4 ship
    and this run is a signal, not a normal state)."""
    path = app_py_path or APP_PY_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
    except OSError as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5c): editorial_state cannot read "
            f"{path}: {type(e).__name__}: {e}"
        )

    stamps: dict[str, str] = {}
    for match in _LAST_VERIFIED_RE.finditer(source):
        name, date = match.group(1), match.group(2)
        stamps[f"LAST_VERIFIED_{name}"] = date

    if not stamps:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5c): editorial_state found zero "
            f"LAST_VERIFIED_* constants in {path} — either the source "
            f"moved or every freshness stamp was removed"
        )

    return {
        "name": "editorial_state",
        "value": {
            "last_verified_stamps": stamps,
        },
        "unit": "editorial",
        "source": "app.py LAST_VERIFIED_* constants (regex-enumerated at stamp time)",
    }


TAXONOMY_DOC_PATH = os.path.join(HERE, "docs", "registry", "taxonomy_v1.md")
_TAXONOMY_VERSION_RE = re.compile(
    r"^\*\*Version:\*\*\s*(\d+\.\d+\.\d+)", re.MULTILINE
)


def _read_taxonomy_version(path: str = None) -> str:
    """Regex-scan the taxonomy doc for the `**Version:** X.Y.Z` line so a
    version bump doesn't need a code change here. Strict-refuse if the
    doc is missing or the line is absent — this metric commits to the
    active taxonomy version, and a silently-defaulted `unknown` would
    let a v2 taxonomy ship without the anchored record showing the bump.
    """
    p = path or TAXONOMY_DOC_PATH
    try:
        with open(p, "r", encoding="utf-8") as f:
            src = f.read()
    except OSError as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5d): registry_state cannot read taxonomy "
            f"doc at {p}: {type(e).__name__}: {e}"
        )
    m = _TAXONOMY_VERSION_RE.search(src)
    if not m:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5d): registry_state found no `**Version:** "
            f"X.Y.Z` line in taxonomy doc at {p} — the doc format moved or "
            f"the version line was removed"
        )
    return m.group(1)


def collect_registry_state() -> dict:
    """v4 metric collector — XRPL Token Registry state anchored to the
    daily signed snapshot. Commits three things:
      1. Row counts across the registry tables (issuer_facts, token_facts,
         token_category_current, token_category_history).
      2. Active taxonomy version (regex-read from the taxonomy doc so a
         version bump auto-propagates).
      3. Merkle root over token_category_history (RFC 6962 leaves, sorted
         by primary-key id for determinism; each leaf is the canonical
         JSON of the row).

    Purpose: any future verifier can point at a specific historical daily
    snapshot and prove (a) how many curator/toml/mechanical rows the
    registry held that day, (b) which taxonomy version was live, (c) a
    tamper-evident root over the full decision history. Registry state
    becomes historically reproducible without shipping the whole registry
    file in the snapshot payload.

    Strict-refuse per §5: PG unavailability or query failure raises
    SystemExit. An empty token_category_history is NOT an error — the
    RFC-6962 empty-tree root (32 zero bytes) is a valid honest signal
    that no curator/toml decisions exist yet on this deploy.

    The signing of the registry FILE itself (a separate artifact from
    this metric) waits on the receipt/registry keypair per registry-spec
    step 4 — this collector commits to registry STATE, not to any
    signed registry file.
    """
    import db as _db
    if not _db.pg_available():
        raise SystemExit(
            "STRICT-REFUSE (v4 §5d): registry_state requires PG; "
            "pg_available()=False. The registry lives entirely in "
            "Postgres and cannot be committed without live reads."
        )

    taxonomy_version = _read_taxonomy_version()

    try:
        with _db.pg_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM issuer_facts")
                issuer_facts_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM token_facts")
                token_facts_count = int(cur.fetchone()[0])
                cur.execute("SELECT COUNT(*) FROM token_category_current")
                current_count = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT COUNT(*) FROM token_category_history"
                )
                history_count = int(cur.fetchone()[0])
                # Merkle root over category history — deterministic order
                # by primary key. All content fields included so a change
                # to any field (category, tier, source, citation, ...)
                # perturbs the root.
                cur.execute(
                    """
                    SELECT id, currency_hex, issuer, category, tier,
                           source, citation_url, citation_secondary,
                           curator_id, curator_authority, prior_row_id,
                           superseded_by,
                           EXTRACT(EPOCH FROM observed_at)::bigint AS observed_at_epoch,
                           observed_ledger_idx, taxonomy_version, note
                    FROM token_category_history
                    ORDER BY id ASC
                    """
                )
                rows = cur.fetchall()
    except Exception as e:
        raise SystemExit(
            f"STRICT-REFUSE (v4 §5d): registry_state PG read failed: "
            f"{type(e).__name__}: {e}"
        )

    fields = [
        "id", "currency_hex", "issuer", "category", "tier", "source",
        "citation_url", "citation_secondary", "curator_id",
        "curator_authority", "prior_row_id", "superseded_by",
        "observed_at_epoch", "observed_ledger_idx", "taxonomy_version",
        "note",
    ]
    leaves: list[bytes] = []
    for r in rows:
        payload = {k: (v if v is None or isinstance(v, (int, float, bool, str))
                       else str(v))
                   for k, v in zip(fields, r)}
        leaves.append(_hash_leaf(_canonical_json(payload)))
    root = _merkle_root(leaves)

    return {
        "name": "registry_state",
        "value": {
            "taxonomy_version": taxonomy_version,
            "issuer_facts_count": issuer_facts_count,
            "token_facts_count": token_facts_count,
            "token_category_current_count": current_count,
            "token_category_history_count": history_count,
            "history_merkle_root": root.hex(),
            "merkle_scheme": "RFC-6962-with-Bitcoin-style-odd-duplication",
            "history_row_order": "ORDER BY id ASC",
        },
        "unit": "registry",
        "source": "issuer_facts / token_facts / token_category_current / token_category_history (Postgres)",
    }


def collect_metrics(now_utc: dt.datetime | None = None) -> tuple[list[dict], list[str]]:
    """Return (metrics, errors). Each metric: {name, value, unit, source}.
    Missing sources for v1-v3 metrics are recorded as errors and absent
    from the metric list — the chain still proceeds (a snapshot with fewer
    metrics is honest; one with fabricated metrics would not be).

    v4 metrics (walker_health_summary, claims_index_state, editorial_state)
    use STRICT-REFUSE semantics per §5 — a missing v4 SoT raises SystemExit,
    because those metrics ARE the proof-of-our-own-machinery-health and
    stamping without them would silently lie about the very thing they
    commit to.

    now_utc is frozen at the top of build_snapshot and threaded into
    walker_health_summary so age_multiples_of_cadence doesn't drift across
    consecutive dry-runs (acceptance gate 4d)."""
    if now_utc is None:
        now_utc = dt.datetime.now(dt.timezone.utc)

    metrics: list[dict] = []
    errors: list[str] = []

    # GAP-4: own-node-first with labeled fallback. _node_label names the ACTUAL
    # node that served this read ("own-node (LAN)" | "s1-fallback (...)") so the
    # signed source string is truthful about sovereignty, and a fallback is a
    # loud, logged event rather than a silent s1 default.
    _node_url, _node_is_own, _node_label = _resolve_signing_node()
    client = JsonRpcClient(_node_url)
    li = _validated_ledger_index(client)
    if li:
        metrics.append({
            "name": "xrpl_validated_ledger_index",
            "value": int(li),
            "unit": "ledger",
            "source": f"{_node_label} → ledger(validated)",
        })
    else:
        errors.append("xrpl_validated_ledger_index_unavailable")

    # AMM pools (from the FINISHED-pass file produced by rank_amms.py).
    # amm_ranked.json live-fills during an in-progress pass (2026-10-01:
    # a ~2.5h nightly crawl straddles the 01:00 UTC leaf every night) so
    # it is NEVER safe for the signer to read. amm_ranked_finished.json is
    # written exactly once per completed pass, atomically (tmp+os.replace,
    # same as amm_ranked.json), and nothing else writes it. Fail closed:
    # missing/unreadable -> skip both AMM metrics for this leaf rather than
    # risk a partial read. (Charlie 2026-10-01, AMM leaf undercount bug.)
    try:
        with open(AMM_RANKED_FINISHED_PATH) as f:
            ranked = json.load(f) or []
        valid = [p for p in ranked if isinstance(p, dict)]
        # Additive only: records WHEN the underlying pass completed, not
        # a new metric name, so EXPECTED_METRIC_KEYS_SCHEMA_5 (name-set
        # check) and verify_envelope (hashes whatever is present) are both
        # unaffected. Sidecar ONLY — never amm_rank_state.json. Missing/
        # unreadable sidecar -> as_of stays null and it's logged; the
        # count/TVL metrics below are still emitted (sidecar failure does
        # not gate the metric itself, only its as_of annotation).
        _amm_as_of = None
        try:
            with open(AMM_RANKED_FINISHED_META_PATH) as sf:
                _amm_as_of = (json.load(sf) or {}).get("finished_at")
        except (OSError, json.JSONDecodeError) as e:
            errors.append(f"amm_pools_as_of: {type(e).__name__}")
        metrics.append({
            "name": "amm_pools_count",
            "value": len(valid),
            "unit": "pools",
            "source": "amm_ranked_finished.json",
            "as_of": _amm_as_of,
        })
        total_tvl = 0.0
        for p in valid:
            v = p.get("tvl_usd")
            if isinstance(v, (int, float)):
                total_tvl += float(v)
        metrics.append({
            "name": "amm_pools_total_tvl_usd",
            "value": round(total_tvl, 2),
            "unit": "usd",
            "source": "amm_ranked_finished.json (sum of tvl_usd)",
            "as_of": _amm_as_of,
        })
    except (OSError, json.JSONDecodeError) as e:
        errors.append(f"amm_pools: {type(e).__name__}")

    # MPTs (from the periodic mpt_snapshot, via mpt_data wrapper)
    try:
        from mpt_data import load_mpt_snapshot
        payload = load_mpt_snapshot(max_age=86400)
        if payload:
            issuances = payload.get("issuances") or []
            metrics.append({
                "name": "mpt_total_count",
                "value": len(issuances),
                "unit": "mpts",
                "source": "mpt_snapshot.json",
            })
        else:
            errors.append("mpt_snapshot_unavailable_or_stale")
    except Exception as e:
        errors.append(f"mpts: {type(e).__name__}")

    # Watchlist (named_accounts.json)
    try:
        with open(NAMED_ACCOUNTS_PATH) as f:
            named = json.load(f) or {}
        count = sum(1 for v in named.values() if isinstance(v, dict))
        metrics.append({
            "name": "named_accounts_count",
            "value": count,
            "unit": "accounts",
            "source": "named_accounts.json",
        })
    except (OSError, json.JSONDecodeError) as e:
        errors.append(f"named_accounts: {type(e).__name__}")

    # RLUSD supply (from PG cache written by rlusd_live worker).
    #
    # SOVEREIGNTY (Option A ruling 2026-09-03, pre-anchor-#5):
    #   Only the XRPL-side supply is anchored. The Ethereum-side supply
    #   (and the cross-chain total that derives from it) originate from
    #   ETH_RPC (Alchemy or similar public Ethereum endpoint) — Charlie
    #   doesn't run his own Ethereum node, so those two metrics
    #   FUNDAMENTALLY cannot meet the "originated from own node" bar
    #   the anchored-metric set commits to.
    #
    # Both eth_supply and total_supply remain visible on /rlusd (labeled
    # "Ethereum-side, sourced via public RPC — not anchored") so the
    # disclosure-symmetry rule holds. Only their inclusion in the signed
    # snapshot chain is removed. The rlusd_supply_history write below
    # still captures both sides (so /rlusd continues to render history).
    try:
        import db
        _rlusd_result = db.read_rlusd_state_cache()
        rlusd_cached = _rlusd_result[0] if _rlusd_result else None
        if rlusd_cached:
            xrpl_supply = (rlusd_cached.get("xrpl") or {}).get("supply")
            if xrpl_supply is not None:
                metrics.append({
                    "name": "rlusd_xrpl_supply",
                    "value": round(float(xrpl_supply), 2),
                    "unit": "usd",
                    "source": "rlusd_state_cache (xrpl gateway_balances)",
                })
            # rlusd_eth_supply + rlusd_total_supply intentionally NOT
            # anchored — see sovereignty comment above.
            # Append today's row to rlusd_supply_history (daily UPSERT
            # keyed on snapshot_date, derived from payload.fetched_at).
            # Same in-memory payload, no extra fetch. Fleet sweep 2026-07-28:
            # was silent-except-pass; now records the failure into `errors`
            # so it surfaces alongside the other per-metric errors instead
            # of vanishing. Per-cycle metric emission still continues.
            try:
                db.write_rlusd_supply_history(rlusd_cached)
            except Exception as e:
                errors.append(f"rlusd_supply_history: {type(e).__name__}")
        else:
            errors.append("rlusd_state_cache_unavailable")
    except Exception as e:
        errors.append(f"rlusd: {type(e).__name__}")

    # RWA total AUM — sum of tvl_usd for verified AMM pools attributed to
    # RWA families. Reads the same amm_ranked.json already loaded above,
    # cross-referenced against pool addresses in Postgres rwa_pool_attribution.
    try:
        import db
        if db.pg_available():
            with db.pg_connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT pool_address FROM rwa_pool_attribution"
                )
                rwa_pool_addresses = {row[0] for row in cur.fetchall()}
            if rwa_pool_addresses:
                try:
                    with open(AMM_RANKED_FINISHED_PATH) as f:
                        ranked_all = json.load(f) or []
                    rwa_tvl = sum(
                        float(p.get("tvl_usd") or 0)
                        for p in ranked_all
                        if isinstance(p, dict)
                        and p.get("amm_account") in rwa_pool_addresses
                        and p.get("tvl_status") in ("exact", "estimated")
                    )
                    # Legacy field kept for chain continuity (schema v3+
                    # leaves carry this name). Value is AMM pool TVL, not
                    # asset AUM.
                    metrics.append({
                        "name": "rwa_total_aum_usd",
                        "value": round(rwa_tvl, 2),
                        "unit": "usd",
                        "source": "amm_ranked_finished.json (rwa_pool_attribution cross-ref)",
                        "deprecated": "Legacy name kept for chain continuity. "
                                      "Same value as rwa_amm_attributed_tvl_usd. "
                                      "Prefer the honest name in downstream code.",
                    })
                    # Charlie ruling 2026-09-21 Mon PM / shipped in v5 leaf
                    # 2026-09-23: honest-named metric — same value, correct
                    # name. Downstream code (/changes, /rwa methodology)
                    # migrates to this over time. rwa_onledger_supply_usd
                    # (= issuer supply × cited NAV) lands separately once
                    # each verified family has a cited primary-source NAV.
                    metrics.append({
                        "name": "rwa_amm_attributed_tvl_usd",
                        "value": round(rwa_tvl, 2),
                        "unit": "usd",
                        "source": "amm_ranked_finished.json (rwa_pool_attribution cross-ref)",
                    })
                except (OSError, json.JSONDecodeError) as e:
                    errors.append(f"rwa_aum: {type(e).__name__}")
            else:
                metrics.append({
                    "name": "rwa_total_aum_usd",
                    "value": 0.0,
                    "unit": "usd",
                    "source": "rwa_pool_attribution (no pools attributed)",
                    "deprecated": "Legacy name kept for chain continuity. "
                                  "Same value as rwa_amm_attributed_tvl_usd.",
                })
                metrics.append({
                    "name": "rwa_amm_attributed_tvl_usd",
                    "value": 0.0,
                    "unit": "usd",
                    "source": "rwa_pool_attribution (no pools attributed)",
                })
        else:
            errors.append("rwa_aum_pg_unavailable")
    except Exception as e:
        errors.append(f"rwa: {type(e).__name__}")

    # v4 metrics — appended at end (§2 insertion-order ruling). Each raises
    # SystemExit on SoT failure (§5 strict-refuse); we do NOT swallow into
    # `errors` because the whole point of these is proof-of-our-own-
    # machinery-health, and a silently-absent metric would defeat that.
    metrics.append(collect_walker_health_summary(now_utc))
    metrics.append(collect_claims_index_state())
    metrics.append(collect_editorial_state())
    metrics.append(collect_registry_state())

    # Charlie ruling 2026-09-23 evening (schema-metrics-are-code-never-env-toggles):
    # rwa_onledger_supply_usd is always collected. If unavailable, the
    # pre-sign gate catches the missing/zero metric and blocks the leaf.
    # The env flag RWA_SUPPLY_NAV_IN_LEAF was removed 2026-09-24 as part of
    # Ship A; motivating incident 2026-09-24 01:00 UTC where a dropped env
    # var silently shrank the leaf.
    try:
        metrics.append(_collect_rwa_supply_nav(now_utc))
    except Exception as e:
        errors.append(f"rwa_supply_nav: {type(e).__name__}")

    # Schema 7 (Charlie 2026-12-05): per-family supply UNITS alongside the
    # USD figure. Same rule as every other metric — always collected, and a
    # failure here surfaces in errors and blocks via the pre-sign gate's
    # missing-key check rather than silently shrinking the leaf.
    try:
        metrics.append(_collect_rwa_supply_units(now_utc))
    except Exception as e:
        errors.append(f"rwa_supply_units: {type(e).__name__}")

    return metrics, errors


RWA_SUPPLY_NAV_MAX_STALE_DAYS = 3

# ── Recorder-derived roll-call tally (Charlie, 2026-12-05) ───────────────
# The vote numbers already in amendments_block come from a LIVE rippled
# `feature` reply: `count` out of `validations`, i.e. one node's view at one
# instant. roll_call_recorder instead watches the validations stream across a
# whole flag-ledger round and records what each trusted validator actually
# signed, so the leaf can carry a tally with an honest denominator.
#
# DENOMINATOR RULING (Charlie): `trusted_available` IS the denominator. It is
# the number of trusted validators that actually produced a validation in the
# round — exactly what rippled divides by. `unl_size` (the published list
# size, 35) is recorded ALONGSIDE, for display only. Dividing by unl_size
# would understate support whenever a listed validator is offline, which is
# the same class of error as the "28/35" 80%-line bug that shipped in 54
# leaves: a plausible-looking fraction with the wrong bottom half.
#
# STALENESS: flag ledgers land every 256 ledgers (~4s each ⇒ ~17 min/round).
# The cap allows TWO rounds plus 10 minutes, so a single missed round — e.g.
# the recorder restarting, as it did on 2026-12-05 at 18:18 ET — does not
# block a leaf, while a genuinely dead recorder does.
ROLL_CALL_ROUND_SECONDS = 256 * 4
ROLL_CALL_MAX_STALE_SECONDS = 2 * ROLL_CALL_ROUND_SECONDS + 600


def _collect_roll_call_round(now_utc: dt.datetime) -> tuple[dict, dict]:
    """Read the newest amendment_roll_call_rounds row and its tallies.

    Returns (round_meta, tallies_by_hash_upper). Raises RuntimeError if the
    table is empty, the denominator is absent, or the newest round is older
    than ROLL_CALL_MAX_STALE_SECONDS — fail loud per the Tier-0
    telemetry_fail_loud rule rather than sign a leaf whose tally is quietly
    hours old. A stale tally is worse than no tally: it carries a signature.
    """
    import db
    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT voting_ledger_index, flag_ledger_index,
                       voting_ledger_hash, observed_iso, unl_source,
                       unl_sequence, unl_size, validations_seen,
                       trusted_available, threshold_rippled, votes_needed,
                       recorder_version, source, signing_time_max
                  FROM amendment_roll_call_rounds
                 ORDER BY voting_ledger_index DESC
                 LIMIT 1
                """
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(
                    "roll_call: amendment_roll_call_rounds is empty; the "
                    "recorder has never written a round."
                )
            cur.execute(
                """
                SELECT amendment_hash, yes_votes_round, yes_votes_carried,
                       passes_rippled
                  FROM amendment_roll_call_tallies
                 WHERE voting_ledger_index = %s
                """,
                (row[0],),
            )
            tally_rows = cur.fetchall()

    observed_iso = row[3]
    try:
        observed_dt = dt.datetime.fromisoformat(
            str(observed_iso).replace("Z", "+00:00"))
        if observed_dt.tzinfo is None:
            observed_dt = observed_dt.replace(tzinfo=dt.timezone.utc)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"roll_call: round {row[0]} has unparseable observed_iso "
            f"{observed_iso!r} ({type(e).__name__}); refusing to sign."
        ) from e
    age_seconds = int((now_utc - observed_dt).total_seconds())
    if age_seconds > ROLL_CALL_MAX_STALE_SECONDS:
        raise RuntimeError(
            f"roll_call: newest round {row[0]} observed {observed_iso} is "
            f"{age_seconds}s stale (> {ROLL_CALL_MAX_STALE_SECONDS}s cap = "
            f"2 flag-ledger rounds + 10 min); refusing to sign — Tier-0 "
            f"telemetry_fail_loud. That is a down recorder, not a restart."
        )

    trusted_available = int(row[8]) if row[8] is not None else None
    unl_size = int(row[6]) if row[6] is not None else None
    if not trusted_available:
        raise RuntimeError(
            f"roll_call: round {row[0]} reports trusted_available="
            f"{row[8]!r}; a zero or absent denominator can never be signed."
        )

    round_meta = {
        "voting_ledger_index": int(row[0]),
        "flag_ledger_index": int(row[1]) if row[1] is not None else None,
        "voting_ledger_hash": row[2],
        "observed_iso": observed_iso,
        "age_seconds": age_seconds,
        "max_stale_seconds": ROLL_CALL_MAX_STALE_SECONDS,
        # Names the field every votes_needed below is computed against, so a
        # reader never has to guess which number is the bottom of the
        # fraction. The pre-sign gate asserts this literal string.
        "denominator_field": "trusted_available",
        "trusted_available": trusted_available,
        # Published list size — display only. NEVER the denominator.
        "unl_size": unl_size,
        "validations_seen": int(row[7]) if row[7] is not None else None,
        "threshold_rippled": int(row[9]) if row[9] is not None else None,
        "votes_needed": int(row[10]) if row[10] is not None else None,
        "unl_source": row[4],
        "unl_sequence": int(row[5]) if row[5] is not None else None,
        "recorder_version": row[11],
        "source": row[12],
        "signing_time_max": int(row[13]) if row[13] is not None else None,
        "amendments_tallied": len(tally_rows),
    }

    tallies = {}
    for t in tally_rows:
        h = (t[0] or "").upper()
        if not h:
            continue
        tallies[h] = {
            # Votes seen in THIS round.
            "yes_votes": int(t[1]) if t[1] is not None else None,
            # 24h carry-forward — what decides the on-ledger majority reset.
            "yes_votes_carried": int(t[2]) if t[2] is not None else None,
            "denominator": trusted_available,
            "unl_size": unl_size,
            "votes_needed": round_meta["votes_needed"],
            "passes_rippled": bool(t[3]) if t[3] is not None else None,
            "voting_ledger_index": round_meta["voting_ledger_index"],
        }
    return round_meta, tallies


def _read_rwa_supply_nav_rows(now_utc: dt.datetime):
    """Shared read behind BOTH rwa_onledger_supply_usd and
    rwa_onledger_supply_units. Extracted 2026-12-05 so the two metrics can
    never disagree about which day's rows they describe, and so the 3-day
    staleness refusal is written once rather than twice.

    Returns (rows, as_of_date, age_days). Raises on no rows or stale rows.
    """
    import db
    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT family_slug, xrpl_issuer, nav_symbol,
                       supply_units, nav_per_unit_usd, value_usd,
                       nav_source_url, nav_fetch_http_status, reason,
                       nav_fetched_at_utc, fetch_date
                  FROM rwa_supply_nav_daily
                 WHERE fetch_date = (
                     SELECT MAX(fetch_date)
                       FROM rwa_supply_nav_daily
                      WHERE fetch_date <= %s
                        AND value_usd > 0
                 )
                 ORDER BY family_slug
                """,
                (now_utc.date(),),
            )
            rows = cur.fetchall()
    if not rows:
        raise RuntimeError(
            f"rwa_supply_nav: no rows in rwa_supply_nav_daily with "
            f"fetch_date <= {now_utc.date().isoformat()} AND value_usd > 0. "
            f"Walker never ran successfully, or all rows were retracted."
        )
    as_of_date = rows[0][10]
    age_days = (now_utc.date() - as_of_date).days
    if age_days > RWA_SUPPLY_NAV_MAX_STALE_DAYS:
        raise RuntimeError(
            f"rwa_supply_nav: as_of_date={as_of_date.isoformat()} is "
            f"{age_days} days stale (> {RWA_SUPPLY_NAV_MAX_STALE_DAYS}-day "
            f"cap). rwa_supply_nav_walker has been silent for too long."
        )
    return rows, as_of_date, age_days


RWA_NAV_SOURCES_PATH = os.path.join(HERE, "rwa_nav_sources.yaml")


def _decode_currency_code(code: str) -> str:
    """XRPL currency codes are 3-char ISO ("OUSG") or 40-hex non-standard.
    Decode hex to ASCII for comparison. Mirrors the matching in
    scripts/rwa_supply_nav_walker._obligations_sum_for_symbol so the signer
    and the walker can never disagree about which code is which token.
    """
    c = (code or "").strip()
    if len(c) == 40:
        try:
            return bytes.fromhex(c).rstrip(b"\x00").decode(
                "ascii", errors="replace").upper()
        except Exception:  # noqa: BLE001
            return c.upper()
    return c.upper()


def _collect_rwa_supply_units(now_utc: dt.datetime) -> dict:
    """PER-TOKEN on-ledger supply units (schema 7, Charlie 2026-12-05).

    ONE ENTRY PER TOKEN THE REGISTRY NAMES. No family sum, no grand total.

    Charlie ruling 2026-12-05 (option a), after the first draft published
    midas as a single `supply_units: 640.772425532506`. That number was the
    sum of mTBILL (614.9524255325059) and mBASIS (25.82) -- two distinct
    funds with distinct NAVs -- because the walker's
    `_obligations_sum_for_symbol` folds a comma-separated `nav_symbol`
    basket into one figure. It verified exactly against the ledger and was
    still meaningless: it is neither "all midas tokens" (the same issuer also
    has mEDGE, mMEV, mRe7YIELD, mBTC, mXRP) nor any one token. That is the
    very category error this block's own `units_are_not_summable` flag warns
    readers about, committed inside a single row.

    Units come from OUR OWN NODE's gateway_balances at a validated ledger
    (Aug 30 rule), and the resolved node is labelled in the block so a
    public fallback can never pass as sovereign. The ledger index is
    recorded so a verifier can re-execute the exact read.
    """
    import yaml
    from xrpl.models.requests import GatewayBalances

    with open(RWA_NAV_SOURCES_PATH, encoding="utf-8") as f:
        registry = yaml.safe_load(f) or {}

    node_url, is_own, node_label = _resolve_signing_node()
    client = JsonRpcClient(node_url)

    tokens = []
    named = 0
    ledger_indexes = set()
    for family_slug, cfg in sorted(registry.items()):
        if not isinstance(cfg, dict):
            continue
        issuer = cfg.get("xrpl_issuer")
        nav_symbol = cfg.get("nav_symbol") or ""
        if not issuer or not nav_symbol:
            continue
        wanted = [s.strip() for s in str(nav_symbol).split(",") if s.strip()]
        named += len(wanted)

        obligations, err = {}, None
        try:
            # _safe_xrpl_request returns resp.result (a dict) or None on
            # error -- NOT a response object. Calling .result on it is an
            # AttributeError that lands as reason=rpc_AttributeError on
            # every token, which is exactly how the first run of this
            # collector reported four null units with a green node label.
            res = _safe_xrpl_request(
                client, GatewayBalances(account=issuer,
                                        ledger_index="validated")) or {}
            obligations = res.get("obligations") or {}
            if not obligations:
                err = "empty_obligations"
            if res.get("ledger_index") is not None:
                ledger_indexes.add(int(res["ledger_index"]))
        except Exception as e:  # noqa: BLE001 — recorded per token, never fatal
            err = f"rpc_{type(e).__name__}"

        decoded = {_decode_currency_code(c): (c, a)
                   for c, a in (obligations or {}).items()}
        for sym in wanted:
            key = sym.upper()
            hit = decoded.get(key)
            units = None
            code = None
            # An issuer that answered with obligations is not an error just
            # because THIS token is absent; clear the bulk flag when we have
            # a hit, and let the per-token reason below speak otherwise.
            reason = None if (hit is not None) else err
            if hit is not None:
                code = hit[0]
                try:
                    units = float(hit[1])
                except (TypeError, ValueError):
                    units = None
                    reason = "unparseable_obligation_amount"
            elif reason is None:
                # Named by the registry but absent from obligations: the
                # issuer has none outstanding, or the code never existed.
                reason = "not_in_issuer_obligations"
            tokens.append({
                "family_slug": family_slug,
                "xrpl_issuer": issuer,
                "token": sym,
                "currency_code": code,
                "supply_units": units,
                "reason": reason,
            })

    return {
        "name": "rwa_onledger_supply_units",
        "unit": "dict",
        "source": f"gateway_balances via {node_label}",
        "value": {
            "as_of_date": now_utc.date().isoformat(),
            "source_ledger_index": (max(ledger_indexes)
                                    if ledger_indexes else None),
            "node_source": node_label,
            "node_is_own": bool(is_own),
            "registry_tokens_named": named,
            "tokens": tokens,
            "tokens_with_units": sum(
                1 for t in tokens if t["supply_units"] is not None),
            # There is deliberately no total, and no per-family subtotal:
            # every token is denominated in its own share class.
            "units_are_not_summable": True,
        },
    }


def _collect_rwa_supply_nav(now_utc: dt.datetime) -> dict:
    """Read rwa_supply_nav_daily for the most recent fetch_date on or
    before today, return the aggregate metric.

    Ship B (Charlie ruling 2026-09-23 evening, shipped 2026-09-24):
      - Query MAX(fetch_date) WHERE fetch_date <= now AND value_usd > 0.
        Old query was `WHERE fetch_date = today` — if the walker had
        written nothing yet for today (e.g. walker slipped a day), the
        signer got 0 rows → 0.00 default. That was the 2026-09-24 01:00
        UTC leaf's zero-value bug.
      - Store the actual fetch_date used in metadata.as_of_date so the
        envelope carries "which day's data this is" rather than lying by
        omission.
      - Block if the resolved as_of_date is more than 3 days stale (age
        > RWA_SUPPLY_NAV_MAX_STALE_DAYS). Raises so the pre-sign gate
        sees the metric missing entirely, which blocks the leaf.

    Per-family breakdown in metadata; total value_usd is the top-level
    number. Raises on PG unavailability so the errors list surfaces it —
    same STRICT-REFUSE semantics as other v4/v5 metrics."""
    rows, as_of_date, age_days = _read_rwa_supply_nav_rows(now_utc)
    total = 0.0
    per_family = []
    for r in rows:
        v = float(r[5] or 0)
        total += v
        per_family.append({
            "family_slug": r[0],
            "xrpl_issuer": r[1],
            "nav_symbol": r[2],
            "supply_units": float(r[3]) if r[3] is not None else None,
            "nav_per_unit_usd": float(r[4]) if r[4] is not None else None,
            "value_usd": v,
            "nav_source_url": r[6],
            "nav_fetch_http_status": r[7],
            "reason": r[8],
            "nav_fetched_at_utc": (
                r[9].isoformat() if r[9] else None
            ),
        })
    return {
        "name": "rwa_onledger_supply_usd",
        "value": round(total, 2),
        "unit": "usd",
        "source": _derive_rwa_supply_nav_source(per_family),
        "metadata": {
            "as_of_date": as_of_date.isoformat(),
            "as_of_age_days": age_days,
            "families": per_family,
            "families_with_value": sum(1 for f in per_family if f["value_usd"] > 0),
        },
    }


def _derive_rwa_supply_nav_source(per_family: list[dict]) -> str:
    """Ship C (Charlie ruling 2026-09-23 evening + 2026-09-24 10:07 ET fix):
    derive the top-level `source` string from the per-family
    nav_source_url hostnames of families that ACTUALLY CONTRIBUTED to
    the total — i.e. value_usd > 0. Non-contributing families remain in
    metadata.families with their `reason` field so the disclosure is
    honest, but they don't inflate the top-line source.

    Format: "<host1>, <host2>, ... (curator NAV × own-node gateway_balances)"
    — sorted, deduped hostnames. Falls back to the descriptive suffix
    alone if no contributing families have URLs.
    """
    from urllib.parse import urlparse
    suffix = "(curator NAV × own-node gateway_balances)"
    hosts = set()
    for f in per_family:
        if not (f.get("value_usd") and float(f["value_usd"]) > 0):
            continue
        u = f.get("nav_source_url")
        if not u:
            continue
        try:
            h = urlparse(u).hostname
        except Exception:
            h = None
        if h:
            hosts.add(h)
    if not hosts:
        return f"rwa_supply_nav_daily {suffix}"
    return f"{', '.join(sorted(hosts))} {suffix}"


# ---------------------------------------------------------------------------
# Chain management
# ---------------------------------------------------------------------------

# Env name mirrors --init-chain; launchd runs this script with no shell
# wrapper, so the env form is what a deliberate first-run would use there.
INIT_CHAIN_ENV = "SIGNED_SNAPSHOT_INIT_CHAIN"


class ChainMissingError(Exception):
    """chain.json is absent where an append-only chain was REQUIRED.

    Deliberately an Exception, not SystemExit. The first attempt at this
    guard (PR #162, reverted) raised a SystemExit subclass, and SystemExit
    derives from BaseException -- so `except Exception` could not catch it.
    /amendments.json guards its assembler with exactly that clause, the
    error escaped as a bare SystemExit, and it killed the worker mid-request:
    three 40s `code=000` timeouts instead of a 500, for about an hour on
    2026-11-18. An Exception is containable by every normal caller; the
    non-zero exit now comes from main(), which is the only place that should
    be deciding process exit codes.
    """


def load_chain() -> dict:
    """Read the append-only chain file. Returns the default empty chain
    if absent.

    INTENTIONALLY PERMISSIVE, and not the place for the fail-closed guard.
    Read paths reach this function too -- _load_previous_leaf_enabled_entries
    (and through it _assemble_amendments_block, which serves
    /amendments.json and the MCP get_amendments tool). Those run on hosts
    that legitimately have no chain at all: signed_snapshots/ is gitignored,
    so the deployed Render tree never has one. Raising here breaks readers
    for a condition that is normal for them. The guard belongs on the WRITE
    path only -- see require_existing_chain().
    """
    if not os.path.exists(CHAIN_PATH):
        return {"schema_version": SCHEMA_VERSION, "leaves": [], "current_root": None}
    with open(CHAIN_PATH) as f:
        return json.load(f)


def require_existing_chain(allow_init: bool = False) -> None:
    """Writer-path guard: refuse to append to a chain that is not there.

    Called only from the signing path. A missing chain.json conflates two
    situations the code cannot tell apart:

      * a legitimate first-ever run, where an empty chain is correct;
      * the signer running from a tree with no chain data -- a git worktree,
        a fresh clone, a renamed SNAPSHOTS_DIR, a restored machine whose
        volume is not mounted yet.

    In the second case, appending silently starts a NEW chain: leaf_index 0,
    previous_root None, a fresh root published as authoritative, and the
    existing leaves plus their on-ledger anchors orphaned with nothing in the
    output saying so. CHAIN_PATH follows __file__, so merely running the
    module from a worktree already points it at an empty directory.

    Raises ChainMissingError unless init is explicitly authorised. Readers
    never call this.
    """
    if os.path.exists(CHAIN_PATH):
        return
    if allow_init or os.environ.get(INIT_CHAIN_ENV) == "1":
        print(
            f"[signed_snapshot] INITIALISING a new chain at {CHAIN_PATH} "
            f"(explicitly authorised)", file=sys.stderr,
        )
        return
    raise ChainMissingError(
        f"refusing to append to a chain that does not exist: {CHAIN_PATH}. "
        f"If this tree should already have one, you are running from the "
        f"wrong directory (CHAIN_PATH follows __file__, so a worktree or "
        f"fresh clone has none) or the volume is not mounted -- signing here "
        f"would orphan every existing leaf and anchor. To genuinely start the "
        f"first chain, pass --init-chain or set {INIT_CHAIN_ENV}=1."
    )


def write_chain(chain: dict):
    os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
    tmp = CHAIN_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(chain, f, sort_keys=True, separators=(",", ":"))
    os.replace(tmp, CHAIN_PATH)


def append_or_replace_leaf(chain: dict, date_str: str, leaf_hash_hex: str, ledger_index) -> tuple[int, list[bytes], bool]:
    """If a leaf for date_str exists, replace it (same-day re-run); else
    append. Returns (leaf_index, all_leaf_hashes_bytes, replaced). Leaves
    keep the order they were first observed in — replacement preserves the
    index so audit paths against pre-replacement roots invalidate cleanly
    (we never claim historical-root inclusion for a replaced leaf).

    `replaced` = True when the caller overwrites a same-date leaf. Loud
    on stderr in that case: the 2026-09-04 chain_link_mismatch incident
    was caused by a silent double-run that overwrote the first-attempt
    leaf, so future double-runs never happen unnoticed."""
    leaves = chain.setdefault("leaves", [])
    for i, leaf in enumerate(leaves):
        if leaf["date"] == date_str:
            print(
                f"[signed_snapshot] REPLACING existing leaf for {date_str} "
                f"(index={i}, old_hash={leaf['leaf_hash'][:16]}…, "
                f"new_hash={leaf_hash_hex[:16]}…) — chain_link "
                f"previous_root will point at prior day, not first attempt",
                file=sys.stderr, flush=True,
            )
            leaves[i] = {"date": date_str, "leaf_hash": leaf_hash_hex, "ledger_index": ledger_index}
            return i, [bytes.fromhex(le["leaf_hash"]) for le in leaves], True
    leaves.append({"date": date_str, "leaf_hash": leaf_hash_hex, "ledger_index": ledger_index})
    return len(leaves) - 1, [bytes.fromhex(le["leaf_hash"]) for le in leaves], False


# ---------------------------------------------------------------------------
# Build + sign
# ---------------------------------------------------------------------------

def _assemble_amendments_block(now_utc: dt.datetime, max_stale_seconds: int = 600) -> dict | None:
    """Assemble the per-amendment vote-tally block for envelope inclusion
    (Charlie ruling 2026-09-20). Returns a dict with per-amendment
    hash/enabled/supported_by_responding_node/network_votes, plus a
    responding_node_source label so any future press citation of
    /amendments can be checked against a tamper-evident record.

    Fail-loud on stale cache (>max_stale_seconds): raises RuntimeError
    so the walker_health_end path stamps ok=False and the leaf is not
    written. Per Tier-0 telemetry_fail_loud rule.

    Returns None if the assembly fails for any non-stale reason (e.g.
    the amendments modules import fail on a dev box) — in that case
    the envelope omits the block and the pre-sign gate (Ship A,
    2026-09-24) blocks the leaf because `amendments_block` is missing
    from EXPECTED_METRIC_KEYS_SCHEMA_5.

    Charlie ruling 2026-09-23 evening (schema-metrics-are-code-never-
    env-toggles): the SIGNED_SNAPSHOT_AMENDMENTS_BLOCK_ENABLED env
    flag was removed 2026-09-24 as part of Ship A. Assembly is always
    attempted; failure blocks via the pre-sign gate.
    """
    try:
        import amendments_state
        import amendments_network_votes
    except ImportError:
        return None

    # Fetch both sources; check freshness. Charlie ruling: "fail loud" on
    # stale caches per Tier-0 — reject the write rather than silently
    # attaching stale numbers to a signed leaf.
    state = amendments_state.fetch_amendments_state_cached()
    votes = amendments_network_votes.fetch_network_vote_tallies_cached()
    now_ts = int(now_utc.timestamp())
    for source_name, source in (("amendments_state", state), ("network_votes", votes)):
        # Both cache dicts have "cached_age_seconds" or equivalent
        # freshness signal. Absence = fresh (just fetched).
        age = 0
        if isinstance(source, dict):
            age = int(source.get("cached_age_seconds") or 0)
        if age > max_stale_seconds:
            raise RuntimeError(
                f"amendments block: {source_name} cache is {age}s stale "
                f"(>{max_stale_seconds}s cap); refusing to sign — Tier-0 "
                f"telemetry_fail_loud, per plan doc PLAN_amendments_in_signed_snapshot.md"
            )

    # Responding-node source label. amendments_state stamps `sourced_from`
    # (own-node vs public-RPC) if the module tracks it; fall back to
    # XRPL_NODE env introspection.
    # Audit #13 (2026-09-27): the label used to default to "lenovo_tunnel"
    # even when the fetch actually went to public s1 (Mac walker, no
    # tunnel). Read the fetcher's real `sourcing` flag; never assume.
    responding_source = "unknown"
    if isinstance(state, dict):
        _sourcing = state.get("sourcing")
        if _sourcing == "sovereign":
            responding_source = "own_node"
        elif _sourcing:
            responding_source = str(_sourcing)
        responding_source = state.get("responding_node_source") or state.get(
            "sourced_from"
        ) or responding_source
    xrpl_node = os.environ.get("XRPL_NODE") or os.environ.get(
        "XRPL_LOCAL_NODE"
    ) or ""
    if "s1.ripple.com" in xrpl_node or "s2.ripple.com" in xrpl_node:
        responding_source = "public_ripple_" + (
            "s1" if "s1.ripple.com" in xrpl_node else "s2"
        )

    per_amendment = {}
    if not isinstance(state, dict):
        state = {}
    # 2026-09-21 Charlie proving-run fix: the extractor previously read
    # `known_amendments` which never existed. The real keys on
    # amendments_state.fetch_amendments_state_cached() are `in_flight`
    # (list of dicts each with hash/name/network_vote) and `superseded`
    # (list of dicts each with hash/name, no vote — already enacted).
    # `unrecognized_enabled` covers enacted-but-unnamed amendments; we
    # record those too so a future rippled introducing one still ends
    # up in the signed leaf. `vote_map` is redundant now — each
    # in_flight entry carries its own `network_vote` dict — but we keep
    # amendments_network_votes.fetch_network_vote_tallies_cached()
    # around as the fail-loud freshness gate above.
    from amendment_threshold import needed_display, votes_needed

    threshold_display = None
    in_flight = state.get("in_flight") or []
    superseded = state.get("superseded") or []
    unrecognized_enabled = state.get("unrecognized_enabled") or []
    for a in in_flight:
        name = a.get("name")
        if not name:
            continue
        h = a.get("hash")
        v = a.get("network_vote") or {}
        if v and threshold_display is None:
            thr = v.get("threshold")
            val = v.get("validations")
            if thr is not None and val is not None:
                # The ACTIVATION bar, not the 80% line. rippled requires
                # strictly more than its threshold, so publishing the raw
                # line here read as "28 of 35 passes" -- it does not.
                threshold_display = needed_display(thr, val)
        per_amendment[name] = {
            "hash": h,
            "enabled": False,
            "network_votes": {
                "count": v.get("count"),
                "validations": v.get("validations"),
                # Raw 80% line, exactly as rippled reported it. Kept so the
                # leaf records the observed protocol value, not our maths.
                "threshold": v.get("threshold"),
                # Derived from it, guarded for the 1-validator `>=` case.
                "votes_needed": votes_needed(
                    v.get("threshold"), v.get("validations")),
                "as_of_iso": v.get("as_of_iso"),
                "source_url": v.get("source_url"),
            } if v else None,
        }
    for a in superseded:
        name = a.get("name")
        if not name:
            continue
        # Audit #13: `superseded` = OBSOLETE in the node's feature list,
        # NOT enabled (NonFungibleTokensV1, fixNFTokenDirV1, …). The leaf
        # previously signed them as enabled:true, which the permalink then
        # rendered as "Enabled yes". Record what the node says.
        per_amendment[name] = {
            "hash": a.get("hash"),
            "enabled": False,
            "obsolete": True,
            "network_votes": None,
        }
    for a in unrecognized_enabled:
        name = a.get("name") or a.get("hash")
        if not name:
            continue
        per_amendment[name] = {
            "hash": a.get("hash"),
            "enabled": True,
            "network_votes": None,
            "unrecognized": True,
        }

    # 2026-09-29 activation-day fix (Charlie-approved): when a RECOGNIZED
    # amendment activates it leaves `in_flight` and lands in the ledger's
    # enabled set, but is NOT in `unrecognized_enabled` (it has a known
    # name). The old block therefore dropped it silently — the tamper-
    # evident leaf lost the very activation it should capture. Fix: add a
    # per_amendment entry for each recognized-enabled amendment that we
    # were ALREADY TRACKING (present in the previous leaf's per_amendment
    # OR in amendment_majority_history), and NOT for all ~95 enabled.
    #
    # "Activated" is decided HERE at render time: hash is in the enabled
    # list. We stamp `first_seen_enabled_ledger` + its close time from the
    # amendment_majority_history flag-ledger anchor (never poll wall-clock),
    # and label it "first seen enabled" (not "enabled at"). Existing rows
    # are never rewritten. No DB write (jj_ro is read-only).
    # tracked_prev: names in the previous (earlier-dated) leaf's per_amendment.
    # prev_entries: their full prior entries, so we CARRY FORWARD the
    # observed_enabled_in_leaf date (never re-derive it) and can drop after 30d.
    tracked_prev, prev_entries, prev_leaf_date = _load_previous_leaf_enabled_entries(now_utc)
    # tracked_maj: hash_upper -> {majority_reached_ledger, majority_reached_iso}
    # from amendment_majority_history. This is the MAJORITY-gained flag ledger,
    # NOT an enable observation — labeled as such, never as "enabled at".
    tracked_maj = {}
    try:
        import app as _app
        for _mh in (_app._load_amendment_majority_history() or []):
            _h = (_mh.get("hash") or "").upper()
            if _h and _h not in tracked_maj:
                tracked_maj[_h] = {
                    "majority_reached_ledger": _mh.get("first_seen_ledger"),
                    "majority_reached_iso": _mh.get("first_seen_close_iso"),
                    "activation_eta_iso": _mh.get("activation_eta_iso"),
                }
    except Exception:  # noqa: BLE001 — best-effort; missing history = null majority anchor
        tracked_maj = {}

    today_date = now_utc.strftime("%Y-%m-%d")
    enabled_recognized = state.get("recognized_enabled") or []
    for e in enabled_recognized:
        name = e.get("name")
        h = e.get("hash")
        if not name or name in per_amendment:
            continue
        hu = (h or "").upper()
        # Eligibility: only amendments we were TRACKING (in an earlier leaf's
        # per_amendment OR in the majority history) that are NOW enabled.
        # Long-enabled watchlist items (e.g. fixNFTokenDirV1) are neither, so
        # they never generate an enabled entry.
        was_tracked = (name in tracked_prev) or (hu in tracked_maj)
        if not was_tracked:
            continue
        prev = prev_entries.get(name) or {}
        # CARRY FORWARD the first-listed date from the prior leaf; else this is
        # the first leaf to list it enabled -> self-anchor to today. Read from
        # the local chain only, never the network.
        observed_date = prev.get("observed_enabled_in_leaf", {}).get("date") or today_date
        observed_unix = prev.get("observed_enabled_in_leaf", {}).get("as_of_unix") or now_ts
        # 30-day retention: once it has been observed-enabled >30d, stop
        # emitting the entry (it is settled history, not news).
        try:
            age_days = (now_utc.date() - dt.date.fromisoformat(observed_date)).days
        except Exception:  # noqa: BLE001
            age_days = 0
        if age_days > 30:
            continue
        maj = tracked_maj.get(hu, {})
        # EnableAmendment pseudo-transaction lookup — bounded, null on any
        # doubt. Never delays or blocks signing.
        enable_idx, enable_iso = _lookup_enable_amendment(hu, eta_iso=maj.get("activation_eta_iso"))
        per_amendment[name] = {
            "hash": h,
            "enabled": True,
            "network_votes": None,
            # "observed in leaf", NEVER "activated": the first signed leaf that
            # listed this amendment enabled (self-anchored on first sight,
            # carried forward thereafter).
            "observed_enabled_in_leaf": {"date": observed_date, "as_of_unix": observed_unix},
            # on-ledger EnableAmendment pseudo-txn anchor, or null if not
            # readable quickly / ambiguous. Never guessed.
            "enable_ledger_index": enable_idx,
            "enable_close_iso": enable_iso,
            # the MAJORITY-gained flag ledger (distinct from enable), or null.
            "majority_reached_ledger": maj.get("majority_reached_ledger"),
            "majority_reached_iso": maj.get("majority_reached_iso"),
        }

    # Non-blocking finding (§3): a tracked amendment that was in the PREVIOUS
    # leaf's per_amendment but is now absent AND not marked enabled/superseded
    # here is a possible silent drop. Record a warning; NEVER block signing.
    block_warnings = []
    for prev_name in tracked_prev:
        if prev_name not in per_amendment:
            block_warnings.append(
                f"tracked amendment '{prev_name}' from previous leaf is absent "
                f"from this block and not marked enabled/superseded"
            )

    result = {
        "as_of_unix": now_ts,
        "responding_node_source": responding_source,
        "unl_source": "vl.ripple.com",
        # No hardcoded fallback. The old `or "28/35"` default silently
        # asserted both a stale validator count AND the wrong bar on any
        # block whose votes were unavailable; None lets readers say so.
        "threshold_display": threshold_display,
        "per_amendment": per_amendment,
    }
    if block_warnings:
        result["warnings"] = block_warnings
    return result


def _load_previous_leaf_enabled_entries(now_utc, snapshots_dir=None):
    """Read-only carry-forward source. Returns (names, entries, prev_date):
      names   — set of per_amendment names in the most recent EARLIER-DATED
                signed leaf (a same-date re-sign can't become its own first).
      entries — {name: prior per_amendment entry} so observed_enabled_in_leaf
                is CARRIED FORWARD, never re-derived.
      prev_date — that leaf's date.
    chain.json leaves hold only {date, leaf_hash, ledger_index}; the metrics
    live in the per-date file signed_snapshots/<date>.json, so we take the
    newest earlier date from the chain and open that file. Local disk only,
    never the network. Skipped days (e.g. Sep 16-18) simply mean the last
    earlier-dated leaf is used. Best-effort: any error returns empties so a
    missing chain never blocks signing."""
    try:
        today = now_utc.strftime("%Y-%m-%d")
        sdir = snapshots_dir or SNAPSHOTS_DIR
        chain = load_chain()
        dates = sorted({(lf.get("date") or "") for lf in (chain.get("leaves") or [])
                        if (lf.get("date") or "") < today}, reverse=True)
        for ldate in dates:
            path = os.path.join(sdir, f"{ldate}.json")
            if not os.path.exists(path):
                continue
            with open(path) as f:
                payload = json.load(f)
            for m in (payload.get("metrics") or []):
                if m.get("name") == "amendments_block":
                    pa = (m.get("value") or {}).get("per_amendment") or {}
                    return set(pa.keys()), pa, ldate
            return set(), {}, ldate
    except Exception:  # noqa: BLE001
        pass
    return set(), {}, None


def _parse_enable_amendment(ledger_dict, hash_upper):
    """Pure parser (no I/O): given a `ledger` result dict with expanded
    transactions, return (ledger_index, close_iso) of the EnableAmendment
    pseudo-transaction that ENABLES hash_upper, else (None, None).

    Facts from a real capture (fixCleanup3_3_0, tx 5749CFD2..., 2026-09-11):
      * the enable pseudo-tx sits in the ledger right AFTER the flag ledger
        (106911489 = 106911488 + 1), Account = ACCOUNT_ZERO, Fee "0",
        Sequence 0, SigningPubKey "", and NO Flags field.
      * EnableAmendment pseudo-txs ALSO appear with Flags tfGotMajority
        (0x00010000) / tfLostMajority (0x00020000) at majority transitions.
        Those are NOT enables. We require Flags absent or 0.
    Any malformed input -> (None, None); never raises."""
    try:
        if not isinstance(ledger_dict, dict) or not hash_upper:
            return None, None
        led = ledger_dict.get("ledger") or ledger_dict
        txs = led.get("transactions") or []
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            t = tx.get("tx_json") or tx
            if not isinstance(t, dict):
                continue
            if t.get("TransactionType") != "EnableAmendment":
                continue
            if str(t.get("Amendment") or "").upper() != hash_upper:
                continue
            flags = t.get("Flags") or 0
            if flags & 0x00010000 or flags & 0x00020000:
                continue  # majority gained/lost pseudo-tx, not an enable
            idx = led.get("ledger_index") or t.get("ledger_index") or t.get("LedgerSequence")
            close = led.get("close_time")
            idx = int(idx) if idx is not None else None
            return idx, _xrpl_close_to_iso_safe(close)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _lookup_enable_amendment(hash_upper, eta_iso=None, timeout_s: float = 3.0, client=None):
    """Best-effort on-ledger anchor for an amendment's ENABLE event.
    Returns (ledger_index, close_iso) or (None, None) on ANY timeout / error /
    ambiguity. Never guesses; never delays signing past timeout_s.

    Strategy: the enable lands at flag_ledger+1 for the first flag ledger at or
    after the activation ETA. From the validated ledger's index + close time we
    estimate that flag ledger and probe a small window (flag-2 .. flag+6,
    step 256, ledger = flag+1). Without eta we probe back from the validated
    ledger. Own node only (shallow history: recent ledgers reachable)."""
    if not hash_upper:
        return None, None
    try:
        import concurrent.futures as _cf
        if client is None:
            node = os.environ.get("XRPL_LOCAL_NODE") or os.environ.get("XRPL_NODE")
            if not node:
                return None, None
            client = JsonRpcClient(node)

        def _req(**kw):
            resp = client.request(Ledger(**kw))
            return resp.result if hasattr(resp, "result") else resp

        def _probe():
            r = _req(ledger_index="validated")
            led = r.get("ledger") or {}
            vidx = int(led.get("ledger_index") or r.get("ledger_index"))
            vclose = int(led.get("close_time"))
            cands = []
            if eta_iso:
                eta_unix = int(dt.datetime.strptime(eta_iso, "%Y-%m-%dT%H:%M:%SZ")
                               .replace(tzinfo=dt.timezone.utc).timestamp())
                eta_close = eta_unix - 946684800
                est = vidx - int((vclose - eta_close) / 3.7)
                flag = est - (est % 256)
                cands = [flag + 256 * k for k in range(-2, 7)]
            else:
                flag = vidx - (vidx % 256)
                cands = [flag - 256 * k for k in range(0, 12)]
            for f in cands:
                if f <= 0 or f + 1 > vidx:
                    continue
                try:
                    rr = _req(ledger_index=f + 1, transactions=True, expand=True)
                except Exception:  # noqa: BLE001
                    continue
                idx, iso = _parse_enable_amendment(rr, hash_upper)
                if idx is not None:
                    return idx, iso
            return None, None

        ex = _cf.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_probe)
        try:
            return fut.result(timeout=timeout_s)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001 — any doubt -> null
        return None, None


def _xrpl_close_to_iso_safe(close_time):
    """XRPL close-time seconds -> ISO Z, or None. Local, no import cycle."""
    if close_time is None:
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                             time.gmtime(int(close_time) + 946684800))
    except (TypeError, ValueError):
        return None


def build_snapshot(date_str: str, now_utc: dt.datetime | None = None) -> dict:
    """Pure metric collection + structuring. Signing is a separate step
    (sign_snapshot) so tests can drive build without holding a key.

    now_utc is frozen ONCE here and threaded through collect_metrics so
    every v4 metric that uses "current time" (walker age vs cadence) sees
    the same instant. Two dry-runs within a wall-clock second must produce
    byte-identical digests — acceptance gate 4d. Callers that need to
    control time in tests can pass now_utc explicitly."""
    if now_utc is None:
        now_utc = dt.datetime.now(dt.timezone.utc)
    metrics, errors = collect_metrics(now_utc=now_utc)
    started_at = int(now_utc.timestamp())
    snap = {
        "signing_domain": SIGNING_DOMAIN,
        "schema_version": SCHEMA_VERSION,
        "snapshot_date_utc": date_str,
        "snapshot_taken_unix": started_at,
        "metrics": metrics,
        "errors": errors,
    }
    # 2026-09-20 Charlie ruling: attach amendment vote tallies to each
    # daily leaf so any future press citation of /amendments can be
    # cross-checked against a tamper-evident record. Gated by env var
    # so the code lands overnight without changing production output;
    # after Charlie's proving run, flip the env in the LaunchAgent
    # plist and the next scheduled snapshot picks it up (first real
    # leaf carries schema_version=5 in a follow-up commit).
    #
    # 2026-09-21 fix (proving run): `metrics` is a LIST of metric dicts
    # (name/source/unit/value), not a mapping. Append the amendments
    # tally as a well-formed metric entry so it flows through the
    # existing signing/verifying path unchanged — sign_snapshot's
    # leaf_payload hashes {signing_domain, schema_version,
    # snapshot_date_utc, metrics}, so being inside `metrics` means the
    # tally is signed. A top-level `amendments` key would be unsigned
    # decoration a tamperer could edit freely. SCHEMA_VERSION bumps to
    # 5 as the machine-readable marker for "metrics list may contain
    # an entry with name='amendments_block'"; the leaf_payload
    # structure is unchanged so older readers can still verify v5.
    amendments_block = _assemble_amendments_block(now_utc=now_utc)
    if amendments_block is not None:
        # Schema 7 (Charlie, 2026-12-05): attach the recorder's newest
        # flag-ledger round. Deliberately done HERE and not inside
        # _assemble_amendments_block, because that function reads no
        # database at all — it is driven directly by tests with no Postgres,
        # and putting a DB read inside it broke 14 of them. build_snapshot is
        # already the layer that talks to the DB.
        #
        # A failure is never silently omitted: the reason lands in errors and
        # the pre-sign gate blocks on the missing roll_call_round, which is
        # the repo's sanctioned fail-loud path (an exception escaping here
        # would skip walker_health_end instead).
        try:
            _rc_round, _rc_tallies = _collect_roll_call_round(now_utc)
            amendments_block["roll_call_round"] = _rc_round
            for _entry in (amendments_block.get("per_amendment") or {}).values():
                if not isinstance(_entry, dict):
                    continue
                # Enabled / superseded rows keep their exact prior key set;
                # only a live in-flight amendment carries a round tally.
                if _entry.get("enabled") or _entry.get("obsolete"):
                    continue
                _tally = _rc_tallies.get((_entry.get("hash") or "").upper())
                if _tally is not None:
                    _entry["roll_call"] = _tally
        except Exception as e:  # noqa: BLE001 — gate blocks; never crash here
            snap["errors"].append(f"roll_call: {type(e).__name__}: {e}")
        snap["metrics"].append({
            "name": "amendments_block",
            "source": (
                f"amendments_state({amendments_block.get('responding_node_source')}) "
                f"+ amendments_network_votes({amendments_block.get('unl_source')})"
            ),
            "unit": "dict",
            "value": amendments_block,
        })
    return snap


def _pre_sign_gate(snap: dict) -> list[str]:
    """Structural pre-sign gate — Ship A (Charlie ruling 2026-09-23 evening).

    Returns a list of block reasons. Empty list = pass. Non-empty = the
    caller must NOT sign; walker_health.ok=False must be recorded and
    BetterStack pages via staleness. A later sign for the same date
    happens only on Charlie's explicit go (never by the timer, never by
    JJ), and only after the underlying data condition is fixed.

    Gate checks:
      1. All EXPECTED_METRIC_KEYS_SCHEMA_5 are present (missing OR extra
         keys → block, so schema drift can't sneak past).
      2. Every scalar-valued metric is non-zero and non-null, except
         those in PRE_SIGN_ZERO_ALLOWLIST_SCHEMA_5. Metrics in
         PRE_SIGN_NON_SCALAR_SCHEMA_5 are exempt from the zero-check
         (their value is a nested dict; presence is the check).

    Rationale from Charlie's 2026-09-23 21:33 ET ruling:
      - Absolute-zero is PRIMARY because tonight's rwa_onledger_supply_usd
        had no yesterday, and the day-over-day check I originally drafted
        would have passed the 2026-09-24 leaf.
      - Yesterday-comparison stays as a secondary regression check for
        non-zero metrics elsewhere; that's not this function's job.
    """
    reasons: list[str] = []
    metrics = snap.get("metrics") or []

    present = {m.get("name") for m in metrics if isinstance(m, dict) and m.get("name")}

    missing = EXPECTED_METRIC_KEYS_SCHEMA_5 - present
    if missing:
        reasons.append(f"missing_metric_keys:{','.join(sorted(missing))}")
    unexpected = present - EXPECTED_METRIC_KEYS_SCHEMA_5
    if unexpected:
        reasons.append(f"unexpected_metric_keys:{','.join(sorted(unexpected))}")

    for m in metrics:
        if not isinstance(m, dict):
            continue
        name = m.get("name")
        if not name:
            continue
        if name in PRE_SIGN_NON_SCALAR_SCHEMA_5:
            continue
        if name in PRE_SIGN_ZERO_ALLOWLIST_SCHEMA_5:
            continue
        v = m.get("value")
        if v is None:
            reasons.append(f"null_scalar:{name}")
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            reasons.append(f"non_numeric_scalar:{name}:{type(v).__name__}")
            continue
        if fv == 0.0:
            reasons.append(f"zero_scalar:{name}")

    # ── Field-level check INSIDE amendments_block (Charlie, 2026-11-15) ──
    # amendments_block is in PRE_SIGN_NON_SCALAR_SCHEMA_5, so every check
    # above proves only that the metric NAME is present -- none of them look
    # inside the block. That is exactly how 54 leaves (2026-09-22..11-15)
    # shipped `threshold_display` = "28/35", the 80% LINE rather than the
    # activation bar, with a green gate every single night. Checking the
    # expected key set could never have caught it; the bar lives in a field.
    from amendment_threshold import votes_needed as _needed

    for m in metrics:
        if not isinstance(m, dict) or m.get("name") != "amendments_block":
            continue
        block = m.get("value") or {}
        per = block.get("per_amendment") or {}
        for aname, entry in sorted(per.items()):
            nv = (entry or {}).get("network_votes")
            if not nv:
                # enabled / superseded rows carry no vote dict by design.
                continue
            thr = nv.get("threshold")
            val = nv.get("validations")
            if thr is None or val is None:
                reasons.append(f"amendments_block_vote_fields_missing:{aname}")
                continue
            need = nv.get("votes_needed")
            if need is None:
                reasons.append(
                    f"amendments_block_votes_needed_missing:{aname}")
                continue
            expected = _needed(thr, val)
            if need != expected:
                # Wrong bar is worse than no bar: it reads as authoritative.
                reasons.append(
                    f"amendments_block_votes_needed_wrong:{aname}:"
                    f"{need}!={expected}")
        if per and not block.get("threshold_display"):
            reasons.append("amendments_block_threshold_display_missing")

    # ── Roll-call round checks (Charlie, 2026-12-05, schema 7) ────────────
    # Same reasoning as the threshold_display bug above: a tally is a
    # fraction, and a fraction with the wrong denominator reads as
    # authoritative. These assert the denominator IS trusted_available, that
    # unl_size is present but not used as the divisor, that the round is
    # fresh, and that votes_needed comes from the repo's own function rather
    # than being recomputed here.
    from roll_call import votes_needed as _rc_votes_needed

    for m in metrics:
        if not isinstance(m, dict) or m.get("name") != "amendments_block":
            continue
        block = m.get("value") or {}
        rc = block.get("roll_call_round")
        if not rc:
            reasons.append("amendments_block_roll_call_round_missing")
            continue
        if rc.get("denominator_field") != "trusted_available":
            reasons.append(
                f"roll_call_denominator_field_wrong:"
                f"{rc.get('denominator_field')}")
        avail = rc.get("trusted_available")
        if not avail:
            reasons.append("roll_call_trusted_available_missing")
        if rc.get("unl_size") is None:
            reasons.append("roll_call_unl_size_missing")
        age = rc.get("age_seconds")
        if age is None or age > ROLL_CALL_MAX_STALE_SECONDS:
            reasons.append(f"roll_call_round_stale:{age}")
        if avail:
            _expected_need = _rc_votes_needed(avail)
            if rc.get("votes_needed") != _expected_need:
                reasons.append(
                    f"roll_call_votes_needed_wrong:{rc.get('votes_needed')}"
                    f"!={_expected_need}")
        for aname, entry in sorted((block.get("per_amendment") or {}).items()):
            prc = (entry or {}).get("roll_call")
            if not prc:
                # No recorder row for this amendment in the round (enabled,
                # superseded, or simply unvoted) — absence is legitimate.
                continue
            if prc.get("denominator") != avail:
                reasons.append(
                    f"roll_call_denominator_mismatch:{aname}:"
                    f"{prc.get('denominator')}!={avail}")
            if prc.get("unl_size") != rc.get("unl_size"):
                reasons.append(f"roll_call_unl_size_mismatch:{aname}")
            if prc.get("yes_votes") is None:
                reasons.append(f"roll_call_yes_votes_missing:{aname}")

    # ── rwa_onledger_supply_units checks (schema 7) ────────────────────
    for m in metrics:
        if (not isinstance(m, dict)
                or m.get("name") != "rwa_onledger_supply_units"):
            continue
        v = m.get("value") or {}
        toks = v.get("tokens") or []
        if not toks:
            reasons.append("rwa_onledger_supply_units_no_tokens")
        if not v.get("tokens_with_units"):
            reasons.append("rwa_onledger_supply_units_all_null")
        if v.get("units_are_not_summable") is not True:
            # The flag is the disclosure. Without it a reader may sum
            # per-asset units into a meaningless total and cite it.
            reasons.append("rwa_onledger_supply_units_summable_flag_missing")
        if not v.get("as_of_date"):
            reasons.append("rwa_onledger_supply_units_as_of_date_missing")
        # Every token the registry names must have its own entry. A basket
        # folded back into one row is the 2026-12-05 midas defect returning.
        if v.get("registry_tokens_named") != len(toks):
            reasons.append(
                f"rwa_onledger_supply_units_token_count_mismatch:"
                f"{len(toks)}!={v.get('registry_tokens_named')}")
        # No summed figure may appear anywhere in the block.
        for forbidden in ("total", "total_units", "sum", "families"):
            if forbidden in v:
                reasons.append(
                    f"rwa_onledger_supply_units_aggregate_present:{forbidden}")
        seen = set()
        for t in toks:
            if not isinstance(t, dict) or not t.get("token"):
                reasons.append("rwa_onledger_supply_units_token_name_missing")
                continue
            if "," in str(t.get("token")):
                # A comma means a basket label survived into a single entry.
                reasons.append(
                    f"rwa_onledger_supply_units_basket_not_split:"
                    f"{t.get('token')}")
            key = (t.get("xrpl_issuer"), str(t.get("token")).upper())
            if key in seen:
                reasons.append(
                    f"rwa_onledger_supply_units_duplicate_token:{t.get('token')}")
            seen.add(key)
            if "supply_units" not in t:
                reasons.append(
                    f"rwa_onledger_supply_units_field_missing:"
                    f"{t.get('token')}")
            if not t.get("family_slug"):
                reasons.append(
                    "rwa_onledger_supply_units_family_slug_missing")

    return reasons


class PreSignGateBlocked(SystemExit):
    """Raised when _pre_sign_gate returns non-empty reasons. Extends
    SystemExit so main()'s try/finally still runs walker_health_end with
    ok=False, and the process exits with a distinct non-zero code (3)."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__(3)


def sign_snapshot(snap: dict, dry_run: bool = False) -> dict:
    """Add merkle/signature fields and return the complete signed envelope.
    With dry_run=True, computes everything but does not touch disk."""
    priv = load_private_key()
    pub = priv.public_key()
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fp = _fingerprint(pub_raw)

    # Canonical leaf payload — exactly what gets hashed
    leaf_payload = {
        "signing_domain": snap["signing_domain"],
        "schema_version": snap["schema_version"],
        "snapshot_date_utc": snap["snapshot_date_utc"],
        "metrics": snap["metrics"],
    }
    leaf_bytes = _canonical_json(leaf_payload)
    leaf_hash = _hash_leaf(leaf_bytes)

    # Write path: refuse to append to an absent chain (see
    # require_existing_chain). Readers calling load_chain() are unaffected.
    require_existing_chain()
    chain = load_chain()
    leaf_index, all_leaves, replaced = append_or_replace_leaf(
        chain,
        snap["snapshot_date_utc"],
        leaf_hash.hex(),
        next((m["value"] for m in snap["metrics"] if m["name"] == "xrpl_validated_ledger_index"), None),
    )
    # previous_root = merkle root of the leaves BEFORE this one's slot.
    # Computed from all_leaves[0..leaf_index-1] so a same-date re-run
    # (leaf_index preserved from the first attempt) links to the prior
    # day's root, NOT the overwritten first-attempt root. Reading
    # chain["current_root"] here would break the link on re-runs — that
    # was the 2026-09-04 chain_link_mismatch defect.
    previous_root = _merkle_root(all_leaves[:leaf_index]).hex() if leaf_index > 0 else None
    current_root = _merkle_root(all_leaves)
    audit_path = _merkle_audit_path(all_leaves, leaf_index)

    # Sign the envelope summary (NOT the leaf payload directly — signing
    # the envelope binds the leaf to its chain position and the resulting
    # root, so an attacker can't lift a signature onto a different chain.)
    envelope_summary = {
        "signing_domain": snap["signing_domain"],
        "schema_version": snap["schema_version"],
        "snapshot_date_utc": snap["snapshot_date_utc"],
        "leaf_hash": leaf_hash.hex(),
        "leaf_index": leaf_index,
        "leaves_total": len(all_leaves),
        "chain_root": current_root.hex(),
        "previous_root": previous_root,
    }
    sig = priv.sign(_canonical_json(envelope_summary))

    signed = {
        **snap,
        "leaf_hash": leaf_hash.hex(),
        "leaf_index": leaf_index,
        "leaves_total": len(all_leaves),
        "chain_root": current_root.hex(),
        "previous_root": previous_root,
        "audit_path": audit_path,
        "signature_ed25519": sig.hex(),
        "signing_pubkey_fingerprint": fp,
        "pubkey_url": PUBKEY_URL,
        "verifier_spec_url": VERIFIER_SPEC_URL,
        "verifier_instructions": f"See {VERIFIER_SPEC_URL}",
    }

    if not dry_run:
        _update_schema_version_history(chain, snap["snapshot_date_utc"])
        chain["schema_version"] = SCHEMA_VERSION
        chain["pubkey_url"] = PUBKEY_URL
        chain["verifier_spec_url"] = VERIFIER_SPEC_URL
        chain["current_root"] = current_root.hex()
        # Dedup by date — mirror the leaf-replacement logic elsewhere in
        # this module. Original bug 2026-09-07: a stale cron kick fired
        # signed_snapshot a second time; leaves correctly replaced (Friday
        # fix) but root_history bare-appended, producing two entries for
        # one date. On a re-stamp: overwrite the existing entry's root
        # with the current-run root, preserving one-row-per-date and
        # matching the fact that only one leaf-per-date exists.
        _rh = chain.setdefault("root_history", [])
        _target = {
            "date": snap["snapshot_date_utc"],
            "root": current_root.hex(),
        }
        _existing_idx = next(
            (i for i, e in enumerate(_rh)
             if isinstance(e, dict) and e.get("date") == snap["snapshot_date_utc"]),
            None,
        )
        if _existing_idx is None:
            _rh.append(_target)
        else:
            _rh[_existing_idx] = _target
        write_chain(chain)
        write_signed_snapshot(signed)

    return signed


def _update_schema_version_history(chain: dict, snapshot_date: str):
    """Maintain chain.json's schema_version_history array (§3 ruling).
    Records the version transition: closes the outgoing version's row
    with last_snapshot_date, opens the incoming version's row with
    first_snapshot_date. Idempotent — re-runs of the same-day stamp
    don't duplicate rows."""
    history = chain.setdefault("schema_version_history", [])
    prev_version = chain.get("schema_version")

    if prev_version is not None and prev_version != SCHEMA_VERSION:
        # Close the outgoing version's row IF not already recorded.
        closed = any(
            row.get("version") == prev_version and "last_snapshot_date" in row
            for row in history
        )
        if not closed:
            history.append({
                "version": prev_version,
                "last_snapshot_date": _last_snapshot_date_for_version(
                    chain, prev_version, snapshot_date
                ),
            })
        opened = any(
            row.get("version") == SCHEMA_VERSION and "first_snapshot_date" in row
            for row in history
        )
        if not opened:
            history.append({
                "version": SCHEMA_VERSION,
                "first_snapshot_date": snapshot_date,
            })
    elif not history and prev_version == SCHEMA_VERSION:
        # First run under a new-version chain that predates the history
        # array — bootstrap a single row so future transitions have context.
        history.append({
            "version": SCHEMA_VERSION,
            "first_snapshot_date": snapshot_date,
        })


def _last_snapshot_date_for_version(chain: dict, prev_version: int, incoming_date: str) -> str:
    """Best-effort last-snapshot date under the outgoing version. We don't
    record per-leaf schema_version in chain.json today, so the closest
    honest answer is the newest leaf date strictly before today's stamp.
    Falls back to the incoming date if the chain has no prior leaves
    (edge case: brand-new chain jumping straight to v4)."""
    prior_dates = [
        leaf["date"] for leaf in chain.get("leaves", [])
        if leaf.get("date") and leaf["date"] < incoming_date
    ]
    if prior_dates:
        return max(prior_dates)
    return incoming_date


def write_signed_snapshot(signed: dict):
    os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
    path = os.path.join(SNAPSHOTS_DIR, f"{signed['snapshot_date_utc']}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(signed, f, sort_keys=True, separators=(",", ":"))
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# Verification (round-trip)
# ---------------------------------------------------------------------------

def verify_snapshot_file(date_str: str) -> tuple[bool, list[str]]:
    """Disk path: load the snapshot file for `date_str` and delegate to
    verify_envelope. Kept for CLI parity and as a fallback when PG is
    unavailable."""
    path = os.path.join(SNAPSHOTS_DIR, f"{date_str}.json")
    if not os.path.exists(path):
        return False, [f"snapshot file not found: {path}"]
    with open(path) as f:
        signed = json.load(f)
    return verify_envelope(signed)


def verify_envelope(signed: dict) -> tuple[bool, list[str]]:
    """Independent verification path: re-derives the leaf hash from the
    payload, checks the signature against the public key, checks the
    audit path against the current chain root. Mirrors what a third-party
    verifier would do — no shared state with the writer. Takes the parsed
    envelope dict directly so the same code path can verify a disk file
    or a Postgres-served envelope without an intermediate write."""
    issues = []

    # 1) Re-derive leaf hash from the canonical payload
    leaf_payload = {
        "signing_domain": signed["signing_domain"],
        "schema_version": signed["schema_version"],
        "snapshot_date_utc": signed["snapshot_date_utc"],
        "metrics": signed["metrics"],
    }
    expected_leaf_hash = _hash_leaf(_canonical_json(leaf_payload)).hex()
    if expected_leaf_hash != signed["leaf_hash"]:
        issues.append(f"leaf_hash mismatch (file claims {signed['leaf_hash']}, derived {expected_leaf_hash})")

    # 2) Verify the signature against the envelope summary
    envelope_summary = {
        "signing_domain": signed["signing_domain"],
        "schema_version": signed["schema_version"],
        "snapshot_date_utc": signed["snapshot_date_utc"],
        "leaf_hash": signed["leaf_hash"],
        "leaf_index": signed["leaf_index"],
        "leaves_total": signed["leaves_total"],
        "chain_root": signed["chain_root"],
        "previous_root": signed["previous_root"],
    }
    pub = load_public_key()
    try:
        pub.verify(bytes.fromhex(signed["signature_ed25519"]), _canonical_json(envelope_summary))
    except InvalidSignature:
        issues.append("Ed25519 signature did NOT verify against published pubkey")

    # 3) Verify audit path → claimed chain root
    leaf_hash_bytes = bytes.fromhex(signed["leaf_hash"])
    root_bytes = bytes.fromhex(signed["chain_root"])
    if not _verify_audit_path(leaf_hash_bytes, signed["audit_path"], root_bytes):
        issues.append("audit_path does NOT reconstruct claimed chain_root")

    # 4) Cross-check fingerprint
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    expected_fp = _fingerprint(pub_raw)
    if expected_fp != signed["signing_pubkey_fingerprint"]:
        issues.append(f"pubkey fingerprint mismatch (file={signed['signing_pubkey_fingerprint']}, local={expected_fp})")

    # 5) Chain link: previous_root must equal the merkle root at the
    # slot immediately before this leaf. Catches the 2026-09-04 double-
    # run defect where a same-date re-run stored previous_root pointing
    # at its own overwritten first attempt instead of the prior day's
    # chain_root. Two evidence sources, in order of preference:
    #   (a) chain.json is present locally  → recompute merkle_root
    #       over leaves[0..leaf_index-1] and compare
    #   (b) prior day's signed snapshot file is on disk → compare its
    #       chain_root against this file's previous_root
    # A verifier with neither gets a soft note, not a hard failure —
    # the chain-link claim is unprovable without external evidence.
    leaf_index = signed.get("leaf_index")
    prev_root_claimed = signed.get("previous_root")
    if leaf_index == 0:
        if prev_root_claimed not in (None, ""):
            issues.append(
                f"chain_link: leaf_index=0 should have previous_root=None, "
                f"file has {prev_root_claimed}"
            )
    else:
        chain_link_verified = False
        # Path (a): recompute from chain.json
        try:
            if os.path.exists(CHAIN_PATH):
                with open(CHAIN_PATH) as f:
                    chain = json.load(f)
                leaves = chain.get("leaves", [])
                if len(leaves) > leaf_index:
                    prev_hashes = [bytes.fromhex(le["leaf_hash"]) for le in leaves[:leaf_index]]
                    prev_root_computed = _merkle_root(prev_hashes).hex()
                    if prev_root_computed != prev_root_claimed:
                        issues.append(
                            f"chain_link: previous_root mismatch "
                            f"(file={prev_root_claimed[:24]}…, "
                            f"chain.json[0..{leaf_index-1}]={prev_root_computed[:24]}…)"
                        )
                    chain_link_verified = True
        except Exception as e:
            issues.append(f"chain_link: chain.json read failed: {type(e).__name__}: {e}")
        # Path (b): prior-day file cross-check (also runs if chain.json worked,
        # as an extra check that prior-day chain_root == our previous_root)
        try:
            date_str = signed.get("snapshot_date_utc") or ""
            if date_str:
                d = dt.date.fromisoformat(date_str) - dt.timedelta(days=1)
                prior_path = os.path.join(SNAPSHOTS_DIR, f"{d.isoformat()}.json")
                if os.path.exists(prior_path):
                    with open(prior_path) as f:
                        prior = json.load(f)
                    prior_chain_root = prior.get("chain_root")
                    if prior_chain_root and prior_chain_root != prev_root_claimed:
                        issues.append(
                            f"chain_link: previous_root != prior-day chain_root "
                            f"(prior {d.isoformat()}.chain_root={prior_chain_root[:24]}…, "
                            f"our previous_root={prev_root_claimed[:24]}…)"
                        )
                    chain_link_verified = True
        except Exception:
            pass
        if not chain_link_verified:
            issues.append(
                "chain_link: could not verify (no chain.json and no prior-day file "
                "on disk) — verifier should fetch prior-day snapshot to complete"
            )

    return (not issues), issues


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def summarize(signed: dict) -> str:
    return (
        f"date={signed['snapshot_date_utc']} "
        f"metrics={len(signed['metrics'])} "
        f"errors={len(signed.get('errors') or [])} "
        f"leaf_index={signed['leaf_index']}/{signed['leaves_total']} "
        f"chain_root={signed['chain_root'][:16]}…"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--generate-keys", action="store_true", help="One-time Ed25519 keygen.")
    parser.add_argument("--print-pubkey", action="store_true", help="Show pubkey + fingerprint + DNS TXT draft.")
    parser.add_argument("--dry-run", action="store_true", help="Build + sign + verify, but write nothing.")
    parser.add_argument(
        "--init-chain", action="store_true",
        help=("Authorise starting a NEW chain when chain.json is absent. "
              "Without it, signing into an empty tree is a hard error. Only "
              "correct for a genuine first-ever run."))
    parser.add_argument("--verify", metavar="YYYY-MM-DD", help="Verify a stored snapshot file.")
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="Override snapshot date (default: today UTC).")
    parser.add_argument(
        "--force", action="store_true",
        help="Overwrite an existing leaf for the target date. Off by default: "
             "the walker refuses to re-sign a date that already has a leaf on "
             "disk (Tier 0 debounce, 2026-09-19). Use only for corrective "
             "anchors (see ONLEDGER_ANCHOR_SPEC.md Type B).",
    )
    args = parser.parse_args()

    # Route the flag through the env var so both entry forms land on the one
    # check inside require_existing_chain().
    if getattr(args, "init_chain", False):
        os.environ[INIT_CHAIN_ENV] = "1"

    if args.generate_keys:
        return generate_keys()
    if args.print_pubkey:
        return print_pubkey()
    if args.verify:
        ok, issues = verify_snapshot_file(args.verify)
        if ok:
            print(f"VERIFIED {args.verify}: signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK.")
            return 0
        print(f"VERIFICATION FAILED for {args.verify}:")
        for it in issues:
            print(f"  - {it}")
        return 1

    date_str = args.date or dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")

    # DEBOUNCE (2026-09-19 Tier 0: a chain job never re-signs a date).
    # Same-day RunAtLoad after a cold boot with different walker inputs
    # was observed 2026-09-19 17:28 ET during the anchor-#7 pull-plug
    # test: the walker recomputed a new leaf (4d8c2c9a) with post-boot
    # metrics, orphaning anchor #7's on-ledger chain_root (b202095a).
    # An hour of manual PG + disk + chain.json restoration followed.
    # Debounce sits BEFORE walker_health start so the skip path leaves
    # walker_health untouched: real silence (walker not firing at all)
    # still pages via the freshness canary; benign RunAtLoad double-fire
    # is a silent no-op. --force overrides (corrective anchors only).
    leaf_path = os.path.join(SNAPSHOTS_DIR, f"{date_str}.json")
    if not args.dry_run and not args.force and os.path.exists(leaf_path):
        print(
            f"[signed_snapshot] leaf exists, skipping: {leaf_path} "
            f"(--force to overwrite)"
        )
        return 0

    _wh_db = None
    if not args.dry_run:
        try:
            import db as _wh_db_mod
            _wh_db = _wh_db_mod
            _wh_db.write_walker_health_start("signed_snapshot", cadence_seconds=WALKER_CADENCE_SECONDS)
        except Exception:
            _wh_db = None

    _ok = False
    _msg = "init"
    try:
        snap = build_snapshot(date_str)

        # Pre-sign gate — Ship A (Charlie ruling 2026-09-23 evening).
        # Runs on scheduled AND --force runs. Corrective anchors that
        # intentionally accept a 0/missing metric are Charlie's explicit
        # decision and require a source-fix + re-run (never a gate skip).
        gate_reasons = _pre_sign_gate(snap)
        if gate_reasons:
            _msg = "pre_sign_gate_blocked: " + " | ".join(gate_reasons)
            print(f"[signed_snapshot] PRE-SIGN GATE BLOCKED for {date_str}:",
                  file=sys.stderr, flush=True)
            for r in gate_reasons:
                print(f"  - {r}", file=sys.stderr, flush=True)
            print(f"[signed_snapshot] no leaf written; walker_health ok=False; "
                  f"BetterStack will page via staleness.",
                  file=sys.stderr, flush=True)
            raise PreSignGateBlocked(gate_reasons)

        try:
            signed = sign_snapshot(snap, dry_run=args.dry_run)
        except ChainMissingError as e:
            # Non-zero exit decided HERE, not by the exception's type. The
            # reverted PR #162 encoded it as a SystemExit subclass, which
            # escaped a caller's `except Exception` and killed a web worker.
            print(f"[signed_snapshot] REFUSING to sign: {e}",
                  file=sys.stderr, flush=True)
            return 4
        print(summarize(signed))

        if args.dry_run:
            print("(dry-run: nothing written)")
            return 0

        # Self-verify what we just wrote — catches any I/O round-trip surprise
        ok, issues = verify_snapshot_file(date_str)
        if not ok:
            print("POST-WRITE VERIFY FAILED:")
            for it in issues:
                print(f"  - {it}")
            _msg = f"post-write verify FAILED: {'; '.join(issues)}"
            return 2
        print(f"post-write verify: OK")

        # Mirror to Postgres so Render (which has no disk access to this file)
        # can serve /.well-known/snapshots/<date>.json globally. Disk is the
        # source of truth; PG failure here is logged and ignored — next run
        # will replay the upsert and the mirror catches up.
        # Mirror to Postgres (loud since 2026-09-06 — db.write_signed_snapshot
        # now RAISES via _log_err_and_raise if the Neon write fails). The
        # disk file is still the source of truth, but a mirror failure means
        # Render is serving a stale envelope for the newest date — that's a
        # real problem worth flipping walker_health red so BetterStack pages,
        # not silently continuing with "post-write verify: OK" + "postgres
        # mirror: FAILED" as we did through Aug/early-Sep.
        try:
            import db
        except Exception as e:
            print(f"postgres mirror: ERROR import failed: {type(e).__name__}: {e}", file=sys.stderr)
            _ok = False
            _msg = f"postgres mirror import failed: {type(e).__name__}: {e}"
            raise
        if db.pg_available():
            try:
                mirrored = db.write_signed_snapshot(
                    envelope=signed,
                    current_root=signed["chain_root"],
                    leaves_total=signed["leaves_total"],
                    schema_version=signed["schema_version"],
                )
                print(f"postgres mirror: {'OK' if mirrored else 'FAILED (disk intact, retry next run)'}")
            except Exception as e:
                print(f"postgres mirror: ERROR {type(e).__name__}: {e}", file=sys.stderr)
                _ok = False
                _msg = f"postgres mirror failed: {type(e).__name__}: {e}"
                raise
        else:
            print("postgres mirror: skipped (DATABASE_URL not set)")

        _ok = True
        _msg = (f"signed+verified path=signed_snapshots/{date_str}.json "
                f"metrics={len(signed.get('metrics', []))} "
                f"root={signed['chain_root'][:16]}")
        return 0
    except Exception as e:
        _msg = f"{type(e).__name__}: {e}"
        raise
    finally:
        if _wh_db is not None:
            _wh_db.write_walker_health_end("signed_snapshot", ok=_ok, message=_msg)


if __name__ == "__main__":
    sys.exit(main())
