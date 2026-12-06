"""Every tests/test_*.py must be named in a ci.yml `run:` command, or be
listed in the committed baseline of files that are not yet registered.

Why this exists (2026-12-06): `.github/workflows/ci.yml` names explicit file
lists and has NO directory-wide `pytest tests/`, so a newly added test file is
invisible to CI until a step names it. It passes once by hand and then never
runs again, while `grep` for its name in the repo still finds it and it reads
as covered. `tests/test_wallet_concurrency_cap.py` and
`tests/test_wallet_summary_no_cache_hit.py` sat in exactly that state for
weeks; they are registered in the same change that adds this check.

This cannot assert zero today -- 111 files are unregistered -- so it is a
RATCHET, not a gate:

  * a NEW unregistered file fails the build (register it, or add it to the
    baseline deliberately);
  * a baseline entry that has since been registered also fails, which forces
    the baseline to shrink and stops it rotting into a permanent amnesty.

Pure text + yaml. No DB, no network, no `import app`. There is deliberately no
skip in this file -- a check that can silently skip is the failure mode it is
here to prevent -- and that property is pinned by a test below.

Refresh the baseline (only when the change is intentional):

    UPDATE_CI_REGISTRATION_BASELINE=1 pytest tests/test_ci_registers_every_test_file.py -q
"""

import json
import os
import re

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CI_YML = os.path.join(REPO, ".github", "workflows", "ci.yml")
BASELINE = os.path.join(HERE, "fixtures", "ci_unregistered_tests_baseline.json")

# Guard the guard: a rotted regex, a renamed `jobs:` key or a restructured
# workflow would make every file look unregistered -- or, worse, make the
# diff empty so a real gap reads as clean. 144 distinct test files were named
# in `run:` commands when this was written (2026-12-06); the floor is set
# below that so ordinary churn does not trip it, but a parser that has stopped
# matching cannot pass.
MIN_REFERENCED = 120

# The two files this change registers. Pinned by name so a later edit that
# drops their step fails here with a reason, rather than silently returning
# them to the never-runs state.
NEWLY_REGISTERED = (
    "test_wallet_concurrency_cap.py",
    "test_wallet_summary_no_cache_hit.py",
)

SELF = "test_ci_registers_every_test_file.py"


def _ci_text():
    if not os.path.exists(CI_YML):
        raise AssertionError(f"ci.yml missing at {CI_YML}")
    with open(CI_YML, encoding="utf-8") as fh:
        text = fh.read()
    if not text.strip():
        raise AssertionError(f"ci.yml is empty at {CI_YML}")
    return text


def _run_commands():
    """Every `run:` command in every job, in file order."""
    doc = yaml.safe_load(_ci_text())
    if not isinstance(doc, dict) or not doc.get("jobs"):
        raise AssertionError("ci.yml parsed with no jobs: block -- parser rotted")
    cmds = []
    for job in doc["jobs"].values():
        for step in (job or {}).get("steps") or []:
            run = (step or {}).get("run")
            if run:
                cmds.append(str(run))
    if not cmds:
        raise AssertionError("ci.yml has no run: commands -- parser rotted")
    return cmds


def _referenced():
    """Test files named in an actual `run:` command.

    Deliberately NOT a whole-file scan. A path mentioned only in a YAML
    comment executes nothing, so counting it would report an unregistered
    file as covered. (Measured 2026-12-06: both parses agreed at 142, i.e.
    there are no comment-only mentions today -- this keeps that honest if
    someone later documents a file in a comment without adding a step.)
    """
    joined = "\n".join(_run_commands())
    return set(re.findall(r"tests/(test_[A-Za-z0-9_]+\.py)", joined))


def _on_disk():
    return {
        f
        for f in os.listdir(HERE)
        if f.startswith("test_") and f.endswith(".py")
    }


def _unregistered():
    return _on_disk() - _referenced()


def _load_baseline():
    """Load the committed baseline, raising on every failure mode.

    Missing file, malformed JSON, wrong shape and blank entries all raise:
    an empty or unreadable baseline would make the ratchet vacuous, which is
    the one way this check could pass while proving nothing.
    """
    if not os.path.exists(BASELINE):
        raise AssertionError(
            f"missing baseline fixture {BASELINE} -- regenerate with "
            "UPDATE_CI_REGISTRATION_BASELINE=1"
        )
    with open(BASELINE, encoding="utf-8") as fh:
        doc = json.load(fh)
    entries = doc.get("unregistered")
    if not isinstance(entries, list) or not entries:
        raise AssertionError("baseline 'unregistered' must be a non-empty list")
    for name in entries:
        if not isinstance(name, str) or not name.strip():
            raise AssertionError(f"blank/non-string baseline entry: {name!r}")
    return set(entries)


