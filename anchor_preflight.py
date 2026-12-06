"""Anchor pre-flight gate 5: the working tree must hold no unexpected local
state before a chain root is stamped on-ledger.

Why this exists (2026-12-06, Charlie ruling "option A"): the nightly signer
writes `signed_registry_snapshots/<date>.json` INTO the git working tree. The
envelope is already durable in Postgres (PG-first, Charlie 2026-09-21 — see
`app.py` `serve_signed_registry_snapshot`); the disk copy is the fallback
resilience layer. So the tree is dirty by design every single night, and gate
5's plain "tree is clean" assertion could only be satisfied by committing those
files first — a carve-out PR before every ceremony.

This moves the allowance into the gate, where the mismatch actually lives:
gate 5 asserts "no unexpected local state", and a freshly-signed registry
snapshot is *expected*. Everything else is not.

Deliberately narrow. ONLY an UNTRACKED `*.json` directly inside
`signed_registry_snapshots/` is permitted. In particular a MODIFIED tracked
snapshot is NOT permitted: an already-committed envelope changing on disk is
post-signing tampering, which is precisely what this gate must catch.

Pure text in / verdict out: callers pass the lines of
`git status --porcelain`, so this is testable with no git, no DB and no
network.

IMPORTANT — run git with `--untracked-files=all`:

    git status --porcelain --untracked-files=all

With the default `normal` mode git COLLAPSES a wholly-untracked directory to a
single `?? dir/` entry. This module rejects that collapsed form rather than
guessing what is inside it, because a bare directory entry is not evidence
that every file within is an allowed snapshot.
"""

from __future__ import annotations

import re

SNAPSHOT_DIR = "signed_registry_snapshots"

# Untracked, directly inside the snapshot dir, with a .json suffix, and no
# nested path segment. `[^/]+` is what keeps `nested/x.json` out.
_ALLOWED_UNTRACKED = re.compile(rf"^{re.escape(SNAPSHOT_DIR)}/[^/]+\.json$")


def path_is_allowed_untracked(path: str) -> bool:
    """True for an untracked path the anchor gate tolerates."""
    return bool(_ALLOWED_UNTRACKED.match(path))


def _split_porcelain(line: str) -> tuple[str, str]:
    """Return (status, path) for one `git status --porcelain` v1 line.

    Porcelain v1 is 2 status chars, a space, then the path. Rename/copy
    entries carry `old -> new`; the destination is what exists in the tree.
    """
    status = line[:2]
    path = line[3:] if len(line) > 3 else ""
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    # git quotes paths containing specials (core.quotePath). Keep the quotes
    # off the comparison but never unescape -- an unexpected path only needs
    # to be reported, not resolved.
    if path.startswith('"') and path.endswith('"') and len(path) >= 2:
        path = path[1:-1]
    return status, path


def unexpected_entries(porcelain_lines) -> list[str]:
    """Return the porcelain lines representing state the gate will not allow.

    An empty list means gate 5 is green.
    """
    unexpected: list[str] = []
    for raw in porcelain_lines:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        status, path = _split_porcelain(line)
        if status == "??" and path_is_allowed_untracked(path):
            continue
        unexpected.append(line)
    return unexpected


def tree_is_anchor_clean(porcelain_lines) -> bool:
    """True when the only local state is freshly-signed registry snapshots."""
    return not unexpected_entries(porcelain_lines)


def gate5_report(porcelain_lines) -> str:
    """One-line verdict for the pre-flight report."""
    lines = [l.rstrip("\r\n") for l in porcelain_lines if l.strip()]
    unexpected = unexpected_entries(lines)
    allowed = len(lines) - len(unexpected)
    if unexpected:
        return (
            f"gate5 RED: {len(unexpected)} unexpected path(s) "
            f"(allowed snapshots: {allowed}) -> {', '.join(unexpected[:5])}"
        )
    return f"gate5 GREEN: {allowed} expected registry snapshot(s), nothing else"
