"""issuer_facts writer, phase 1 — node-sourced fields only.

issuer_facts held 10,663 rows from one out-of-band load on 2026-09-06
23:42:53 UTC, never updated, with NO writer in the tree. But the staleness
was the lesser problem: `first_ledger_seen` and `trustline_count` were NULL
on EVERY row, and those are the two columns its readers depend on --
/admin/token-review's "issuer age" and "trustline count" evidence fields
were blank for every card, and curator_review_queue's freshness_mult
compares against MAX(first_ledger_seen), which is NULL for an all-NULL
column, so the new-issuer queue bonus had never fired for anyone.

Meanwhile facts_completeness averaged 92.56 with two of its inputs entirely
absent. A completeness score that reads 92 while its inputs are missing is
worse than no score at all, because it tells a reader to stop looking.

Phase 1 scope: only what our own node answers in one account_info + one
account_objects per issuer. It must NEVER blank first_ledger_seen or
trustline_count (phases 2/3 populate those), and must never claim full
completeness while they are absent.
"""

import pytest

import issuer_facts_writer as W


# ── completeness cannot overstate ───────────────────────────────────

def test_phase1_completeness_caps_below_100():
    """9 of 11 scored fields are observable in phase 1, so the ceiling is 82.
    The old score could read 92+ with two inputs entirely NULL."""
    assert W.PHASE1_MAX_COMPLETENESS == 82
    assert W.PHASE1_MAX_COMPLETENESS < 100


def test_completeness_of_a_full_phase1_row_is_the_cap():
    row = {f: "x" for f in W.PHASE1_FIELDS}
    assert W.completeness(row) == W.PHASE1_MAX_COMPLETENESS


def test_completeness_does_not_count_null_phase2_or_phase3_fields():
    row = {f: "x" for f in W.PHASE1_FIELDS}
    row["first_ledger_seen"] = None
    row["trustline_count"] = None
    assert W.completeness(row) == W.PHASE1_MAX_COMPLETENESS


def test_completeness_reaches_100_only_with_all_eleven():
    row = {f: "x" for f in W.PHASE1_FIELDS}
    row["first_ledger_seen"] = 90_000_000
    row["trustline_count"] = 42
    assert W.completeness(row) == 100


def test_a_known_absent_domain_still_counts_as_observed():
    """domain=None means the node said there is no Domain. "Known absent" and
    "never looked" are different states; only the second should cost score."""
    row = {f: "x" for f in W.PHASE1_FIELDS}
    row["domain"] = None
    assert W.completeness(row) == W.PHASE1_MAX_COMPLETENESS


def test_an_unobserved_field_does_cost_score():
    row = {f: "x" for f in W.PHASE1_FIELDS}
    del row["regular_key"]
    assert W.completeness(row) < W.PHASE1_MAX_COMPLETENESS


# ── the upsert must not blank the phase 2/3 columns ─────────────────

def test_upsert_columns_exclude_phase2_phase3_and_first_seen():
    """THE regression this guards: including these in the DO UPDATE list
    would blank 10,663 rows of future phase-2/3 work on every daily run."""
    for col in ("first_ledger_seen", "trustline_count", "first_seen_at"):
        assert col not in W._UPSERT_COLS, col


def test_apply_plan_sql_never_updates_the_protected_columns():
    cur = _FakeCur()
    W.apply_plan(cur, {"added": {"rA": _row("rA")}, "changed": {}})
    sql = " ".join(cur.sql)
    update = sql.split("DO UPDATE", 1)[1]
    for col in ("first_ledger_seen", "trustline_count", "first_seen_at"):
        assert col not in update, f"{col} must not be in the DO UPDATE list"


def test_first_seen_at_is_written_on_insert():
    cur = _FakeCur()
    W.apply_plan(cur, {"added": {"rA": _row("rA")}, "changed": {}})
    sql = " ".join(cur.sql)
    insert = sql.split("ON CONFLICT", 1)[0]
    assert "first_seen_at" in insert, "insert must set first_seen_at"


# ── a failed lookup must not look like absent data ─────────────────