def _write_baseline():
    entries = sorted(_unregistered())
    doc = {
        "_warning": (
            "Baseline of tests/test_*.py files that NO ci.yml step names, so "
            "they never run in CI. This list is an acknowledged debt, not an "
            "approval -- it must only ever SHRINK. Do not add a file here to "
            "silence a failure: register it in ci.yml instead. A failure from "
            "this fixture is the guard doing its job."
        ),
        "_refresh": (
            "UPDATE_CI_REGISTRATION_BASELINE=1 pytest "
            "tests/test_ci_registers_every_test_file.py -q"
        ),
        "_generated_against": "ci.yml at the commit that last changed this file",
        "count": len(entries),
        "unregistered": entries,
    }
    os.makedirs(os.path.dirname(BASELINE), exist_ok=True)
    with open(BASELINE, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, sort_keys=False)
        fh.write("\n")
    return entries


def test_ci_yml_parses_and_names_many_test_files():
    """Parser sanity -- this is what stops a silent all-clear."""
    if os.environ.get("UPDATE_CI_REGISTRATION_BASELINE") == "1":
        _write_baseline()
    referenced = _referenced()
    assert len(referenced) >= MIN_REFERENCED, (
        f"only {len(referenced)} test files found in ci.yml run: commands "
        f"(floor {MIN_REFERENCED}) -- the parser or ci.yml's shape changed, "
        "so this check's diff is not trustworthy"
    )
    # Every referenced file should exist; a typo'd path is a step that errors.
    missing = sorted(referenced - _on_disk())
    assert not missing, f"ci.yml names test files that do not exist: {missing}"


def test_no_newly_unregistered_test_file():
    """A new test file must be registered in the same change that adds it."""
    new = sorted(_unregistered() - _load_baseline())
    assert not new, (
        "these test files are named by NO ci.yml step, so they will never "
        f"run in CI: {new}\n"
        "Add each to the step whose invariant it guards (or give it its own "
        "named step), then re-run. Do NOT add it to "
        "tests/fixtures/ci_unregistered_tests_baseline.json to silence this."
    )


def test_baseline_only_shrinks():
    """Baseline entries that are now registered must be removed from it."""
    baseline = _load_baseline()
    stale = sorted(baseline - _unregistered())
    assert not stale, (
        f"these files are now registered in ci.yml but still sit in the "
        f"baseline: {stale}\nRemove them: "
        "UPDATE_CI_REGISTRATION_BASELINE=1 pytest "
        "tests/test_ci_registers_every_test_file.py -q"
    )


def test_baseline_entries_all_exist_on_disk():
    """A deleted test file must leave the baseline too."""
    gone = sorted(_load_baseline() - _on_disk())
    assert not gone, f"baseline names files that no longer exist: {gone}"


def test_wallet_cap_and_cache_tests_are_registered():
    """The two files this change rescued stay registered."""
    referenced = _referenced()
    baseline = _load_baseline()
    for name in NEWLY_REGISTERED:
        assert name in referenced, (
            f"tests/{name} is no longer named in any ci.yml run: command -- "
            "it has returned to the passes-once-by-hand state"
        )
        assert name not in baseline, (
            f"tests/{name} is registered but still listed in the baseline"
        )


def test_this_check_is_itself_registered():
    """A registration ratchet that itself never runs is worthless."""
    assert SELF in _referenced(), (
        f"tests/{SELF} is not named in any ci.yml run: command"
    )


def test_this_file_contains_no_skip():
    """Pin the no-skip property rather than asserting it in prose.

    Anchored on the call site: the word appears in this file's own docstrings
    explaining the ban, so a bare substring scan would match its own prose and
    read as a violation.
    """
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    offenders = [
        i + 1
        for i, line in enumerate(lines)
        if re.match(r"^\s*(pytest\.skip\(|@pytest\.mark\.skip)", line)
    ]
    assert not offenders, f"skip introduced at lines {offenders}"
