"""Standalone one-shot walker for the /cold-storage escrow browser.

Invoked by com.charliebruce.xrpldashboard.escrow_walker.plist on a
30-min cadence. Each run iterates the tracked Ripple monthly-release
cohort (category=ripple in named_accounts.json, minus the RLUSD
issuer), pulls account_objects(type=escrow) via xrpl_client.get_client
(local rippled primary, s1/s2 fallback), and replaces the
escrows_snapshot table in Postgres.

The /cold-storage route reads through escrow_snapshot.py (5-min TTL
cache over the Postgres table). It never touches the XRPL node
directly for the browser/calendar sections.

v1 = replace-on-write (~102 rows per pass; simple, always current).
This table stays the "live state" view and is deliberately lossy: last
pass wins, no history.

The "realized releases per month" door marked here on 2026-10-14 was
WALKED THROUGH on 2026-11-01, but NOT as the escrows_history table this
note originally proposed. What shipped:

  * table  escrow_unlock_events  (migrations/2026_11_01_escrow_unlock_events.sql)
  * walker scripts/escrow_unlock_walker.py  (daily, 3-day lookback)
  * page   the monthly release history section on /cold-storage

Two things changed from the original sketch, both deliberate:
  * the PK is tx_hash, not (owner, sequence, observed_ledger_index) —
    Escrow ledger objects carry no top-level Sequence field, so that key
    cost an extra account_tx round trip per row to reconstruct;
  * it records TRANSACTIONS (EscrowFinish/EscrowCreate from account_tx),
    not successive states of an Escrow object, because "what was released
    in month M" is a question about transactions.

So do NOT add an escrows_history sibling to this walker. If you need
realized release history, read escrow_unlock_events. This walker and that
one share only _classify_amount (imported there, so the two surfaces
cannot disagree about how an Amount was read) and the cohort filter.

TokenEscrow: each row's Amount shape is inspected. Any IOU/MPT
denomination trips denom != 'XRP' and the read layer exposes
`token_escrow_observed=True`, which the template surfaces without
any code change here.
"""

import logging
import sys

from xrpl.models.requests import AccountObjects

import db
from cold_storage import _load_named
from xrpl_client import get_client

# Mirrors launchd/com.charliebruce.xrpldashboard.escrow_walker.plist
# StartInterval. Read by /walker_health for per-row staleness thresholds.
WALKER_CADENCE_SECONDS = 1800

logger = logging.getLogger("escrow_walker")


def _tracked_cohort():
    """Ripple monthly-release cohort — same filter escrow_supply uses,
    minus the RLUSD issuer (which never owns XRP escrows anyway; the
    scan confirmed 0)."""
    named = _load_named()
    return [
        (addr, meta)
        for addr, meta in named.items()
        if isinstance(meta, dict)
        and meta.get("category") == "ripple"
        and "RLUSD" not in (meta.get("name") or "")
    ]


def _classify_amount(amt):
    """Return (denom, amount_drops, amount_json) for the escrow's Amount
    field. XRP escrows have string drops; IOU escrows have {currency,
    issuer, value}; MPT escrows have {mpt_issuance_id, value}."""
    if isinstance(amt, str):
        try:
            return "XRP", int(amt), amt
        except (TypeError, ValueError):
            return "XRP", None, amt
    if isinstance(amt, dict):
        if "mpt_issuance_id" in amt:
            return "MPT", None, amt
        return "IOU", None, amt
    return "XRP", None, amt