def test_an_unresolved_issuer_is_not_written_at_all():
    """An RPC failure must leave the existing row alone. Writing a blank row
    would turn 'the node did not answer' into 'this issuer has no domain'."""
    plan = W.plan_changes(["rA"], {"rA": {"domain": "x.com"}}, {})
    assert plan["unresolved"] == ["rA"]
    assert plan["added"] == {} and plan["changed"] == {}
    assert W.plan_to_rows(plan) == []


def test_two_way_proof_is_carried_forward_not_blanked():
    """Phase 1 is node-only and a two-way proof needs the domain's TOML, so
    re-deriving it is impossible here. Overwriting with 'unchecked' would
    destroy 10,663 existing verifications."""
    existing = {"rA": {"domain_two_way_proof": "pass",
                       "first_ledger_seen": 123, "trustline_count": 7}}
    fetched = {"rA": _row("rA", domain="new.com")}
    plan = W.plan_changes(["rA"], existing, fetched)
    row = plan["changed"]["rA"]
    assert row["domain_two_way_proof"] == "pass"
    assert row["first_ledger_seen"] == 123
    assert row["trustline_count"] == 7


def test_a_brand_new_issuer_gets_unchecked():
    plan = W.plan_changes(["rNew"], {}, {"rNew": _row("rNew")})
    assert plan["added"]["rNew"]["domain_two_way_proof"] == "unchecked"


# ── flag derivation ────────────────────────────────────────────────

# ── blackholed: all THREE conditions, each tested alone ─────────────
#
# Charlie's rule 2026-11-29: blackholed is true ONLY when DisableMaster is
# set AND RegularKey is ACCOUNT_ZERO or ACCOUNT_ONE AND there is NO
# SignerList. I originally had only the first two, and the missing third is
# the dangerous one: an account with a signer list is fully controllable, so
# publishing it as blackholed asserts a safety property that does not hold.
#
# blackholed feeds curator evidence. A false positive is worse than a NULL,
# because it tells a reader the issuer can never mint again.

ACCOUNT_ZERO = "rrrrrrrrrrrrrrrrrrrrrhoLvTp"
ACCOUNT_ONE = "rrrrrrrrrrrrrrrrrrrrBZbvji"


def test_the_sink_list_is_exactly_the_two_canonical_addresses():
    """Narrowed from a four-entry list I had guessed at. Treating an
    unfamiliar regular key as a sink is how a controllable issuer gets
    published as unable to mint."""
    assert W.BLACKHOLE_KEYS == {ACCOUNT_ZERO, ACCOUNT_ONE}


@pytest.mark.parametrize("sink", [ACCOUNT_ZERO, ACCOUNT_ONE])
def test_blackholed_true_when_all_three_conditions_hold(sink):
    assert W.derive_flags(W.LSF_DISABLE_MASTER, sink, False)["blackholed"] is True


@pytest.mark.parametrize("sink", [ACCOUNT_ZERO, ACCOUNT_ONE])
def test_a_signer_list_defeats_blackholed(sink):
    """THE condition I missed. The signers can still sign."""
    assert W.derive_flags(W.LSF_DISABLE_MASTER, sink, True)["blackholed"] is False


def test_a_live_regular_key_defeats_blackholed():
    """Master disabled but some other regular key -> that key signs."""
    assert W.derive_flags(
        W.LSF_DISABLE_MASTER, "rSomeLiveKey", False)["blackholed"] is False


def test_an_enabled_master_defeats_blackholed():
    """Sink regular key but the master key is still live."""
    assert W.derive_flags(0, ACCOUNT_ONE, False)["blackholed"] is False


# test_no_regular_key_at_all_is_not_blackholed was DELETED 2026-11-29.
#
# It asserted that DisableMaster + no RegularKey + no SignerList is NOT
# blackholed, on my reasoning that it was "a bricked account, but not the
# canonical blackhole shape". That reasoning was wrong: such an account has
# no valid signing path at all, so its supply genuinely cannot change.
#
# It only looked defensible because every real example I found was an AMM
# pool, which has exactly that shape BY DESIGN -- and for a pool the right
# answer is NULL (its LP supply changes on every deposit), not False. Once
# AMMID separates pools from ordinary accounts, the no-key case belongs on
# the True side. Covered now by test_account_rule_with_master_disabled in
# tests/test_issuer_kind_matrix.py.


