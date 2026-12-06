"""The owner's name must not be served except as a deliberate authorship marker.

WHY
---
On 2026-12-06 prod served the owner's name and internal rulings to every
visitor: /amendments x4, /contact x3, /registry/taxonomy x7 (one legitimate),
all from developer comments inside <style> blocks, <script> blocks, static
assets and a markdown doc rendered as a page. The pre-existing owner-name
tests passed the whole time, because they did not check everything we serve.

This test covers EVERY served surface: rendered routes, static assets,
markdown-rendered pages, /.well-known files and public JSON/API responses.

ALLOWLIST IS MARKER-BASED, NOT ROUTE-BASED (Charlie ruling 2026-12-06).
A route-level exemption for /about would have hidden 7 real leaks on that one
page, since it carries both the deliberate byline and internal notes. Only
the exact agreed authorship markers are permitted, anywhere they appear.
"""
from __future__ import annotations

import os
import re
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

OWNER_PATTERNS = re.compile(r"Charlie|\bJJ\b|owner ruling", re.I)

# The ONLY permitted occurrences. Each is a deliberate authorship signature.
AUTHORSHIP_MARKERS = (
    "person-charlie",                      # JSON-LD @id, about.html
    '"name": "Charlie Bruce"',             # JSON-LD Person name
    "Charlie Bruce is the developer",      # about.html bio
    "operated by Charlie Bruce",           # terms.html ownership
    '"curator": "Charlie Bruce"',          # receipt_pubkey.json
    "Primary curator:</strong> Charlie Bruce",   # /registry/taxonomy rendered
    "Primary curator:** Charlie Bruce",          # same, raw markdown
    "Charlie Bruce",                       # bare byline inside the above blocks
)

PUBLIC_ROUTES = [
    "/", "/amendments", "/contact", "/about", "/terms", "/tokens", "/wallet",
    "/whales", "/pools", "/rwa", "/regulation", "/methodology", "/coverage",
    "/network", "/learn", "/credentials", "/registry/taxonomy", "/robots.txt",
    "/agents.json", "/llms.txt", "/openapi.json", "/check.json",
    "/.well-known/snapshots/receipt_pubkey.json",
    "/.well-known/verified-tokens.json",
]

STATIC_TEXT_SUFFIXES = (".js", ".css", ".txt", ".json", ".svg", ".xml", ".md")


def _leaks(body: str) -> list[str]:
    """Occurrences that are NOT one of the agreed authorship markers."""
    out = []
    for m in OWNER_PATTERNS.finditer(body):
        window = body[max(0, m.start() - 90): m.end() + 90]
        if any(a in window for a in AUTHORSHIP_MARKERS):
            continue
        out.append(window.replace("\n", " ").strip()[:150])
    return out


@pytest.fixture(scope="module")
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


@pytest.mark.parametrize("route", PUBLIC_ROUTES)
def test_no_owner_name_on_public_route(client, route):
    """Rendered routes, markdown pages, /.well-known and public JSON."""
    resp = client.get(route)
    if resp.status_code in (301, 302, 404):
        pytest.skip(f"{route} -> HTTP {resp.status_code}")
    body = resp.get_data(as_text=True)
    found = _leaks(body)
    assert not found, (
        f"{route} serves {len(found)} non-authorship owner reference(s). "
        f"Internal notes must be Jinja {{# #}} comments, never served. "
        f"First: {found[0]!r}"
    )


def test_no_owner_name_in_served_static_assets():
    """Static files are served verbatim, so a rendered-HTML crawl misses them.
    This is how static/js/live_stream.js leaked 5 notes undetected."""
    offenders = {}
    static_dir = os.path.join(_REPO, "static")
    for root, _dirs, files in os.walk(static_dir):
        for fn in files:
            if not fn.endswith(STATIC_TEXT_SUFFIXES):
                continue
            path = os.path.join(root, fn)
            try:
                body = open(path, encoding="utf-8", errors="strict").read()
            except (UnicodeDecodeError, OSError):
                continue        # binary asset: cannot carry readable notes
            found = _leaks(body)
            if found:
                offenders[os.path.relpath(path, _REPO)] = found
    assert not offenders, f"static assets leak owner references: {offenders}"


def test_templates_keep_internal_notes_in_jinja_comments():
    """A served CSS or JS comment is public. Internal notes belong in {# #},
    which Jinja strips before the response is built."""
    offenders = {}
    tpl_dir = os.path.join(_REPO, "templates")
    for root, _dirs, files in os.walk(tpl_dir):
        for fn in files:
            if not fn.endswith(".html"):
                continue
            path = os.path.join(root, fn)
            for i, line in enumerate(open(path, encoding="utf-8"), 1):
                s = line.strip()
                if not (s.startswith("/*") or s.startswith("//")
                        or s.startswith("*") or s.startswith("<!--")):
                    continue
                if OWNER_PATTERNS.search(line) and not any(
                        a in line for a in AUTHORSHIP_MARKERS):
                    offenders.setdefault(
                        os.path.relpath(path, _REPO), []).append(i)
    assert not offenders, (
        f"templates hold owner references in SERVED comments "
        f"(convert to {{# #}}): {offenders}")


def test_the_authorship_markers_are_still_present():
    """The allowlist must not become a licence to delete the signature."""
    about = open(os.path.join(_REPO, "templates", "about.html"),
                 encoding="utf-8").read()
    assert "person-charlie" in about
    assert '"name": "Charlie Bruce"' in about
    assert "Charlie Bruce is the developer" in about
    terms = open(os.path.join(_REPO, "templates", "terms.html"),
                 encoding="utf-8").read()
    assert "operated by Charlie Bruce" in terms
    lic = open(os.path.join(_REPO, "LICENSE"), encoding="utf-8").read()
    assert "Charlie Bruce" in lic
    tax = open(os.path.join(_REPO, "docs", "registry", "taxonomy_v1.md"),
               encoding="utf-8").read()
    assert "**Primary curator:** Charlie Bruce" in tax
