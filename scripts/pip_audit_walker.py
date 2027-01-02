#!/usr/bin/env python3
"""pip-audit walker — weekly Python dependency vulnerability scan.

Runs pip-audit against requirements.txt AND against the installed set
(`pip freeze`) of each venv that runs our code, then writes results into
walker_health so the L1 pager surfaces them.

Why both (lesson filed 2026-10-27): auditing only requirements.txt reports
the PINS, never what is actually importable at runtime. Two blind spots
this closes:

  1. A merged pin bump does not reach any venv — nothing reinstalls them.
     The pin file can read Pillow==13.0.0 while every venv still imports
     12.3.0, and the pin-file audit calls that green.
  2. A pin file never lists transitive or orphaned packages. The Mac
     walker venv carried pypdf 6.19.0 (11 CVEs) and opentelemetry-api
     1.44.0 (1 CVE), neither pinned by us, while the pin-file audit said
     "0 findings — 76 packages checked".

venv_py312 is deliberately NOT audited: it is the tooling venv that holds
the pip-audit binary itself and runs none of our code.

Orphan policy (Charlie ruling 2026-10-27): a flagged package that is in no
requirements file and that nothing reachable imports gets UNINSTALLED, not
hand-bumped — a hand-installed bump is venv-local state nothing reproduces,
so it drifts back on the next venv rebuild. pypdf 6.19.0 and
opentelemetry-api 1.44.0 were removed from ~/xrpl_test/venv on that basis.
If scripts/rwa_nav_transparency_walker.py is ever wired up, pypdf goes into
requirements.txt at a patched version FIRST; see that module's header for
why its decoder is the one genuinely untrusted-input path we have.

Two distinct signals — do not conflate (lesson filed 2026-08-29):

  ok=True + findings_count=0 → pip-audit ran clean, no vulns. Green.
  ok=True + findings_count=N → pip-audit ran clean, N vulns surfaced.
      This is a paged signal via l1_pager.check_walker_findings, NOT
      a run failure. The walker did its job correctly. Bumping
      consecutive_failures here pages after 2 clean runs of a walker
      that's doing what it was built to do — the original bug.
  ok=False → the run itself broke: binary missing, subprocess timeout,
      JSON malformed, empty dep list. Increments consecutive_failures,
      pages via check_walker_failing after 3 consecutive breaks.

Message format on findings (surfaced to /walker_health + the pager):
    "N findings across M pkgs: pillow@11.0.0(PYSEC-2026-165,PYSEC-2026-2250),
     cryptography@48.0.0(CVE-2026-XYZ)"
Message format on run failure:
    "pip-audit run failed: <error summary>"

WALKER_MESSAGE_MUTES escape valve (see tools/l1_pager.py): when a
finding is acknowledged but not yet fixable, Charlie can add the CVE
ID substring to the mutes dict with an expiry date. The pager skips
the alert while that substring appears in the message; new findings
with different substrings still page. Applies to both check_walker_findings
and check_walker_failing paths — same escape valve, same fingerprint.

IGNORED_VULNS is a SECOND, narrower escape valve, and the two are not
interchangeable. A mute hides an alert the walker still raises; an ignore
stops pip-audit reporting the advisory at all. Use an ignore only for an
advisory whose vulnerable code path this repo provably cannot reach, and
only while NO fixed release exists — because an ignore is a standing claim
that there is nothing to do, and that claim stops being true the moment
upstream ships a fix.

So every ignore carries its own expiry check: check_ignore_expiry() asks OSV
on each run whether a `fixed` version now exists for each ignored advisory,
and reports a FINDING when one does ("ignore EXPIRED"). That finding flows
through findings_count into the pager exactly like any CVE. An ignore that
nobody is told has expired is indistinguishable from a vulnerability nobody
noticed.

KNOWN GAP (2027-01-02), because this check is weaker than it reads: it can
only see a fix the advisory database admits to. GHSA-rr9w-vmjp-9cg9 was
fixed in Pillow 13.1.0, and OSV still carries `last_affected:13.0.0` with no
`fixed` event -- so this check reported "no fixed release yet" right through
the release. osv_fixed_versions() is right to refuse to read last_affected
as a fix; the hole is upstream never backfilling `fixed`. Treat a green
expiry check as "OSV has not said otherwise", not as "no fix exists", and
keep a release-level watch (advisory base version vs newest on PyPI)
alongside it.

Cadence: 604800s (7 days). Launchd StartInterval matches.
"""
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db