def test_every_single_condition_alone_is_insufficient():
    """Exhaustive truth table for issuer_kind=account over the three inputs.

    Approved rule (Charlie, 2026-11-29): DisableMaster AND no SignerList AND
    (RegularKey in the two sinks OR absent). The absent-key case is the
    correction -- an account with the master disabled, no regular key and no
    signer list cannot be signed for by anyone.
    """
    sinks = (ACCOUNT_ZERO, ACCOUNT_ONE)
    for dm in (0, W.LSF_DISABLE_MASTER):
        for key in (None, "rLive", ACCOUNT_ZERO, ACCOUNT_ONE):
            for sl in (False, True):
                got = W.derive_flags(dm, key, sl)["blackholed"]
                want = bool(
                    dm and not sl and (key in sinks or key is None))
                assert got is want, (dm, key, sl, got, want)


def test_signer_list_is_known_before_blackholed_is_derived():
    """Ordering guard: fetch_issuer must query the SignerList BEFORE calling
    derive_flags, or blackholed is computed from incomplete information and
    silently defaults to the signer-list-absent case."""
    import inspect
    src = inspect.getsource(W.fetch_issuer)
    assert src.index("signer_list") < src.index("derive_flags"), (
        "derive_flags must be called AFTER the signer_list lookup")


def test_flag_bits_decode_independently():
    f = W.derive_flags(W.LSF_REQUIRE_AUTH | W.LSF_DEFAULT_RIPPLE, None)
    assert f["require_auth"] is True and f["default_ripple"] is True
    assert f["blackholed"] is False


def test_domain_hex_decodes_and_absence_is_none():
    assert W.hex_to_domain("6578616d706c652e636f6d") == "example.com"
    assert W.hex_to_domain(None) is None
    assert W.hex_to_domain("") is None


# ── cadence / shared code contract ─────────────────────────────────

def test_cadence_is_daily_not_a_five_minute_walker():
    """~10.7k issuers x 2 RPC calls is a tens-of-minutes job; a 5-minute
    cadence would overlap runs indefinitely."""
    assert W.WALKER_CADENCE_SECONDS == 86400


def test_roll_backup_is_reused_with_a_table_argument():
    """Shared, not copied. The dated hand-taken snapshots must stay
    unreachable from it."""
    import token_facts_writer as TFW
    cur = _FakeCur()
    TFW.roll_backup(cur, "issuer_facts")
    sql = " ".join(cur.sql)
    assert "issuer_facts_backup_prev" in sql
    assert "SELECT * FROM issuer_facts" in sql
    assert "20261128" not in sql


def test_roll_backup_refuses_an_unsafe_table_name():
    import token_facts_writer as TFW
    with pytest.raises(ValueError):
        TFW.roll_backup(_FakeCur(), "issuer_facts; DROP TABLE token_facts")


def test_rolling_backup_name_is_issuer_scoped():
    assert W.ROLLING_BACKUP_TABLE == "issuer_facts_backup_prev"


def test_issuer_set_comes_from_token_facts():
    """So a newly-seen issuer appears here on the next run instead of being
    invisible until someone notices."""
    cur = _FakeCur(rows=[("rA",), ("rB",)])
    assert W.read_issuer_set(cur) == ["rA", "rB"]
    assert "FROM token_facts" in cur.sql[0]


# ── helpers ────────────────────────────────────────────────────────

def _row(issuer, **over):
    r = {
        "issuer": issuer, "domain": "example.com", "account_flags": 0,
        "blackholed": False, "default_ripple": False, "transfer_rate": None,
        "require_auth": False, "has_signer_list": False, "regular_key": None,
        "observed_ledger_idx": 1,
    }
    r.update(over)
    return r


class _FakeCur:
    def __init__(self, rows=None):
        self.sql = []
        self._rows = rows or []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(str(sql).split()))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return (len(self._rows),)

    def copy(self, stmt):
        self.sql.append(" ".join(str(stmt).split()))
        return _FakeCopy()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeCopy:
    def write_row(self, r):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
