"""Mac tunnel health canary.

Charlie ruling 2026-09-07 evening: the Mac-side cloudflared connector
(tunnel `xrpld-mac`, carries sig.xrpldashboard.com -> 127.0.0.1:8842)
needs the same drift-guard coverage the Lenovo xrpldashboard-mcp
connector already has via its systemd watcher + l1_pager. Any Mac-side
outage silently drops sig-receipt signing -- /check.json fails open
(sig_status=sig_unreachable), which is not paging-worthy on a single
call but IS paging-worthy on any sustained gap.

REDESIGNED 2026-12-03 (Charlie go, after a real incident). The old
`cloudflared tunnel list` check is GONE. It called the Cloudflare
control-plane REST API, so a Cloudflare-side outage read as "zero edge
connections" on a connector that was up 22 days and serving traffic
normally. On 2026-12-03 that API returned `503 Service Unavailable` and
the canary logged `cloudflared_list_rc_1` / `cloudflared_list_timeout`
four times, reaching consecutive_failures=3 and tripping both pager
arms, while the tunnel was healthy throughout.

Three local checks replace it. None touches the Cloudflare API:

  * launchd job for the tunnel is `running`;
  * the connector's own LOCAL metrics server (`--metrics
    127.0.0.1:20241`) answers `GET /ready` with HTTP 200 AND
    `readyConnections >= 1`;
  * sig.xrpldashboard.com returns exactly 403 without an Access token
    (a dead tunnel gives 502/504; 403 proves edge -> origin).

Two further rules, both learned from the same incident:

  * A tick that fails is not a FAILURE yet. The canary reports failure
    only after TWO CONSECUTIVE failing ticks, so one flap in a probe
    cannot read as an outage. The streak persists in a small state file
    because each tick is a fresh process.
  * Every failure reason carries the probe's own evidence -- status,
    body prefix, stderr -- instead of discarding it. The old code
    captured `result.stderr` and dropped it, which is precisely why the
    503 was invisible and had to be found by hand.

Cadence: 5 min (StartInterval 300). Cheap: one `launchctl print`, one
loopback HTTP GET, one HTTPS HEAD-equivalent. Writes to walker_health;
L1 pager reads findings_count / consecutive_failures.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.request

try:  # house convention: geoip_health_canary.py, rlusd_live.py, token_issuer_flags_walker.py
    import certifi
except ImportError:  # pragma: no cover - certifi is in the venv; degrade loudly, don't crash
    certifi = None


WALKER_NAME = "mac_tunnel_health_canary"
LAUNCHD_LABEL = "com.charliebruce.xrpldashboard.mac_tunnel"
READY_URL = "http://127.0.0.1:20241/ready"
SIG_URL = "https://sig.xrpldashboard.com/"
SIG_EXPECT_STATUS = 403
CADENCE_SECONDS = 300
FAIL_AFTER_CONSECUTIVE = 2
STATE_PATH = os.path.expanduser("~/.cache/xrpldashboard/mac_tunnel_canary_state.json")
PROBE_TIMEOUT = 10
BODY_PREFIX_CHARS = 160


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def log_failure(message: str) -> None:
    """Every failure line gets an ISO-8601 UTC timestamp and the walker name.

    Charlie, 2026-12-03 (option 3). The previous version wrote bare
    `[mac_tunnel_canary] ...` lines with no date, which made its own
    history undatable: two Neon auth failures sat in the err.log and
    could only be bounded to a 22-day window from the file's birth and
    mtime, never pinned to a day. Anything written to stderr goes
    through here.
    """
    print(f"{_now_iso()} [{WALKER_NAME}] {message}", file=sys.stderr, flush=True)


def _clip(text: str | None, limit: int = BODY_PREFIX_CHARS) -> str:
    if not text:
        return ""
    flat = " ".join(str(text).split())
    return flat[:limit]


def _uid() -> str:
    return str(os.getuid())


def sig_ssl_context() -> ssl.SSLContext | None:
    """TLS context for the HTTPS probe, trusting certifi's CA bundle.

    This interpreter is the python.org framework build
    (`sys.base_prefix` = /Library/Frameworks/Python.framework/Versions/3.14)
    whose "Install Certificates.command" has never been run, so
    `ssl.get_default_verify_paths().openssl_cafile` points at
    `.../etc/openssl/cert.pem` which DOES NOT EXIST. The consequence is
    that a bare `ssl.create_default_context()` loads **0** CA
    certificates and every HTTPS call raises
    `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`.

    Verified 2026-12-03: the first live tick of the redesigned canary
    failed on exactly that, reporting `sig_unreachable` while `curl`
    (which uses the system trust store, not Python's) got 403 from the
    same URL. The tunnel was healthy; the probe was not.

    Passing `cafile=certifi.where()` loads 118 CAs and is independent of
    the interpreter's broken default, so this cannot regress if the
    framework's cert.pem stays missing.
    """
    if certifi is None:
        return None
    return ssl.create_default_context(cafile=certifi.where())


# --------------------------------------------------------------- fetchers ---
# Split out so the classifiers below are pure and testable without a
# network, a launchd, or a running connector.


def _fetch_url(url: str, timeout: int = PROBE_TIMEOUT,
               context: ssl.SSLContext | None = None) -> tuple[int | None, str, str]:
    """Return (status, body, error). status None means no HTTP reply at all.

    `context` is passed through to urlopen for HTTPS probes; urllib
    ignores it for plain http, so the loopback /ready probe is unaffected.
    """
    req = urllib.request.Request(url, headers={"User-Agent": f"{WALKER_NAME}/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
            return resp.status, body, ""
    except urllib.error.HTTPError as e:  # a real HTTP status, just not 2xx
        try:
            body = e.read(4096).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return e.code, body, ""
    except Exception as e:  # noqa: BLE001 - URLError, timeout, DNS, refused
        return None, "", f"{type(e).__name__}: {e}"


def _run_launchctl(timeout: int = PROBE_TIMEOUT):
    return subprocess.run(
        ["launchctl", "print", f"gui/{_uid()}/{LAUNCHD_LABEL}"],
        capture_output=True, text=True, timeout=timeout,
    )


# ------------------------------------------------------------ classifiers ---


def classify_launchd(result, exc: Exception | None = None) -> tuple[bool, str]:
    """Return (ok, reason). Carries rc and stderr into the reason."""
    if exc is not None:
        if isinstance(exc, subprocess.TimeoutExpired):
            return False, "launchctl_print_timeout"
        if isinstance(exc, FileNotFoundError):
            return False, "launchctl_missing"
        return False, f"launchctl_error_{type(exc).__name__}"
    if result.returncode != 0:
        return False, (f"launchctl_print_rc_{result.returncode} "
                       f"stderr={_clip(result.stderr)}")
    if "state = running" not in result.stdout:
        return False, "launchd_state_not_running"
    return True, "running"


def classify_ready(status: int | None, body: str, error: str) -> tuple[bool, str, int]:
    """Return (ok, reason, ready_connections).

    Two distinct failure classes, deliberately NOT merged:
      * ready_unreachable      -- the probe could not get a 200 (the
                                  METRICS endpoint is the problem)
      * ready_zero_connections -- a clean 200 saying zero connections
                                  (the CONNECTOR is the problem)
    Only the second is evidence the tunnel itself is down.
    """
    if status is None:
        return False, f"ready_unreachable error={_clip(error)}", 0
    if status != 200:
        return False, (f"ready_unreachable status={status} "
                       f"body={_clip(body)}"), 0
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        return False, (f"ready_unreachable status=200 unparseable_body "
                       f"body={_clip(body)}"), 0
    if not isinstance(payload, dict) or "readyConnections" not in payload:
        return False, (f"ready_unreachable status=200 no_readyConnections "
                       f"body={_clip(body)}"), 0
    try:
        count = int(payload["readyConnections"])
    except (TypeError, ValueError):
        return False, (f"ready_unreachable status=200 "
                       f"non_numeric_readyConnections body={_clip(body)}"), 0
    if count < 1:
        return False, f"ready_zero_connections status=200 readyConnections={count}", 0
    return True, f"ready_{count}_connections", count


def classify_sig(status: int | None, body: str, error: str) -> tuple[bool, str]:
    """Return (ok, reason). Exactly 403 is the pass; anything else fails.

    403 is Cloudflare Access refusing an unauthenticated request, which
    proves the request reached the edge AND the tunnel's hostname is
    routed. A dead tunnel answers 502/504.
    """
    if status is None:
        return False, f"sig_unreachable error={_clip(error)}"
    if status != SIG_EXPECT_STATUS:
        return False, (f"sig_unexpected_status status={status} "
                       f"expected={SIG_EXPECT_STATUS} body={_clip(body)}")
    return True, f"sig_{status}_as_expected"


# ------------------------------------------------------------ streak state ---


def load_streak(path: str = STATE_PATH) -> int:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("consecutive_raw_failures", 0))
    except Exception:  # noqa: BLE001 - missing/corrupt state starts clean
        return 0


def save_streak(streak: int, path: str = STATE_PATH) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"consecutive_raw_failures": streak,
                       "updated_at": _now_iso()}, fh)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 - never fail the tick over state
        log_failure(f"streak state write failed: {type(e).__name__}: {e}")


def decide(raw_ok: bool, prior_streak: int,
           fail_after: int = FAIL_AFTER_CONSECUTIVE) -> tuple[bool, int, str]:
    """Return (reported_ok, new_streak, note).

    One failing tick is absorbed; the second consecutive one reports.
    """
    if raw_ok:
        return True, 0, "healthy"
    streak = prior_streak + 1
    if streak >= fail_after:
        return False, streak, f"failing_{streak}_consecutive"
    return True, streak, f"pending_{streak}_of_{fail_after}"


# ------------------------------------------------------------------ health ---


def _write_walker_health(ok: bool, findings: list[dict], ready_count: int,
                         note: str, raw_ok: bool) -> None:
    try:
        sys.path.insert(0, "/Users/charliebruce/xrpl_test")
        import db
        if not db.pg_available():
            log_failure("pg unavailable; skipping walker_health write")
            return
        # ROUTED through the two canonical functions (Charlie, 2026-12-01),
        # so a walker cannot report health without leaving a walker_runs row.
        msg = json.dumps({
            "ok": ok, "raw_ok": raw_ok, "note": note,
            "ready_connections": ready_count,
            "connection_count": ready_count,  # back-compat key for readers
            "findings": findings,
        })
        db.write_walker_health_start(WALKER_NAME, cadence_seconds=CADENCE_SECONDS)
        db.write_walker_health_end(WALKER_NAME, ok=ok, message=msg,
                                   findings_count=len(findings))
    except Exception as e:  # noqa: BLE001
        log_failure(f"walker_health write failed: {type(e).__name__}: {e}")


def main() -> int:
    # launchd
    try:
        launchd_ok, launchd_reason = classify_launchd(_run_launchctl())
    except Exception as e:  # noqa: BLE001
        launchd_ok, launchd_reason = classify_launchd(None, exc=e)

    # local readiness (replaces the Cloudflare API call)
    r_status, r_body, r_err = _fetch_url(READY_URL)
    ready_ok, ready_reason, ready_count = classify_ready(r_status, r_body, r_err)

    # edge -> origin. Explicit certifi trust: this interpreter's default
    # context carries 0 CAs (see sig_ssl_context).
    s_status, s_body, s_err = _fetch_url(SIG_URL, context=sig_ssl_context())
    sig_ok, sig_reason = classify_sig(s_status, s_body, s_err)

    findings: list[dict] = []
    if not launchd_ok:
        findings.append({"axis": "launchd", "reason": launchd_reason})
    if not ready_ok:
        findings.append({"axis": "ready", "reason": ready_reason})
    if not sig_ok:
        findings.append({"axis": "sig", "reason": sig_reason})

    raw_ok = launchd_ok and ready_ok and sig_ok
    reported_ok, streak, note = decide(raw_ok, load_streak())
    save_streak(streak)

    print(f"[mac_tunnel_canary] {'OK' if reported_ok else 'FAIL'} "
          f"note={note} launchd={launchd_reason} ready={ready_reason} "
          f"sig={sig_reason} ready_count={ready_count} @ {_now_iso()}")
    if not raw_ok:
        for f in findings:
            log_failure(f"probe failed axis={f['axis']} reason={f['reason']}")

    # When a failing tick is being absorbed, report ok to walker_health but
    # keep the findings visible so the detail is not lost.
    _write_walker_health(reported_ok, findings if not reported_ok else [],
                         ready_count, note, raw_ok)

    # Ride-along: jj_ro read-only path canary. Records its OWN walker_health
    # row and must never affect this walker's exit status.
    try:
        import jj_ro_canary
        jj_ro_canary.run()
    except Exception as e:  # noqa: BLE001
        log_failure(f"jj_ro ride-along failed: {type(e).__name__}")

    return 0 if reported_ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
