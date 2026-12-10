"""/check lookup-cost instrumentation (had_q) + the machine-twin steer.

Context (Charlie, 2026-12-08, from the Dec 2-8 traffic report):

The Dec 2-4 fetcher drove 20,306 human pageviews on /check from a rotating
proxy pool, while making exactly 4 external /check.json calls. Two problems
fell out of that and this file guards both.

1. WE CANNOT PRICE IT. /check with no ?q= is a template render -- no Postgres,
   no node call. /check?q=<addr> costs 1 Postgres read plus at least one XRPL
   node call. `path = request.path` stores no query string, so from page_views
   the fetcher either cost ~55,690 node calls over seven days or zero. `had_q`
   records the BOOLEAN only, never the value.

2. NOTHING ADVERTISED THE JSON TWIN, so a machine client scraped HTML. A
   per-IP limit cannot reach this actor (thousands of IPs at ~3 requests each;
   the existing 60/min logged one 429 all week), so the lever is discovery:
   a Link header on /check plus a line in robots.txt and llms.txt.

Two properties here are load-bearing and are asserted structurally, not by
reading comments:

  * the q VALUE can never reach the database -- the ingest assigns `_had_q`
    from a bool() call, checked against the AST, so storing the string would
    have to change the shape of the code;
  * had_q is NOT a bot signal -- it must never appear in the same expression
    as is_bot.

Pure text + AST. No DB, no network, no `import app` (which makes live RPC
calls at import time).
"""

from __future__ import annotations

import ast
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app.py")
DB = os.path.join(ROOT, "db.py")
MIGRATION = os.path.join(
    ROOT, "migrations", "2026_12_08_page_views_had_q.sql")


def _read(p):
    with open(p, encoding="utf-8") as fh:
        return fh.read()


# ───────────────────────────── guard the guard ─────────────────────────────

def test_sources_are_present_and_non_trivial():
    for p in (APP, DB, MIGRATION):
        assert os.path.exists(p), f"{p} missing"
    assert len(_read(APP)) > 100_000
    assert len(_read(DB)) > 100_000
    assert "ALTER TABLE page_views" in _read(MIGRATION)


# ──────────────────────── 1. had_q: schema + writer ────────────────────────

def test_migration_adds_a_nullable_boolean_with_no_default():
    """Nullable + no default keeps it metadata-only on a large page_views
    (no table rewrite on Neon) and leaves pre-existing rows NULL."""
    sql = _read(MIGRATION)
    assert re.search(
        r"ALTER TABLE page_views\s+ADD COLUMN IF NOT EXISTS had_q BOOLEAN\s*;",
        sql), "migration must be an idempotent nullable BOOLEAN add"
    assert "DEFAULT" not in sql.upper().split("ALTER TABLE")[1], (
        "a DEFAULT would force a table rewrite and retroactively label "
        "history"
    )


def test_schema_ddl_declares_had_q():
    assert ("ALTER TABLE page_views ADD COLUMN IF NOT EXISTS had_q BOOLEAN"
            in _read(DB)), "had_q missing from db.py SCHEMA_DDL"


def test_no_boot_time_ddl_for_had_q():
    """Charlie's rule 2026-12-08, same as #236 and the wallet deploy_sha
    column: the app issues NO ALTER TABLE for this column.

    There must be no ensure_* helper and no startup hook. The column comes
    only from the owner-applied migration, after a schema-only backup.
    """
    db_src = _read(DB)
    app_src = _read(APP)
    assert "def ensure_page_views_had_q_column(" not in db_src, (
        "the boot-time DDL helper is back; had_q must be migration-only"
    )
    assert "ensure_page_views_had_q_column" not in app_src, (
        "app.py calls a had_q DDL helper at startup; that rule forbids it"
    )
    # app.py must not mention had_q DDL at all.
    for line in app_src.splitlines():
        code = line.split("#", 1)[0]
        if "ALTER TABLE" in code and "had_q" in code:
            raise AssertionError(
                f"app.py issues DDL for had_q: {line.strip()!r}"
            )
    # db.py has EXACTLY ONE had_q ALTER, and it is the declarative line in
    # SCHEMA_DDL. That constant is applied only by init_schema(), a manual
    # one-off -- it is not executed at boot and not executed by any request
    # path, which is why keeping had_q declared there (like is_poll) is
    # correct. A second occurrence would mean someone added a real DDL call.
    alters = [ln.strip() for ln in db_src.splitlines()
              if "ALTER TABLE" in ln.split("#", 1)[0] and "had_q" in ln]
    assert len(alters) == 1, (
        f"expected exactly one declarative had_q ALTER in db.py's SCHEMA_DDL, "
        f"found {len(alters)}: {alters}"
    )
    i = db_src.index(alters[0])
    assert "SCHEMA_DDL" in db_src[:i], (
        "the had_q ALTER is outside SCHEMA_DDL, so something executes it"
    )
    # And nothing may execute an ALTER for it.
    for m in re.finditer(r"cur\.execute\(", db_src):
        seg = db_src[m.start():m.start() + 260]
        if "ALTER TABLE" in seg and "had_q" in seg:
            raise AssertionError(
                "db.py executes an ALTER for had_q; it must be "
                "migration-only"
            )


