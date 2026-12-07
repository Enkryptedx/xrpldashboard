"""Gate 5 allows EXACTLY one thing: an untracked `*.json` directly inside
`signed_registry_snapshots/`. Nothing else.

The nightly signer writes its registry envelope into the git working tree, so
the tree is dirty by design every night and gate 5's plain clean-tree check
would need a carve-out PR before every ceremony (Charlie ruling 2026-12-06,
"option A": put the allowance in the gate).

The risk in any such allowance is that it widens. These tests pin the edges:
a MODIFIED tracked snapshot is post-signing tampering and must stay red, a
non-`.json` file in that directory is not a snapshot, a nested path is not
"directly inside", and git's collapsed `?? dir/` form is not evidence about
the files within it.

Pure text in / verdict out: no git, no DB, no network.
"""

from __future__ import annotations

import anchor_preflight as ap

SNAP = "signed_registry_snapshots"
ALLOWED = f"?? {SNAP}/2026-12-06.json"


def test_empty_tree_is_clean():
    assert ap.tree_is_anchor_clean([]) is True
    assert ap.unexpected_entries([]) == []


def test_blank_lines_ignored():
    assert ap.tree_is_anchor_clean(["", "   ", "\n"]) is True


def test_single_untracked_snapshot_is_allowed():
    assert ap.tree_is_anchor_clean([ALLOWED]) is True
    assert ap.unexpected_entries([ALLOWED]) == []


def test_many_untracked_snapshots_are_allowed():
    lines = [f"?? {SNAP}/2026-11-{d:02d}.json" for d in range(20, 31)]
    assert ap.tree_is_anchor_clean(lines) is True


def test_trailing_newlines_tolerated():
    assert ap.tree_is_anchor_clean([ALLOWED + "\n", ALLOWED + "\r\n"]) is True


# ---------------------------------------------------------------- denials

def test_modified_tracked_snapshot_is_rejected():
    """An already-committed envelope changing on disk is post-signing
    tampering -- the exact thing gate 5 exists to catch. It must NOT be
    swept up by the untracked allowance."""
    line = f" M {SNAP}/2026-11-01.json"
    assert ap.tree_is_anchor_clean([line]) is False
    assert ap.unexpected_entries([line]) == [line]


def test_staged_snapshot_is_rejected():
    line = f"M  {SNAP}/2026-11-01.json"
    assert ap.tree_is_anchor_clean([line]) is False


def test_added_snapshot_is_rejected():
    line = f"A  {SNAP}/2026-12-06.json"
    assert ap.tree_is_anchor_clean([line]) is False


def test_deleted_snapshot_is_rejected():
    line = f"D  {SNAP}/2026-11-01.json"
    assert ap.tree_is_anchor_clean([line]) is False


def test_renamed_into_snapshot_dir_is_rejected():
    line = f"R  other.json -> {SNAP}/2026-12-06.json"
    assert ap.tree_is_anchor_clean([line]) is False


def test_non_json_in_snapshot_dir_is_rejected():
    for name in ("notes.txt", "2026-12-06.json.bak", "README", "x.JSON.txt"):
        line = f"?? {SNAP}/{name}"
        assert ap.tree_is_anchor_clean([line]) is False, name


def test_nested_path_in_snapshot_dir_is_rejected():
    """`*.json` means directly inside, not anywhere beneath."""
    for p in (f"{SNAP}/nested/x.json", f"{SNAP}/a/b/c.json"):
        line = f"?? {p}"
        assert ap.tree_is_anchor_clean([line]) is False, p


def test_collapsed_directory_form_is_rejected():
    """`git status --porcelain` without `-uall` collapses a wholly-untracked
    directory to one `?? dir/` entry. That is not evidence about the files
    inside, so the gate must refuse it rather than guess."""
    for line in (f"?? {SNAP}/", f"?? {SNAP}"):
        assert ap.tree_is_anchor_clean([line]) is False, line


def test_json_outside_snapshot_dir_is_rejected():
    for p in ("2026-12-06.json", "other_dir/2026-12-06.json",
              "signed_snapshots/2026-12-06.json"):
        line = f"?? {p}"
        assert ap.tree_is_anchor_clean([line]) is False, p


def test_lookalike_sibling_directory_is_rejected():
    """A directory whose name merely STARTS with the allowed one."""
    line = f"?? {SNAP}_old/2026-12-06.json"
    assert ap.tree_is_anchor_clean([line]) is False


def test_source_change_is_rejected():
    for line in ("?? app.py", " M app.py", "M  db.py", " M token_names.json"):
        assert ap.tree_is_anchor_clean([line]) is False, line


def test_mixed_reports_only_the_unexpected():
    bad = " M app.py"
    lines = [ALLOWED, bad, f"?? {SNAP}/2026-12-05.json"]
    assert ap.tree_is_anchor_clean(lines) is False
    assert ap.unexpected_entries(lines) == [bad]


# ---------------------------------------------------------------- report

def test_report_green_counts_allowed_snapshots():
    out = ap.gate5_report([ALLOWED, f"?? {SNAP}/2026-12-05.json"])
    assert out.startswith("gate5 GREEN"), out
    assert "2 expected" in out, out


def test_report_red_names_the_offender():
    out = ap.gate5_report([ALLOWED, " M app.py"])
    assert out.startswith("gate5 RED"), out
    assert "app.py" in out, out


def test_report_green_on_empty_tree():
    assert ap.gate5_report([]).startswith("gate5 GREEN")


def test_allowance_predicate_is_narrow():
    """Guard the guard: the predicate itself, independent of porcelain
    parsing, must accept only the one shape."""
    assert ap.path_is_allowed_untracked(f"{SNAP}/2026-12-06.json") is True
    for p in (f"{SNAP}/nested/x.json", f"{SNAP}/notes.txt", f"{SNAP}/",
              "app.py", f"{SNAP}_old/x.json", f"x/{SNAP}/y.json"):
        assert ap.path_is_allowed_untracked(p) is False, p