logging.basicConfig(
    format="%(asctime)s [pip_audit_walker] %(levelname)s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

WALKER_NAME = "pip_audit_walker"
WALKER_CADENCE_SECONDS = 7 * 86400  # 604800 — matches plist StartInterval

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_REQUIREMENTS = os.path.join(REPO_ROOT, "requirements.txt")
DEFAULT_PIP_AUDIT = os.path.join(REPO_ROOT, "venv_py312", "bin", "pip-audit")
DEFAULT_TIMEOUT_SEC = 600  # 10 min — pip-audit is network-bound (advisory DB)
DEFAULT_FREEZE_TIMEOUT_SEC = 60  # `pip freeze` is local/cheap; ssh adds a hop

# Venvs that RUN OUR CODE. venv_py312 is excluded on purpose (tooling venv,
# holds pip-audit itself, runs none of our code).
#
# Each target: (label, python_executable, ssh_host_or_None)
DEFAULT_VENV_TARGETS = [
    ("venv", os.path.join(REPO_ROOT, "venv", "bin", "python"), None),
    ("venv_py311", os.path.join(REPO_ROOT, "venv_py311", "bin", "python"), None),
    ("lenovo_venv", "/home/charlie/xrpldashboard/.venv/bin/python", "rippled-node"),
]

# A freeze line we can hand to pip-audit: strict `name==version`. Editable
# installs, VCS/URL requirements and `-e .` lines are dropped rather than
# failing the whole audit.
_FREEZE_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[^\s#]+$")

# ---------------------------------------------------------------- ignores
#
# Advisories pip-audit is told to ignore, each with the reason it is safe to
# ignore AND the condition under which it stops being safe. Read the module
# docstring before adding one: an ignore is only defensible while the
# vulnerable code path is unreachable from this repo AND no fixed release
# exists. check_ignore_expiry() enforces the second half on every run.
#
# `valid_while: no_fixed_version` is the only supported condition — the
# expiry check reads it as "raise a finding as soon as OSV lists a fixed
# version for this advisory".
DEFAULT_OSV_TIMEOUT_SEC = 30  # OSV is a small JSON API; this is generous
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{vuln_id}"
_OSV_UA = "xrpldashboard-pip-audit-walker/1.0 (+https://xrpldashboard.com)"

# Empty by design. Every entry here is a standing claim that an advisory
# needs no action, so the list is meant to be empty most of the time and an
# entry is meant to be short-lived.
#
# RETIRED 2027-01-02: GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (Pillow ImageMath
# INT32_MIN / -1 SIGFPE), ignored 2026-12-22 while no fixed release existed.
# Pillow 13.1.0 shipped 2027-01-02 09:47Z carrying the fix commit f1d7ae17
# (PR python-pillow/Pillow#10641, merged 2026-11-27); `git compare
# 13.1.0...f1d7ae17` reports ahead_by=0, and 13.1.0's src/_imagingmath.c now
# guards both operators (DIV_I on `(v2)==-1 && (v1)==INT32_MIN`, MOD_I on
# `(v2)==0 || (v2)==-1`). requirements.txt moved 13.0.0 -> 13.1.0 in the same
# commit, so the suppression is no longer needed.
#
# Worth recording, because it is the gap this repo's own expiry check cannot
# see: OSV STILL carries only `introduced:0 -> last_affected:13.0.0` with no
# `fixed` event (record unmodified since 2026-12-22). check_ignore_expiry()
# keys strictly on a `fixed` event -- correctly, since last_affected is the
# opposite claim -- so it would have gone on reporting "no fixed release yet"
# indefinitely. What caught this was the separate release watch comparing the
# advisory's base version against PyPI's newest release. An advisory database
# that never backfills `fixed` is a silent expiry check.
IGNORED_VULNS: list[dict] = []


def ignore_flags(entries=None) -> list[str]:
    """`--ignore-vuln ID` pairs for every registered ignore.

    Appended AFTER `-r <file> --format json` on purpose: the walker's tests
    locate the audited path with `cmd[cmd.index("-r") + 1]`, so the `-r` and
    its filename must stay adjacent.
    """
    entries = IGNORED_VULNS if entries is None else entries
    flags: list[str] = []
    for entry in entries:
        vuln_id = (entry or {}).get("id")
        if vuln_id:
            flags.extend(["--ignore-vuln", vuln_id])
    return flags


def _osv_fetch(vuln_id: str, timeout_sec: int) -> dict:
    """Fetch one OSV record. The network boundary — stubbed in tests."""
    req = Request(OSV_VULN_URL.format(vuln_id=vuln_id),
                  headers={"User-Agent": _OSV_UA})
    with urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


def osv_fixed_versions(record: dict) -> list[str]:
    """Versions named by a `fixed` event in an OSV record.

    `last_affected` is deliberately NOT treated as a fix: it marks the newest
    version known to be broken, which is the opposite claim. Reading the two
    as equivalent is exactly how a still-vulnerable pin gets called patched.
    """
    fixed: list[str] = []
    for affected in (record.get("affected") or []):
        for rng in (affected.get("ranges") or []):
            for event in (rng.get("events") or []):
                if isinstance(event, dict) and event.get("fixed"):
                    fixed.append(str(event["fixed"]))
    return fixed


def check_ignore_expiry(entries=None, timeout_sec: int = DEFAULT_OSV_TIMEOUT_SEC,
                        fetch=None) -> tuple[bool, int, str]:
    """Is every registered ignore still justified?

    Returns the walker's usual (ok, findings_count, message) triple:

      ok=True,  n=0  → every ignore still has no fixed release. Green.
      ok=True,  n>0  → an ignore is STALE: upstream shipped a fix, so the
          suppression must be removed and the pin bumped. Counted as a
          finding so it pages through the normal findings path.
      ok=False, n=0  → the check could not run (OSV unreachable). Reported
          as an error rather than silence, because "we could not ask" must
          never render as "nothing to do".
    """
    entries = IGNORED_VULNS if entries is None else entries
    fetch = fetch or _osv_fetch
    if not entries:
        return True, 0, "no ignores registered"

    stale: list[str] = []
    errors: list[str] = []
    for entry in entries:
        vuln_id = (entry or {}).get("id") or "<unnamed>"
        try:
            record = fetch(vuln_id, timeout_sec)
        except Exception as exc:  # noqa: BLE001 - any failure is "unchecked"
            errors.append(f"{vuln_id}=unchecked({type(exc).__name__})")
            continue
        if not isinstance(record, dict) or not record:
            errors.append(f"{vuln_id}=unchecked(empty_record)")
            continue
        fixed = osv_fixed_versions(record)
        if fixed:
            pkg = (entry or {}).get("package") or "?"
            stale.append(f"{vuln_id}({pkg})fixed_in={'/'.join(sorted(set(fixed)))}")

    if stale:
        msg = ("ignore EXPIRED — fixed release exists, remove --ignore-vuln "
               "and bump the pin: " + "; ".join(stale))
        if errors:
            msg += " | " + "; ".join(errors)
        return True, len(stale), msg
    if errors:
        return False, 0, "ignore expiry unchecked: " + "; ".join(errors)
    return True, 0, f"{len(entries)} ignore(s) active, no fixed release yet"


def _parse_venv_targets(spec: str) -> list[tuple[str, str, str | None]]:
    """Parse PIP_AUDIT_VENVS="label=/path/to/python[@sshhost],...".

    Empty/unset string → DEFAULT_VENV_TARGETS. An explicit "none" disables
    venv auditing entirely (pin-file-only, the pre-2026-10-27 behaviour).
    """
    spec = (spec or "").strip()
    if not spec:
        return list(DEFAULT_VENV_TARGETS)
    if spec.lower() == "none":
        return []
    targets: list[tuple[str, str, str | None]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        label, _, rest = chunk.partition("=")
        rest = rest.strip()
        host = None
        if "@" in rest:
            rest, _, host = rest.partition("@")
            host = host.strip() or None
        targets.append((label.strip(), rest.strip(), host))
    return targets


def _sanitize_freeze(text: str) -> list[str]:
    """Keep only strict name==version lines from a pip freeze dump."""
    return [
        ln.strip() for ln in (text or "").splitlines()
        if _FREEZE_LINE_RE.match(ln.strip())
    ]


def read_freeze(python_exe: str, ssh_host: str | None,
                timeout_sec: int) -> tuple[list[str] | None, str | None]:
    """Return (freeze_lines, err). err is None on success.

    Remote reads use BatchMode=yes so a missing key fails fast instead of
    prompting for a credential.
    """
    if ssh_host:
        cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            ssh_host, f"{python_exe} -m pip freeze",
        ]
    else:
        if not os.path.exists(python_exe):
            return None, f"python missing at {python_exe}"
        cmd = [python_exe, "-m", "pip", "freeze"]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return None, f"freeze timeout after {timeout_sec}s"
    except OSError as e:
        return None, f"freeze {e.__class__.__name__}: {e}"

    if result.returncode != 0:
        tail = ((result.stderr or "")[-160:]).strip() or "no stderr"
        return None, f"freeze exit={result.returncode}: {tail}"

    lines = _sanitize_freeze(result.stdout)
    if not lines:
        return None, "freeze produced no name==version lines"
    return lines, None


def audit_venv(label: str, python_exe: str, ssh_host: str | None,
               pip_audit_bin: str, timeout_sec: int,
               freeze_timeout_sec: int) -> tuple[bool, int, str]:
    """Audit one venv's INSTALLED set. Returns (ok, n_findings, message).

    Same ok semantics as run_pip_audit: ok=False means the run broke, not
    that vulnerabilities were found.
    """
    lines, err = read_freeze(python_exe, ssh_host, freeze_timeout_sec)
    if err:
        return False, 0, err

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=f".{label}.freeze.txt", delete=False,
        ) as fh:
            fh.write("\n".join(lines) + "\n")
            tmp_path = fh.name
        return _audit_requirements_file(tmp_path, pip_audit_bin, timeout_sec)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _format_findings(deps: list[dict]) -> tuple[int, int, str]:
    """Turn pip-audit JSON `dependencies` list into (n_findings, n_pkgs, msg).

    n_findings counts distinct vuln IDs per package (not deduped
    across packages — same CVE hitting two packages counts twice, which
    matches how the reader thinks about "how many rows have a vuln").
    n_pkgs counts packages with ≥1 vuln.
    msg is the accumulated finding string used by WALKER_MESSAGE_MUTES.
    """
    hits = []
    n_findings = 0
    for dep in deps:
        vulns = dep.get("vulns") or []
        if not vulns:
            continue
        ids = sorted({v.get("id", "?") for v in vulns})
        n_findings += len(ids)
        name = dep.get("name", "?")
        ver = dep.get("version", "?")
        hits.append(f"{name}@{ver}({','.join(ids)})")
    n_pkgs = len(hits)
    msg = "; ".join(hits) if hits else ""
    return n_findings, n_pkgs, msg


def run_pip_audit(requirements: str, pip_audit_bin: str,
                  timeout_sec: int) -> tuple[bool, int, str]:
    """Run pip-audit, parse JSON, return (ok, findings_count, message).

    ok=True → pip-audit *executed* cleanly (subprocess ran, JSON parsed).
              findings_count may be 0 or N — both are clean executions.
              Reserving ok=False for actual run failures avoids the
              conflation lesson from 2026-08-29: consecutive_failures
              incremented for two PERFECT runs that found 21 CVEs.
    ok=False → the run itself broke (binary missing, JSON malformed,
               subprocess timeout, empty dep list). findings_count=0
               is a "we couldn't tell" default in this branch.

    Distinct signals: consecutive_failures tracks run failures; the
    pager fires on findings_count > 0 via check_walker_findings() with
    the same WALKER_MESSAGE_MUTES escape valve that gates run failures.
    """
    if not os.path.exists(pip_audit_bin):
        return False, 0, f"pip-audit run failed: binary missing at {pip_audit_bin}"
    if not os.path.exists(requirements):
        return False, 0, f"pip-audit run failed: requirements file missing at {requirements}"
    return _audit_requirements_file(requirements, pip_audit_bin, timeout_sec)


def _audit_requirements_file(requirements: str, pip_audit_bin: str,
                             timeout_sec: int) -> tuple[bool, int, str]:
    """Run pip-audit against any requirements-format file.

    Shared by the pin-file audit and every per-venv freeze audit so both
    paths parse results, count findings and classify run failures
    identically.
    """
    if not os.path.exists(pip_audit_bin):
        return False, 0, f"pip-audit run failed: binary missing at {pip_audit_bin}"

    try:
        result = subprocess.run(
            [pip_audit_bin, "-r", requirements, "--format", "json",
             *ignore_flags()],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return False, 0, f"pip-audit run failed: timeout after {timeout_sec}s"
    except OSError as e:
        return False, 0, f"pip-audit run failed: {e.__class__.__name__}: {e}"

    # pip-audit exits 1 when it finds vulns — that's the SIGNAL, not a
    # run failure. We only treat exit 2 (audit error) as a run failure.
    # Even so, we parse stdout first because valid JSON on stdout with
    # a non-zero exit is still parseable dependency data.
    stdout = result.stdout or ""
    stderr = result.stderr or ""

    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        # No JSON = pip-audit didn't get to a report. Surface stderr tail.
        tail = (stderr[-200:] or stdout[-200:] or "no output").strip()
        return False, 0, f"pip-audit run failed: no JSON output (exit={result.returncode}): {tail}"

    deps = payload.get("dependencies") or []
    if not isinstance(deps, list) or not deps:
        return False, 0, f"pip-audit run failed: empty dependency list in output (exit={result.returncode})"

    n_findings, n_pkgs, hit_msg = _format_findings(deps)

    if n_findings == 0:
        return True, 0, f"0 findings — {len(deps)} packages checked"

    return True, n_findings, f"{n_findings} findings across {n_pkgs} pkgs: {hit_msg}"


def build_summary(
    results: list[tuple[str, bool, int, str, bool]],
) -> tuple[bool, int, str]:
    """Fold per-scope results into (overall_ok, total_findings, message).

    overall_ok is False only when a scope that MUST be readable broke.
    A remote venv we could not reach is reported as `unreachable` in the
    message but does NOT flip ok — weekly ssh flakiness on the Lenovo must
    not page as a walker failure, and it must not masquerade as a clean
    audit either. Local scopes are deterministic, so their failures do
    flip ok.
    """
    total = 0
    overall_ok = True
    parts = []
    for label, ok, n, msg, required in results:
        if not ok:
            parts.append(f"{label}=ERROR({msg})")
            if required:
                overall_ok = False
            continue
        total += n
        parts.append(f"{label}={n}" if n == 0 else f"{label}={n}:{msg}")
    return overall_ok, total, "; ".join(parts)


def main() -> int:
    requirements = os.environ.get("PIP_AUDIT_REQUIREMENTS", DEFAULT_REQUIREMENTS)
    pip_audit_bin = os.environ.get("PIP_AUDIT_BIN", DEFAULT_PIP_AUDIT)
    timeout_sec = int(os.environ.get("PIP_AUDIT_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC))
    freeze_timeout_sec = int(os.environ.get(
        "PIP_AUDIT_FREEZE_TIMEOUT_SEC", DEFAULT_FREEZE_TIMEOUT_SEC))
    osv_timeout_sec = int(os.environ.get(
        "PIP_AUDIT_OSV_TIMEOUT_SEC", DEFAULT_OSV_TIMEOUT_SEC))
    venv_targets = _parse_venv_targets(os.environ.get("PIP_AUDIT_VENVS", ""))

    db.write_walker_health_start(WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)

    log.info("pip-audit start: bin=%s reqs=%s venvs=%s timeout=%ds",
             pip_audit_bin, requirements,
             ",".join(t[0] for t in venv_targets) or "none", timeout_sec)

    results = []

    ok, n_findings, msg = run_pip_audit(requirements, pip_audit_bin, timeout_sec)
    results.append(("reqs", ok, n_findings, msg, True))
    if ok and n_findings == 0:
        log.info("pip-audit reqs PASS: %s", msg)
    elif ok:
        log.warning("pip-audit reqs: %d findings surfaced: %s", n_findings, msg)
    else:
        log.error("pip-audit reqs FAIL: %s", msg)

    for label, python_exe, ssh_host in venv_targets:
        v_ok, v_n, v_msg = audit_venv(
            label, python_exe, ssh_host, pip_audit_bin,
            timeout_sec, freeze_timeout_sec,
        )
        # A remote venv is best-effort: unreachable is reported, not paged.
        results.append((label, v_ok, v_n, v_msg, ssh_host is None))
        if v_ok and v_n == 0:
            log.info("pip-audit %s PASS: %s", label, v_msg)
        elif v_ok:
            log.warning("pip-audit %s: %d findings surfaced: %s", label, v_n, v_msg)
        else:
            log.error("pip-audit %s FAIL: %s", label, v_msg)

    # Every ignore we hand pip-audit is a standing claim that there is nothing
    # to do. Re-test that claim on each run: a released fix turns the ignore
    # into a finding here, so a suppression cannot quietly outlive its reason.
    # Not `required` — OSV being unreachable is reported as an error in the
    # message but must not page as a walker failure.
    ig_ok, ig_n, ig_msg = check_ignore_expiry(timeout_sec=osv_timeout_sec)
    results.append(("ignore_expiry", ig_ok, ig_n, ig_msg, False))
    if ig_ok and ig_n == 0:
        log.info("pip-audit ignore_expiry PASS: %s", ig_msg)
    elif ig_ok:
        log.warning("pip-audit ignore_expiry: %d stale ignore(s): %s", ig_n, ig_msg)
    else:
        log.error("pip-audit ignore_expiry UNCHECKED: %s", ig_msg)

    ok, n_findings, msg = build_summary(results)

    if ok and n_findings == 0:
        log.info("pip-audit PASS: %s", msg)
    elif ok:
        log.warning("pip-audit ran cleanly, %d findings surfaced: %s", n_findings, msg)
    else:
        log.error("pip-audit FAIL: %s", msg)

    db.write_walker_health_end(
        WALKER_NAME,
        ok=ok,
        message=msg,
        findings_count=n_findings if ok else None,
    )
    # Exit non-zero only on true run failures. Findings on a clean run
    # are a paged signal via findings_count, not a launchd-visible fault.
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
