"""Tests for the redesigned mac_tunnel_health_canary (2026-12-03).

Pins the historical bug: the canary used to call `cloudflared tunnel
list`, a Cloudflare control-plane REST API call, so a Cloudflare-side
503 read as "zero edge connections" on a connector that was up 22 days
and serving traffic. Four ticks failed on 2026-12-03 and reached
consecutive_failures=3, tripping both pager arms, with nothing wrong.

Also pins:
  * ready_unreachable (probe broke) vs ready_zero_connections
    (connector broke) staying DISTINCT, so a metrics-endpoint fault is
    never reported as a dead tunnel;
  * a positive assertion requiring status AND body, so a 200 from
    anything bound to that port cannot pass;
  * the two-consecutive-failure gate absorbing one flap;
  * every failure line carrying an ISO-8601 UTC timestamp and the
    walker name (the September auth lines were undatable without it).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys

import pytest


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    path = os.path.join(REPO, "mac_tunnel_health_canary.py")
    spec = importlib.util.spec_from_file_location("mtc_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mtc = _load()


# ------------------------------------------------------------------ /ready ---

def test_ready_healthy_passes_with_count():
    body = json.dumps({"status": 200, "readyConnections": 4,
                       "connectorId": "80df6e26"})
    ok, reason, count = mtc.classify_ready(200, body, "")
    assert ok is True
    assert count == 4
    assert "4" in reason


def test_ready_zero_connections_is_its_own_class():
    """A clean 200 saying zero is the CONNECTOR failing, not the probe."""
    body = json.dumps({"status": 200, "readyConnections": 0})
    ok, reason, count = mtc.classify_ready(200, body, "")
    assert ok is False
    assert count == 0
    assert reason.startswith("ready_zero_connections")
    assert "ready_unreachable" not in reason


def test_ready_unreachable_when_no_http_reply_at_all():
    ok, reason, count = mtc.classify_ready(None, "", "URLError: refused")
    assert ok is False
    assert reason.startswith("ready_unreachable")
    assert "refused" in reason
    assert "zero_connections" not in reason


@pytest.mark.parametrize("status", [404, 500, 502, 503])
def test_ready_non_200_is_unreachable_and_names_the_status(status):
    ok, reason, _ = mtc.classify_ready(status, "nope", "")
    assert ok is False
    assert reason.startswith("ready_unreachable")
    assert f"status={status}" in reason


def test_ready_200_with_unparseable_body_fails():
    """Status alone must not pass -- the body marker is required."""
    ok, reason, _ = mtc.classify_ready(200, "<html>hello</html>", "")
    assert ok is False
    assert "unparseable_body" in reason


def test_ready_200_without_the_key_fails():
    ok, reason, _ = mtc.classify_ready(200, json.dumps({"status": 200}), "")
    assert ok is False
    assert "no_readyConnections" in reason


def test_ready_200_with_non_numeric_count_fails():
    body = json.dumps({"readyConnections": "lots"})
    ok, reason, _ = mtc.classify_ready(200, body, "")
    assert ok is False
    assert "non_numeric_readyConnections" in reason


# -------------------------------------------------------------------- /sig ---

def test_sig_403_is_the_pass():
    ok, reason = mtc.classify_sig(403, "", "")
    assert ok is True
    assert "403" in reason


@pytest.mark.parametrize("status", [200, 404, 502, 504])
def test_sig_any_other_status_fails_and_names_it(status):
    ok, reason = mtc.classify_sig(status, "body text", "")
    assert ok is False
    assert f"status={status}" in reason
    assert "expected=403" in reason


def test_sig_unreachable_carries_the_error():
    ok, reason = mtc.classify_sig(None, "", "timeout")
    assert ok is False
    assert reason.startswith("sig_unreachable")
    assert "timeout" in reason


# ---------------------------------------------------------------- launchctl ---

class _R:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_launchd_running_passes():
    ok, reason = mtc.classify_launchd(_R(0, "\tstate = running\n"))
    assert ok is True and reason == "running"


def test_launchd_rc_nonzero_carries_stderr():
    ok, reason = mtc.classify_launchd(_R(113, "", "Could not find service"))
    assert ok is False
    assert "launchctl_print_rc_113" in reason
    assert "Could not find service" in reason


def test_launchd_loaded_but_not_running_fails():
    ok, reason = mtc.classify_launchd(_R(0, "\tstate = not running\n"))
    assert ok is False
    assert reason == "launchd_state_not_running"


def test_launchd_timeout_classified():
    ok, reason = mtc.classify_launchd(
        None, exc=subprocess.TimeoutExpired(cmd="launchctl", timeout=10))
    assert ok is False and reason == "launchctl_print_timeout"


# ------------------------------------------------- two-consecutive-failure ---

def test_one_failing_tick_is_absorbed():
    reported_ok, streak, note = mtc.decide(raw_ok=False, prior_streak=0)
    assert reported_ok is True, "a single flap must not report failure"
    assert streak == 1
    assert note == "pending_1_of_2"


def test_second_consecutive_failure_reports():
    reported_ok, streak, note = mtc.decide(raw_ok=False, prior_streak=1)
    assert reported_ok is False
    assert streak == 2
    assert "failing_2_consecutive" == note


def test_success_resets_the_streak():
    reported_ok, streak, note = mtc.decide(raw_ok=True, prior_streak=5)
    assert reported_ok is True
    assert streak == 0
    assert note == "healthy"


def test_the_503_incident_would_no_longer_page_on_one_tick():
    """Regression: the real 2026-12-03 sequence, absorbed correctly."""
    streak = 0
    reported = []
    for raw_ok in (True, True, False, True, False, False):
        ok, streak, _ = mtc.decide(raw_ok, streak)
        reported.append(ok)
    # the isolated single failures are absorbed; only the 2-in-a-row reports
    assert reported == [True, True, True, True, True, False]


def test_streak_state_roundtrip(tmp_path):
    p = str(tmp_path / "state.json")
    assert mtc.load_streak(p) == 0, "missing state starts clean"
    mtc.save_streak(3, p)
    assert mtc.load_streak(p) == 3
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{corrupt")
    assert mtc.load_streak(p) == 0, "corrupt state must not crash the tick"


# -------------------------------------------------- option 3: timestamping ---

ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00 "
    r"\[mac_tunnel_health_canary\] ")


def test_every_failure_line_has_iso_utc_and_walker_name(capsys):
    mtc.log_failure("walker_health write failed: OperationalError: nope")
    err = capsys.readouterr().err.strip()
    assert ISO_RE.match(err), f"not timestamped+named: {err!r}"
    # and it must parse as a real UTC instant
    stamp = err.split(" ", 1)[0]
    parsed = dt.datetime.fromisoformat(stamp)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == dt.timedelta(0)


# ------------------------------------- regression: no Cloudflare API calls ---

def _executable_source() -> str:
    """Module source with the module docstring removed.

    The docstring deliberately NAMES the retired reason strings while
    explaining the 2026-12-03 incident, so a plain substring scan of the
    file matches prose and reports a defect that is not there. Strip the
    docstring and compare the code.
    """
    import ast
    src = open(os.path.join(REPO, "mac_tunnel_health_canary.py"),
               encoding="utf-8").read()
    tree = ast.parse(src)
    if (tree.body and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)):
        tree.body.pop(0)
    return ast.unparse(tree)


def test_source_no_longer_calls_the_cloudflare_api():
    """The 503 could only reach the verdict through this call. Keep it gone."""
    code = _executable_source()
    assert "'tunnel', 'list'" not in code
    assert '"tunnel", "list"' not in code
    assert "cloudflared" not in code, (
        "no cloudflared subprocess or reason string may remain in code")
    assert "cloudflared_list_timeout" not in code
    assert "cloudflared_list_rc_" not in code


def test_the_docstring_still_records_the_incident():
    """The explanation must survive; only the CALL is forbidden."""
    src = open(os.path.join(REPO, "mac_tunnel_health_canary.py"),
               encoding="utf-8").read()
    assert "cloudflared_list_timeout" in src, "keep the why on record"
    assert "503" in src


def test_probes_are_local_or_the_public_hostname_only():
    assert mtc.READY_URL.startswith("http://127.0.0.1:")
    assert mtc.SIG_URL.startswith("https://sig.xrpldashboard.com")
    assert mtc.SIG_EXPECT_STATUS == 403
    assert mtc.FAIL_AFTER_CONSECUTIVE == 2


# ------------------------------------------- sig probe TLS trust (2026-12-03) ---
# Regression: the first live tick of the redesigned canary reported
# sig_unreachable with CERTIFICATE_VERIFY_FAILED while curl got 403 from the
# same URL. This interpreter is the python.org framework build whose
# "Install Certificates.command" was never run, so
# ssl.get_default_verify_paths().openssl_cafile names a cert.pem that does not
# exist and a bare ssl.create_default_context() loads ZERO CAs. The probe must
# therefore carry certifi's bundle explicitly and must not depend on the
# interpreter's default trust.

import ssl as _ssl  # noqa: E402


def _ca_less_context() -> _ssl.SSLContext:
    """A context with no CA certificates - what this box's default really is."""
    return _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)