def _scan_account(client, address):
    """Paginate account_objects(type=escrow) for one account. Returns
    (list of raw escrow objects, ledger_index) or (None, None) on RPC
    error (caller decides whether to hard-fail or soft-skip).

    The ledger index matters: every row written from this pass is a
    snapshot OF a specific validated ledger, and without it the stored
    rows can only be stamped with a wall-clock fetch time. We request
    ledger_index="validated", and the response echoes which ledger that
    resolved to -- so capture it rather than discarding it.
    """
    out, marker, led = [], None, None
    while True:
        req = AccountObjects(
            account=address,
            type="escrow",
            limit=400,
            marker=marker,
            ledger_index="validated",
        )
        try:
            resp = client.request(req)
        except Exception as e:
            logger.warning("account_objects failed account=%s err=%s", address, e)
            # Two values, not a bare None: collect_snapshot() unpacks this
            # return into `objs, acct_led` BEFORE it can test for None, so a
            # bare None raises TypeError and kills the whole run. Observed
            # 2026-12-26 during the Wi-Fi outage, when every RPC raised.
            return None, None
        result = resp.result or {}
        if result.get("error"):
            logger.warning("account_objects rpc-error account=%s err=%s",
                           address, result.get("error"))
            return None, None
        out.extend(result.get("account_objects") or [])
        if led is None:
            led = result.get("ledger_index")
        marker = result.get("marker")
        if not marker:
            break
    return out, led


def collect_snapshot():
    """Iterate the tracked cohort, produce (rows, snapshot_ledger_index,
    stats). Rows are shaped for db.replace_escrows_snapshot."""
    cohort = _tracked_cohort()
    client = get_client("escrow_walker")

    rows = []
    ok = err = 0
    snap_ledger = None
    for addr, meta in cohort:
        objs, acct_led = _scan_account(client, addr)
        if objs is None:
            err += 1
            continue
        ok += 1
        # First responding account fixes the snapshot's ledger. Later
        # accounts may resolve a ledger or two later; we record the
        # first rather than the last so the stamp never claims a ledger
        # newer than some of the rows it covers.
        if snap_ledger is None and acct_led:
            snap_ledger = acct_led
        for obj in objs:
            denom, drops, amt_json = _classify_amount(obj.get("Amount"))
            ledger_hash = obj.get("index")
            if not ledger_hash:
                # Every ledger object carries `index`; missing it means the
                # response is malformed. Skip rather than fabricate a PK.
                logger.warning("escrow object missing 'index' account=%s", addr)
                continue
            rows.append({
                "ledger_index_hash": ledger_hash,
                "owner": addr,
                "owner_name": meta.get("name"),
                "destination": obj.get("Destination"),
                "denom": denom,
                "amount_drops": drops,
                "amount_json": amt_json,
                "finish_after": obj.get("FinishAfter"),
                "cancel_after": obj.get("CancelAfter"),
                "condition_present": bool(obj.get("Condition")),
                "previous_txn_id": obj.get("PreviousTxnID"),
                "previous_txn_lgr_seq": obj.get("PreviousTxnLgrSeq"),
            })
    return rows, snap_ledger, {"ok": ok, "err": err, "cohort_size": len(cohort)}


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    db.write_walker_health_start("escrow_walker",
                                 cadence_seconds=WALKER_CADENCE_SECONDS)
    ok = False
    message = None
    try:
        rows, snap_ledger, stats = collect_snapshot()
        if stats["ok"] == 0:
            # Every account failed — don't clobber the previous snapshot
            # with an empty one. walker_health marks failure; next cycle
            # retries. Same pattern as rlusd_refresher_walker.
            message = (f"all_accounts_failed "
                       f"cohort_size={stats['cohort_size']}")
            logger.error("no accounts responded; leaving previous snapshot")
        else:
            wrote = db.replace_escrows_snapshot(rows, snap_ledger)
            if wrote:
                ok = True
                message = (f"rows={len(rows)} "
                           f"accounts_ok={stats['ok']}/{stats['cohort_size']} "
                           f"accounts_err={stats['err']}")
                logger.info(message)
            else:
                message = "pg_write_failed"
                logger.error("replace_escrows_snapshot returned False")
    except Exception as exc:
        message = f"exception: {type(exc).__name__}: {exc}"
        raise
    finally:
        db.write_walker_health_end("escrow_walker", ok=ok, message=message)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
