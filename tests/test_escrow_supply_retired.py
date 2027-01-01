"""escrow_supply.py is retired, and the absent case must never print a zero.

2027-01-01. `escrow_supply_snapshot` is a singleton row whose only writer,
escrow_supply_walker, was retired 2026-09-25 -- frozen at fetched_at
2026-09-24 21:21:58Z. Two code paths still read it:

  app.py  /cold-storage route     -> `locked`, a template {% elif %} fallback
  app.py  _build_xrp_distribution -> homepage headline fallback when
                                     xrp_supply_block has no escrow side

The homepage one was ACCIDENTALLY LOAD-BEARING. Its ancient
cached_age_seconds made escrow_age enormous, so escrow_stale went True and the
template withheld the figure. Deleting the read without replacing that signal
leaves escrow_age None -> escrow_stale False -> the donut printing "0M XRP"
with "0.0%" beside it: a flat claim that no XRP is escrowed, and with no
as-of line either, because :982 needs escrow_stale or escrow_ledger_index and
would have had neither.

`escrow_unavailable` is an explicit flag so the template distinguishes ABSENT
from STALE instead of inferring absence from a stale row's age.

Supersedes tests/test_cold_storage_fallback_sourcing.py (#329), which taught
the route not to let an undisplayed fallback taint page_sourcing. There is no
longer a fallback to mis-weight. No DB, no network.
"""

import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

INDEX = ("templates", "index.html")
COLD = ("templates", "cold_storage.html")


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Jinja {# #} comments stripped -- a 'this must be gone' assertion will
    otherwise match the comment documenting the removal."""
    return re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)


def _render_fragment(marker, xd):
    """Render one real line out of index.html against a fake `xd`.

    Pulled from the live template rather than retyped, so the test cannot
    drift from the markup it is guarding.
    """
    import app as A
    src = _read(*INDEX)
    line = next(ln for ln in src.splitlines() if marker in ln)
    with A.app.test_request_context("/"):
        return A.app.jinja_env.from_string(line).render(xd=xd)


# --------------------------------------------------------------------------
# The module is gone
# --------------------------------------------------------------------------

def test_escrow_supply_module_is_retired():
    assert not os.path.exists(os.path.join(HERE, "escrow_supply.py"))


def test_nothing_imports_the_retired_module():
    """A leftover import would be an ImportError at request time, not startup,
    because both call sites imported it function-locally."""
    offenders = []
    for root, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs
                   if d not in (".git", "venv", "__pycache__", ".civ")]
        for fn in files:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            body = open(path, encoding="utf-8", errors="replace").read()
            if re.search(r"^\s*(from escrow_supply import|import escrow_supply)",
                         body, re.M):
                offenders.append(os.path.relpath(path, HERE))
    assert not offenders, f"still importing retired module: {offenders}"


def test_cold_storage_route_no_longer_passes_locked():
    src = _read("app.py")
    assert "locked=locked," not in src
    assert "fetch_escrow_locked_from_db" not in src


def test_cold_storage_template_has_no_locked_fallback():
    src = _read_no_comments(*COLD)
    assert "locked.total_xrp" not in src
    assert "locked.object_count" not in src
    assert "locked.cached_age_seconds" not in src


# --------------------------------------------------------------------------
# THE REQUIRED GUARD (Charlie, 2027-01-01): absent must never render a zero
# --------------------------------------------------------------------------

ABSENT = {"escrow_unavailable": True, "escrow_stale": False,
          "escrowed_xrp": 0.0, "escrowed_pct": 0.0,
          "escrow_ledger_index": None, "escrow_age_seconds": None,
          "escrow_as_of_utc": None}


def test_absent_case_never_renders_0M_XRP():
    out = _render_fragment('class="sat-val"', ABSENT)
    assert "0M XRP" not in out, "absent escrow rendered a false zero"
    assert "0.0B XRP" not in out
    assert "unavailable" in out


def test_absent_case_never_renders_zero_percent():
    out = _render_fragment('class="sat-pct"', ABSENT)
    assert "0.0%" not in out, "absent escrow rendered a false 0.0%"
    assert "%" not in out, "the percentage must be withheld entirely"


def test_absent_case_is_checked_before_stale():
    """Order matters: if escrow_stale were checked first, an absent figure
    with a stale-looking age would print 'paused' and :982 would then render
    'refresh paused since None'."""
    src = _read(*INDEX)
    line = next(ln for ln in src.splitlines() if 'class="sat-val"' in ln)
    assert line.index("escrow_unavailable") < line.index("escrow_stale")


def test_stale_case_still_says_paused():
    """Don't over-suppress: a stale-but-present figure keeps its own wording."""
    stale = dict(ABSENT, escrow_unavailable=False, escrow_stale=True,
                 escrowed_xrp=29_800_000_000.0)
    out = _render_fragment('class="sat-val"', stale)
    assert "paused" in out
    assert "unavailable" not in out


def test_healthy_case_still_renders_the_figure():
    ok = dict(ABSENT, escrow_unavailable=False, escrow_stale=False,
              escrowed_xrp=29_800_000_000.0, escrowed_pct=29.8)
    val = _render_fragment('class="sat-val"', ok)
    pct = _render_fragment('class="sat-pct"', ok)
    assert "29.8B XRP" in val
    assert "29.8%" in pct


# --------------------------------------------------------------------------
# The as-of line must not say "since None"
# --------------------------------------------------------------------------

def test_unavailable_branch_exists_and_avoids_the_stale_wording():
    """Anchored on the unique as-of wording, NOT on the shared
    `{% if xd.escrow_unavailable %}` guard.

    Two lines carry that guard -- the sat-val donut label at :933 and this
    as-of branch -- so indexing on it lands on whichever comes first in the
    file. The first version of this test did exactly that and failed against
    the donut line while the code was correct.
    """
    src = _read(*INDEX)
    i = src.index("escrow figure unavailable")
    # Cut at the real branch boundaries. A fixed-width window around the
    # anchor spills into the adjacent {% elif xd.escrow_stale %} arm, which
    # legitimately contains "refresh paused since" -- the second version of
    # this test asserted that phrase was absent and failed on the NEIGHBOUR
    # while the code was correct.
    start = src.rindex("{% if xd.escrow_unavailable %}", 0, i)
    end = src.index("{% elif", i)
    branch = src[start:end]
    assert "live Ripple escrow cohort on /cold-storage" in branch
    assert "refresh paused since" not in branch, \
        "reusing the stale wording would render 'since None'"
    assert "escrow_as_of_utc" not in branch, \
        "an absent block has no as-of stamp to print"


def test_both_unavailable_guards_are_present():
    """The donut label and the as-of line each need their own guard; one
    without the other leaves either a bare zero or a missing explanation."""
    src = _read(*INDEX)
    assert src.count("xd.escrow_unavailable") >= 3, (
        "expected the guard on sat-val, sat-pct and the as-of branch"
    )


def test_flag_is_set_and_returned_by_the_builder():
    src = _read("app.py")
    assert "escrow_unavailable = True" in src
    assert '"escrow_unavailable": escrow_unavailable,' in src


def test_builder_no_longer_reads_the_dead_table_for_the_headline():
    """The else branch must produce the flag, not a stale figure."""
    src = _read("app.py")
    i = src.index("def _build_xrp_distribution(")
    body = src[i:i + 6000]
    assert "fetch_escrow_locked_from_db" not in body
    assert "escrow_unavailable = True" in body