def test_sig_ssl_context_loads_cas():
    ctx = mtc.sig_ssl_context()
    assert ctx is not None, "certifi missing from the venv"
    assert ctx.cert_store_stats()["x509_ca"] > 0


def test_sig_context_works_when_the_DEFAULT_context_has_no_cas(monkeypatch):
    """THE PIN: simulate this box, where create_default_context() has 0 CAs.

    A bare default must stay broken (proving the simulation is faithful)
    while sig_ssl_context() still comes back with CAs, because it passes
    cafile=certifi.where() instead of relying on the interpreter.
    """
    real = _ssl.create_default_context

    def fake(*a, **kw):
        if not kw.get("cafile") and not a:
            return _ca_less_context()          # the broken default
        return real(*a, **kw)                  # an explicit cafile still works

    monkeypatch.setattr(mtc.ssl, "create_default_context", fake)
    assert fake().cert_store_stats()["x509_ca"] == 0, "simulation not faithful"
    ctx = mtc.sig_ssl_context()
    assert ctx is not None
    assert ctx.cert_store_stats()["x509_ca"] > 0, (
        "sig probe must not depend on the interpreter's default CA trust")


def test_sig_probe_passes_the_context_to_urlopen(monkeypatch):
    seen = {}

    class _Resp:
        status = 403

        def read(self, n=None):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        seen["url"] = req.full_url
        return _Resp()

    monkeypatch.setattr(mtc.urllib.request, "urlopen", fake_urlopen)
    status, _, err = mtc._fetch_url(mtc.SIG_URL, context=mtc.sig_ssl_context())
    assert status == 403 and err == ""
    assert seen["url"] == mtc.SIG_URL
    assert seen["context"] is not None, "HTTPS probe sent with no TLS context"
    assert seen["context"].cert_store_stats()["x509_ca"] > 0


def test_certifi_absent_degrades_without_crashing(monkeypatch):
    monkeypatch.setattr(mtc, "certifi", None)
    assert mtc.sig_ssl_context() is None, "must return None, not raise"


def test_ready_probe_is_plain_http_so_trust_is_irrelevant():
    assert mtc.READY_URL.startswith("http://"), (
        "the loopback readiness probe must not need TLS trust at all")
