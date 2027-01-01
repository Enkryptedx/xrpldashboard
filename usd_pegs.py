"""Single source of truth for USD stablecoin pegs, keyed by ISSUER.

Deliberately dependency-free: both `rank_amms.py` (the TVL walker) and
`amm_scan_pools.py` (Mac-side CLI + KNOWN_TOKENS provider, imported by
`app.py`) import this, so it must stay importable from the web app without
dragging a walker's dependency graph along.

This module exists because of a 2027-01-01 finding. Both modules previously
decided "is this token worth $1.00?" from the token's own self-declared
`category` string:

    USD_PEGGED_CATEGORIES = {"stablecoin", "fiat"}   # rank_amms
    USD_PEGGED_CATEGORIES = {"stablecoin"}           # amm_scan_pools
    usd_peg = 1.00 if category in USD_PEGGED_CATEGORIES else None

That test pegged NOTHING real -- zero pools were ever tvl_status="exact" --
because actual RLUSD is categorised "stablecoin_regulated" and actual USDC
is "unlabeled". Meanwhile `/pools` told readers that USD-pegged pairs were
priced exactly.

The trap: the ONLY entry in token_names.json claiming category "stablecoin"
is NRLUSD, an MPT carrying
`suppressed: impersonation_risk_pending_review` because its name imitates
RLUSD. So the obvious one-line repair -- widening the category set -- would
have handed a $1.00 peg to a known impersonator and inflated its pool
straight into the public TVL rankings, while leaving both real stablecoins
unpegged.

Category is attacker-controlled metadata: a token declares its own. Issuer
identity is not. So pegs are keyed on the (currency_hex, issuer) pair and
nothing else. Adding an entry here is a trust decision -- require
first-party attestation in the issuer's own well-known TOML, and record the
URL next to it.
"""

USD_PEG_ISSUERS = {
    # RLUSD -- Ripple's USD stablecoin, backed 1:1 and audited monthly.
    # Attested: https://ripple.com/.well-known/xrp-ledger.toml
    ("524C555344000000000000000000000000000000",
     "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"): {"peg_usd": 1.00, "display": "RLUSD"},

    # USDC -- Circle's USD stablecoin on XRPL mainnet.
    # Attested: https://circle.com/.well-known/xrp-ledger.toml
    ("5553444300000000000000000000000000000000",
     "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE"): {"peg_usd": 1.00, "display": "USDC"},
}


def peg_for(currency_hex, issuer):
    """Return the USD peg for an (currency_hex, issuer) pair, or None.

    None means "we do not price this token's side" -- never "assume 1.00".
    """
    spec = USD_PEG_ISSUERS.get((currency_hex, issuer))
    return spec["peg_usd"] if spec else None