def test_had_q_presence_is_a_cached_read_only_probe():
    """With no boot DDL, the writer must detect the column instead -- and do
    it as a READ, cached, so it costs ~one query per re-probe window rather
    than one per request, and picks the column up after the migration without
    needing a restart."""
    src = _read(DB)
    assert "def page_views_has_had_q(" in src
    i = src.index("def page_views_has_had_q(")
    body = src[i:i + 2500]
    assert "information_schema.columns" in body, (
        "presence must be probed from the catalog, not assumed"
    )
    assert "ALTER" not in body.upper(), "the probe must never issue DDL"
    assert "_HAD_Q_STATE" in body, "the probe result must be cached"
    assert "_HAD_Q_REPROBE_SECONDS" in src, (
        "a negative result must be re-probed, or the column would never be "
        "used until the next deploy"
    )


def test_probe_failure_does_not_cache_a_negative():
    """A transient PG error must not pin had_q off for the process life."""
    src = _read(DB)
    i = src.index("def page_views_has_had_q(")
    body = src[i:i + 2500]
    tail = body[body.index("except Exception"):]
    assert "_HAD_Q_STATE =" not in tail, (
        "the except branch must not cache a negative; it should decline this "
        "row and let the next call re-probe"
    )
    assert "return False" in tail, "probe must fail closed"


def test_migration_file_documents_manual_application():
    sql = _read(MIGRATION)
    assert "APPLIED BY HAND" in sql, (
        "the migration must state that it is not applied at boot"
    )
    assert "lock_timeout" in sql, (
        "the migration must carry the lock_timeout guidance, since nothing "
        "sets it automatically any more"
    )


def test_writer_omits_had_q_until_the_column_is_proven():
    """The rollback-order property.

    db.log_page_view must name had_q only when the boot probe proved the
    column exists, so the column can be dropped with this code still
    deployed and the only loss is the had_q value -- never a pageview row.
    A writer that assumed the column would turn a pending or reverted
    migration into total loss of page_views ingest.
    """
    # REWRITTEN 2026-12-10 (Stage 0 provenance PR). This test previously
    # asserted the SHAPE of log_page_view: the literal
    # `if page_views_has_had_q():`, two separate `INSERT INTO page_views`
    # statements, and no `had_q` in the else-branch. Stage 0 added a SECOND
    # independent optional column group (host, cf_ray, trusted_provenance),
    # and as nested if/else that shape becomes four near-identical INSERT
    # statements -- which every future migration then has to edit four
    # times. The statement is now assembled by the pure helper
    # db.page_view_insert_shape().
    #
    # The PROPERTY this test exists to protect is unchanged and is now
    # asserted directly rather than via the shape, which makes it stronger:
    # previously a writer could have named had_q unconditionally inside the
    # gated branch and still passed. Here we check the actual output.
    src = _read(DB)
    i = src.index("def log_page_view(")
    body = src[i:i + 4000]
    assert "page_views_has_had_q()" in body, (
        "log_page_view must consult the had_q presence probe"
    )

    import db as _db

    def _cols(has_had_q, has_provenance):
        cols, _ = _db.page_view_insert_shape(
            path="/check", visitor_hash=None, referrer=None, user_agent=None,
            country=None, utm_source=None, ip_day_hash=None,
            region_code=None, status=200, is_bot=None, is_poll=None,
            had_q=True, host="h", cf_ray="r", trusted_provenance=True,
            has_had_q=has_had_q, has_provenance=has_provenance, now=0,
        )
        return cols

    # The rollback-order property: column unproven -> never named.
    assert "had_q" not in _cols(False, False), (
        "had_q must not be named when the probe has not proven the column"
    )
    assert "had_q" not in _cols(False, True), (
        "had_q must not be named just because the provenance columns exist"
    )
    assert "had_q" in _cols(True, False), (
        "had_q must be named once the probe proves the column"
    )
    # And the same guarantee for the Stage 0 group, in both directions.
    for c in ("host", "cf_ray", "trusted_provenance"):
        assert c not in _cols(True, False), (
            f"{c} must not be named while its migration is pending"
        )
        assert c in _cols(True, True)


