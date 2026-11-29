"""One classifier and one blackholed rule, shared by /wallet and issuer_facts.

WHY THIS MODULE EXISTS. Two code paths were deciding "is this account
blackholed" from the same AccountRoot and could disagree:

    wallet_data.py   _master_disabled and not _regular_key
    issuer_facts     DisableMaster AND no SignerList
                     AND (RegularKey in sinks OR absent)

A master-disabled account WITH a SignerList therefore read blackholed on the
public /wallet page and False in issuer_facts. The signer list is the whole
point: those signers can still sign, so the account is fully controllable and
"supply is frozen" is false.

(For the record, the thing I first claimed was wrong: /wallet never labelled
AMM pools "Blackholed Account" -- its greeting tests AMMID first. The actual
defects were the unguarded badge row and this rule mismatch.)

PROTOCOL ACCOUNTS ARE NOT BLACKHOLED. An AMM pool is created by the ledger
with the master key disabled and no keys BY DESIGN, which looks identical to
a maximally locked account. But `blackholed` means "supply cannot change",
and an LP token's supply changes on every deposit and withdrawal. So the
verdict is None -- not False, which would read as "this can mint more" and is
technically true but makes the field meaningless. Same for vaults and any
future pseudo-account type.

Evidence: all 255 issuer_facts rows that the 2026-09-06 load marked
blackholed=TRUE were AMM pools. Every one.
"""
from __future__ import annotations

KIND_ACCOUNT = "account"
KIND_AMM_POOL = "amm_pool"
KIND_VAULT = "vault"
KIND_OTHER_PROTOCOL = "other_protocol"

# Kinds the ledger controls. `blackholed` is never evaluated for these, and
# no blackhole badge may render for them.
PROTOCOL_KINDS = frozenset({KIND_AMM_POOL, KIND_VAULT, KIND_OTHER_PROTOCOL})

LSF_DISABLE_MASTER = 0x00100000

# EXACTLY these two. A four-entry list I had guessed at included
# rrrrrrrrrrrrrrrrrNAMEtxvNvQ and rrrrrrrrrrrrrrrrrrrn5RM1rHd, which are not
# canonical black-hole keys -- treating an unfamiliar regular key as a sink
# is how a CONTROLLABLE issuer gets published as unable to mint.
ACCOUNT_ZERO = "rrrrrrrrrrrrrrrrrrrrrhoLvTp"
ACCOUNT_ONE = "rrrrrrrrrrrrrrrrrrrrBZbvji"
BLACKHOLE_KEYS = frozenset({ACCOUNT_ZERO, ACCOUNT_ONE})

# Marker field -> kind. Explicit rather than inferred so a NEW pseudo-account
# type fails loudly as `account` in a test, instead of silently acquiring a
# blackholed verdict.
PSEUDO_ACCOUNT_MARKERS = (
    ("AMMID", KIND_AMM_POOL),
    ("VaultID", KIND_VAULT),
    # Named protocol objects with no dedicated badge of their own fall here.
    # Without at least one entry, KIND_OTHER_PROTOCOL became unreachable the
    # moment VaultID got its own kind -- a dead branch that the template and
    # the writer both still handle.
    ("XChainBridge", KIND_OTHER_PROTOCOL),
    ("BridgeID", KIND_OTHER_PROTOCOL),
)


def classify(account_data: dict | None) -> str:
    """account | amm_pool | vault | other_protocol, from the AccountRoot."""
    ad = account_data or {}
    for field, kind in PSEUDO_ACCOUNT_MARKERS:
        if field in ad:
            return kind
    return KIND_ACCOUNT


def is_protocol_account(kind: str) -> bool:
    return kind in PROTOCOL_KINDS


def has_signer_list(account_info_result: dict | None) -> bool:
    """True if the account carries a SignerList.

    Reads BOTH response shapes: API v2 nests signer_lists inside
    account_data, v1 puts it beside it. Reading only one would turn "has a
    signer list" into "has none" on a server-version change -- and that
    flips blackholed to true, which is the dangerous direction.
    """
    r = account_info_result or {}
    ad = r.get("account_data") or {}
    return bool(ad.get("signer_lists") or r.get("signer_lists") or [])


def blackholed_verdict(account_data: dict | None,
                       signer_list_present: bool,
                       kind: str | None = None) -> bool | None:
    """True | False | None -- None means "does not apply to this kind".

    For issuer_kind == account:
        DisableMaster AND no SignerList
        AND (RegularKey in {ACCOUNT_ZERO, ACCOUNT_ONE} OR RegularKey absent)

    Each clause removes a way to sign: the master key, the signers, and a
    live regular key. If any signing path remains the account is not
    blackholed, and its supply is not frozen.
    """
    ad = account_data or {}
    if kind is None:
        kind = classify(ad)
    if is_protocol_account(kind):
        return None
    flags = int(ad.get("Flags") or 0)
    regular_key = ad.get("RegularKey") or None
    return bool(
        (flags & LSF_DISABLE_MASTER)
        and not signer_list_present
        and (regular_key in BLACKHOLE_KEYS or regular_key is None)
    )


def blackholed_via_sink_key(account_data: dict | None,
                            signer_list_present: bool,
                            kind: str | None = None) -> bool:
    """Blackholed AND the regular key is an explicit sink.

    Distinguished only so /wallet can name the mechanism in its existing
    badge. Measured on the first real apply: of 8,068 accounts that became
    blackholed, 6,468 used ACCOUNT_ONE and 1,600 ACCOUNT_ZERO -- and ZERO
    had an absent regular key, so this is the case that actually occurs.
    """
    if blackholed_verdict(account_data, signer_list_present, kind) is not True:
        return False
    return ((account_data or {}).get("RegularKey") or None) in BLACKHOLE_KEYS
