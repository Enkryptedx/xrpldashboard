"""disk_alert_canary must be meta-watched by the copy that actually runs.

The disk-full alert ran hourly from 2026-09-29 and was invisible for two
months, for two independent reasons that each look harmless alone:

 1. NO STAMP. Its plist exec'd the Python directly
    (venv/bin/python3 disk_alert_canary.py) instead of going through a
    run_*.sh wrapper like every sibling. The wrapper is what writes
    launchd_state/<label>_last_ok, so that file never existed -- not stale,
    never created.

 2. NO WATCH IN THE COPY THAT RUNS. A meta-watch entry was added to the
    private_infra copy of dockvault_mirror_freshness_canary.py on
    2026-10-13, but the scheduled job runs
    launchd/run_dockvault_mirror_freshness_canary.sh, which does
    `cd $REPO_ROOT && exec ./venv/bin/python3
    dockvault_mirror_freshness_canary.py` -- THIS copy, which had no entry.

Two diverged copies of one canary: the copy with the watch never ran on a
schedule, and the copy that ran had no watch. Nothing was broken enough to
notice, and the only reason it surfaced at all was a hand-invocation of the
private copy on 2026-11-28.

The lesson these tests pin: registering a watch is only real in the file the
scheduler executes, and a watch on a job that cannot stamp is a guaranteed
false page. Both halves have to land together.
"""

import re

import pytest

import dockvault_mirror_freshness_canary as C


def _labels():
    return [j[0] for j in C.JOBS]


def test_disk_alert_canary_is_meta_watched():
    assert "disk_alert_canary" in _labels(), (
        "the disk-full alert is not meta-watched by the copy the scheduler "
        "runs; a watch in another copy of this file does nothing"
    )


def test_disk_alert_ceiling_matches_its_hourly_cadence():
    """2h ceiling on an hourly job = one missed tick of grace."""
    entry = next(j for j in C.JOBS if j[0] == "disk_alert_canary")
    label, ceiling, desc = entry
    assert ceiling == 2 * 3600, f"expected 2h ceiling, got {ceiling}s"
    assert desc.strip(), "every JOBS entry carries a description"


def test_disk_alert_description_records_how_it_stamps():
    """The description must say the stamp comes from the wrapper. The original
    failure was precisely that no wrapper existed, so this is the fact a
    future reader needs."""
    entry = next(j for j in C.JOBS if j[0] == "disk_alert_canary")
    desc = entry[2].lower()
    assert "run_disk_alert_canary.sh" in desc or "wrapper" in desc, desc
    assert "last_ok" in desc, desc


def test_findings_do_not_withhold_the_stamp():
    """A disk-full FINDING must still stamp last_ok. Otherwise a real
    80%-full disk would read as 'canary stale' instead of 'disk full', and
    the freshness canary would mask the very alert it is watching.
    """
    entry = next(j for j in C.JOBS if j[0] == "disk_alert_canary")
    desc = entry[2].lower()
    assert "walker_health" in desc, (
        "the entry must record that findings travel via walker_health, not "
        "by withholding the stamp: " + desc
    )


# ── list-wide invariants ────────────────────────────────────────────

def test_no_duplicate_labels():
    labels = _labels()
    dupes = {x for x in labels if labels.count(x) > 1}
    assert not dupes, f"duplicate JOBS labels: {dupes}"


def test_every_ceiling_is_a_positive_int():
    for label, ceiling, _ in C.JOBS:
        assert isinstance(ceiling, int) and ceiling > 0, (label, ceiling)


def test_every_entry_has_a_three_part_shape():
    for j in C.JOBS:
        assert len(j) == 3, j
        assert isinstance(j[0], str) and j[0]
        assert isinstance(j[2], str) and j[2].strip()


def test_missing_stamp_file_is_a_finding_not_a_silent_pass():
    """check_one must report a missing last_ok as not-ok. This is what finally
    exposed disk_alert_canary, and it must never degrade into a skip."""
    res = C.check_one("definitely_not_a_real_job_xyz", 3600)
    assert res["ok"] is False
    assert res["reason"] == "missing_last_ok_file"
    assert res["age_seconds"] is None