def test_log_page_view_accepts_had_q():
    tree = ast.parse(_read(DB))
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "log_page_view"),
              None)
    assert fn is not None
    args = [a.arg for a in fn.args.args] + [a.arg for a in fn.args.kwonlyargs]
    assert "had_q" in args, "log_page_view has no had_q parameter"


# ───────────────── 1b. the q VALUE must never reach the DB ─────────────────

def test_ingest_stores_only_a_boolean_never_the_q_value():
    """Structural, not textual: the assignment to `_had_q` must be a bool()
    call. Storing the string would require changing the shape of the code,
    which this test would then fail on."""
    tree = ast.parse(_read(APP))
    assigns = [n for n in ast.walk(tree)
               if isinstance(n, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == "_had_q"
                       for t in n.targets)]
    assert assigns, "no assignment to _had_q found in app.py"
    shapes = []
    for a in assigns:
        v = a.value
        if isinstance(v, ast.Constant) and v.value is None:
            shapes.append("None")
        elif isinstance(v, ast.Call) and isinstance(v.func, ast.Name) \
                and v.func.id == "bool":
            shapes.append("bool")
        else:
            shapes.append(ast.dump(v)[:80])
    assert set(shapes) <= {"None", "bool"}, (
        f"_had_q must only ever be None or bool(...); found {shapes}. "
        "Anything else risks persisting the pasted lookup value."
    )
    assert "bool" in shapes, "_had_q is never actually computed"


def test_had_q_is_scoped_to_the_check_surface():
    src = _read(APP)
    m = re.search(r"_HAD_Q_PATHS\s*=\s*\(([^)]*)\)", src)
    assert m, "_HAD_Q_PATHS not found"
    paths = set(re.findall(r'"([^"]+)"', m.group(1)))
    assert paths == {"/check", "/check.json"}, (
        f"had_q must be set on the /check surface only, got {paths}. Setting "
        "it site-wide would make the column mostly-FALSE noise."
    )


def test_had_q_is_never_a_bot_signal():
    """HARD RULE. had_q must never imply is_bot, and the two must never share
    an expression -- a reader who opens /check without pasting is a reader."""
    src = _read(APP)
    for line in src.splitlines():
        code = line.split("#", 1)[0]
        if "had_q" in code and "is_bot" in code:
            raise AssertionError(
                f"had_q and is_bot appear in one expression: {line.strip()!r}"
            )


# ──────────────────────── 2. steer to the JSON twin ────────────────────────

def test_check_advertises_the_json_twin_as_a_link_header():
    src = _read(APP)
    assert 'rel="alternate"' in src, "no rel=alternate advertisement"
    assert "</check.json>" in src, "Link header does not point at /check.json"
    assert 'type="application/json"' in src
    assert "def _check_alternate_link(" in src, (
        "expected a dedicated after_request hook, because /check has five "
        "return points and the header belongs on all of them"
    )


def test_robots_txt_points_machine_clients_at_the_twin():
    src = _read(APP)
    i = src.index("def robots_txt(")
    body = src[i:i + 3000]
    assert "/check.json" in body, "robots.txt does not mention the twin"
    assert "# Machine clients" in body, (
        "the steer must be a comment -- robots.txt has no standard "
        "'alternate' directive"
    )


def test_llms_txt_points_machine_clients_at_the_twin():
    src = _read(APP)
    i = src.index("_LLMS_TXT")
    body = src[i:i + 40000]
    assert "/check.json" in body, "llms.txt does not mention the twin"


def test_robots_txt_still_disallows_the_operational_surface():
    """The steer must not have loosened anything. These Disallow lines are
    load-bearing: /wallet/ alone is an unbounded crawlable address space."""
    src = _read(APP)
    i = src.index("def robots_txt(")
    body = src[i:i + 3000]
    for d in ("Disallow: /healthz", "Disallow: /api/", "Disallow: /lookup",
              "Disallow: /v2", "Disallow: /wallet/"):
        assert d in body, f"{d!r} disappeared from robots.txt"
