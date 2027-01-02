# Anchor history

On-ledger anchor transaction log. Each row is a Type A (fresh) or Type B
(correction) anchor per `ONLEDGER_ANCHOR_SPEC.md v1`. Verification: decode
MemoData from hex and compare chain_root to `/.well-known/snapshots/chain.json`
`root_history[<date>]` (or `current_root` for the latest date).

---

## Anchor #1 — 2026-08-07

| Field | Value |
|-------|-------|
| Type | A (genesis) |
| Tx hash | `01D0BB9D230955F43DB35703E2EB7F5DFA43CEB69CCBBF57FBC8F17407E50DF8` |
| Ledger | 106140698 |
| Close time | 2026-08-07 21:49:32 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP |
| Day of week | Friday (verified from ledger close_time — chain is authoritative) |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-08-07\|c73d65ae5927243b86ee9ddbfd02b967451dc75a6b4678a5a05dadc9dbfdf86a` |
| Verified | Genesis fixture — verifier must pass this tx |

---

## Anchor #2 — 2026-08-14

| Field | Value |
|-------|-------|
| Type | A (weekly) |
| Tx hash | `73951F479EDE071067FEA423FD2E67D8268470C8A3530B91AEA9826B469DC003` |
| Ledger | 106290824 |
| Close time | 2026-08-14 15:14:20 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-08-14\|c92c377855cbaebbbaa0d034546f3c36975c86a2c03b84a9b881afc1271e7237` |
| chain_root verified | `c92c377855cbaebbbaa0d034546f3c36975c86a2c03b84a9b881afc1271e7237` matches live chain.json `current_root` at time of stamp |
| Day of week | Friday (verified from ledger close_time — same day-of-week as anchor #1, exactly 7 days later) |
| On-ledger result | `tesSUCCESS` |
| Notes | Stamped day-of 2026-08-14 (Friday, weekly cadence). Session included 8/8 fault-injection drill pass + anchor canary L1.5 install + Glama/Anthropic MCP directory submissions. Second power outage this week preceded the stamp (17h 38min gap 2026-08-13→14); chain.json leaf for 2026-08-14 confirmed fresh before stamping. |

### Pre-cadence verification

Before beginning the weekly cadence, we ran an external adversarial audit (zero false-data findings; anchor #1 independently verified from the raw ledger) and a fault-injection drill (8/8 alarms caught; one latent blind spot found and fixed during the drill itself). This anchor commits the audited chain.

---

## Anchor #3 — 2026-08-21

| Field | Value |
|-------|-------|
| Type | A (weekly) |
| Tx hash | `35E101A926867A96965BFA7705EA1045792BAC44F2EEEACA928D21892BAF5C45` |
| Ledger | 106451826 |
| Close time | 2026-08-21 19:50:01 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138933 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-08-21\|14a8e28420c37dadd952a57d3487034bd29b6522af1765253019ba5c17e0016f` |
| chain_root verified | `14a8e28420c37dadd952a57d3487034bd29b6522af1765253019ba5c17e0016f` matches `/.well-known/snapshots/chain.json` `root_history[2026-08-21]` (verified 2026-08-22 12:31 UTC via s1.ripple.com + Render-direct fetch) |
| Day of week | Friday (verified from ledger close_time — third consecutive Friday cadence, 7d after #2) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | Signed Fri 2026-08-21 15:50 EDT in prior session; recorded to git Sat AM (recording lag, no on-chain gap). Sequence continuity confirmed 106138931 (#1) → 106138932 (#2) → 106138933 (#3), monotonic. Genesis fixture (#1) intact. Week bracketed by the 2026-08-19 flap-storm (Neon `statement_timeout` fix landed Tue; 7-day stability clock reset to Day 0 and restarted 2026-08-20) and the Phase 2 memory-aware cache primitive PR #1 (`919f416`) shipping guard-only Sat 07:31 EDT. |

---

## Anchor #5 — 2026-09-04

| Field | Value |
|-------|-------|
| Type | A (weekly) |
| Tx hash | `BB72E91012DA3B05C060FAD64DD405DC09A8BAB3EC1A079AFD82367D65A3B44B` |
| Ledger | 106764148 |
| Close time | 2026-09-04 21:17:30 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138935 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-09-04\|8e259732deab4050bab0c2af4a6e184949627670c3109fccbe049007d162abbb` |
| chain_root verified | `8e259732deab4050bab0c2af4a6e184949627670c3109fccbe049007d162abbb` matches live `/.well-known/snapshots/chain.json` `current_root` at time of stamp (validated from our own node, not public s1 — first anchor whose validation lookup was end-to-end sovereign) |
| Day of week | Friday (verified from ledger close_time — fifth consecutive Friday cadence, 7d after #4) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | **First 7-metric anchor** (Option A landed 2026-09-03: `rlusd_eth_supply` and `rlusd_total_supply` dropped from the anchored set — Ethereum data is public-RPC-sourced and can't meet the "originated from our own node" covenant; both still appear on `/rlusd` under a labeled sovereignty-note per `docs/methodology.html#anchored-metric-set`). The 10-metric leaf breakdown = 7 data metrics + 3 v4 meta metrics. `walker_health_summary` at stamp time = `{green=41, stale=1, dead=0}` — captures the post-cleanup state after this morning's cadence-declaration fixes on `rank_amms`/`mcp_*`/`nft_activity_backfill` walkers. **A double-run chain-link defect in the 09-04 snapshot was found by the L2 inspector pre-stamp and corrected before this stamp.** Root cause: `sign_snapshot` computed `previous_root` from `chain["current_root"]` before `append_or_replace_leaf`, so a same-date re-run stored `previous_root` pointing at the first-attempt's chain_root (overwritten and unreachable) instead of the prior day's. Six historical files carry the same defect (05-14/15/16, 06-14, 08-12, 08-30) and are already anchored via #1-4; documented in `docs/CHAIN_LINK_DEFECT_HISTORICAL_2026-09-04.md`. Fix landed in commit `60e9925` — `sign_snapshot` now computes `previous_root = merkle_root(all_leaves[:leaf_index])` after replace, `verify_envelope` gains a fifth `chain_link OK` check, `append_or_replace_leaf` prints a loud stderr on replace so future double-runs are never silent, and a regression test reproduces the scenario end-to-end. `docs/ONLEDGER_ANCHOR_SPEC.md` gains a standing pre-stamp checklist (5-OKs local `--verify` · L2 green · published==local · no `kickstart -k` on `signed_snapshot`). Sequence continuity confirmed 106138931 (#1) → 106138932 (#2) → 106138933 (#3) → 106138934 (#4) → 106138935 (#5), monotonic. Genesis fixture (#1) intact. |

---

## Anchor #4 — 2026-08-28

| Field | Value |
|-------|-------|
| Type | A (weekly) |
| Tx hash | `CC5F770EB2C6CAF798EB83ACCE67909A00EE8ED2CB66B0BA665CA96C860794FA` |
| Ledger | 106607271 |
| Close time | 2026-08-28 20:18:10 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138934 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-08-28\|8548493f82cfb208515c00601570e82f9f796b3239680c1448ac49484fe194dc` |
| chain_root verified | `8548493f82cfb208515c00601570e82f9f796b3239680c1448ac49484fe194dc` matches live `/.well-known/snapshots/chain.json` `current_root` at time of stamp (independently confirmed by anchor canary v3.0 via full-history witness `s2-clio.ripple.com:51234` — Shape C ledger-derived verify, no local registry file) |
| Day of week | Friday (verified from ledger close_time — fourth consecutive Friday cadence, 7d after #3) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | **Today's anchor seals the day the Quadfecta audit machine-bug repair list hit ZERO** — six Batch 3 kills live-verified this morning (walker_health/scope, cold-crawler triage, /docs scraper visibility, /analytics cache posture, +2) on top of the week's ten, the most-repaired most-honest day the site's had. First ceremony under the **Shape C close ritual**: `docs/anchor_registry.json` deleted + `anchor_registry_append.py` archived (commit `4ff8080`); the canary reads Clio `account_tx` directly and reports fresh — its ceremony debut as the watching eye that closes the loop (not just a tripwire). `--dry-run --force-heartbeat` verified 4 anchors discovered, latest root matched, no alerts fired: **"The chain IS the registry. The one check no thief can silence is alive."** Sequence continuity confirmed 106138931 (#1) → 106138932 (#2) → 106138933 (#3) → 106138934 (#4), monotonic. Genesis fixture (#1) intact. Small observability item filed post-ceremony: canary has no `--print-view` for silent-on-green dry-runs, `--force-heartbeat` used as workaround this cycle. |

---

## Anchor #6 — 2026-09-11

| Field | Value |
|-------|-------|
| Type | A (weekly) |
| Tx hash | `54C2D7569598277DF39F9EB8B2137AE8546971A57C3894E9628753E9E89BB6C7` |
| Ledger | 106922141 |
| Close time | 2026-09-11 22:54:10 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138936 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-09-11\|cd0545a4685cdf8a7cab2f3507aef7bc043ba7f28e79ff85f6b4044a88c47c75` |
| chain_root verified | `cd0545a4685cdf8a7cab2f3507aef7bc043ba7f28e79ff85f6b4044a88c47c75` matches live `/.well-known/snapshots/chain.json` `current_root` at time of stamp (validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, and the MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle). |
| Day of week | Friday (verified from ledger close_time — sixth consecutive Friday cadence, 7d after #5) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | **First anchor stamped under the Tier 0 `pre_stamp_git_clean_is_a_gate` rule.** Ceremony was held mid-flow: point 9 of the 9-point pre-flight returned 4 modified + 6 untracked paths in `~/xrpl_test` (walker output, one un-committed intended edit to `db.py`'s `BOT_UA_PATTERNS` from 09-09 evening, one one-shot in `scripts/`, and true scratch). An anchor signs a fully known state, so every path got a WALKER OUTPUT / INTENDED CODE / STRAY disposition before the ceremony resumed. Walker output added to `.gitignore` (`docs/SITE_TOTALS.json` via `git rm --cached`, `launchd_logs/`, `tmp/`); intended edits committed (`db.py` self-canary UA classifier fix, `token_names.json` walker-curated MPT metadata, `scripts/clear_gatehub_collision_flags.py` one-shot); scratch moved to `~/xrpl_test_private_triage/tmp_2026-09-11/`. Commit `e893044` also closed a genuine serving gap: `signed_registry_snapshots/2026-09-{08,09,10,11}.json` were disk-served by `well_known_signed_registry` (no PG fallback) but never committed after 09-08 — Render was returning 404 for those three dates until this commit landed. Full nine-point pre-flight re-ran clean before the stamp: verify 2026-09-11 5-of-5 OKs, one leaf per date 09-05→09-11, published==local, own node full (`state=full·validated_seq=106,921,567·peers=10`), anchor sequence 106138936 monotonic (`106138931(#1)→106138932(#2)→106138933(#3)→106138934(#4)→106138935(#5)→106138936(#6)`), 0 `walker_node_fallback` events since the `af09750` `/health`-always-200 deploy, git clean at 0 uncommitted paths. Adjacent housekeeping filed the same session: (a) BetterStack Uptime configured with two monitors (`/api/heartbeat-age` upgraded from `Immediate start` to 5-min Confirmation = 2-consecutive-fails semantic; new `/healthz` monitor added at 3-min interval + 5-min Confirmation, e-mail-only) with `xrpl_test_private_infra/DEPLOY.md` Phase 6 re-written to reflect the current setup — replaces the stale UptimeRobot plan that was never wired; (b) database credentials rotated and a read-only role introduced for analytics queries, with the restriction proven by a refused write; (c) GateHub canonical-issuer whitelist added to `ticker_canonical_issuers.json` (32 addresses × 17 tickers, cited from `gatehub.net/legal/xrpl-addresses`) — flipped 5 stale collision-flagged rows (all cold wallets) off the curator queue via a one-shot walker wrapper (`scripts/clear_gatehub_collision_flags.py`). Post-freeze work filed: PG-first read pattern for `well_known_signed_registry` so Render stops depending on deploy-host git commits, plus the `signed_snapshot` debounce for RunAtLoad double-fire, plus backup consolidation to drop the redundant 04:15 EDT `offline_mirror_neon_dump` pull-back. |

---

## Chain gap — 2026-07-15 (launchd session restart; recorded 2026-09-26)

No leaf exists for 2026-07-15. Reconstructed 2026-09-26 from `signed_snapshots.written_at`, `launchd_logs/signed_snapshot.out.log`, and the 2026-07-15 launchd incident record — the walker itself logged no error:

- The signing job ran on a `StartInterval` cadence at the time: write times drift by ~3 s/day from 08:25:49 ET (2026-07-01) to 08:26:27 ET (2026-07-14). A calendar job would not drift.
- No run fired on the morning of 2026-07-15. The out log goes straight from `date=2026-07-14 … leaf_index=61/62` to `date=2026-07-16 … leaf_index=62/63`; the err log is clean.
- A new drift series starts at **20:13:01 ET on 2026-07-15** (then 20:13:04, 20:13:08, 20:13:12 on the following days): the job was re-bootstrapped at that moment. Its first run landed after 00:00 UTC, so `snapshot_date_utc` became 2026-07-16.
- Same day as the recorded launchd incident in which the NFT walkers were found silent because their plists lived only in `~/xrpl_test/launchd/` and a session logout/reboot after 19:40 ET on 2026-07-14 unloaded them; the signing job most plausibly went down with them and came back during that repair. No commit touched `signed_snapshot.py` between 2026-07-10 and 2026-07-20.
- **Chain intact:** the 2026-07-16 leaf's `previous_root` = `c4181f5f73d1facd…` = 2026-07-14's `chain_root` (leaf 61 → leaf 62). No fabricated intermediate leaf; the gap is the record. Never sign past dates.

## Chain gap — 2026-09-16 → 2026-09-18 (deploy-host power outage)

Signed_snapshot walker offline **Tue 2026-09-15 ~11:15 AM ET → Sat 2026-09-19 ~11:20 AM ET** (~96 hours; the deploy host lost power). No leaves were signed for 2026-09-16, 2026-09-17, or 2026-09-18. Signing resumed on Sat 2026-09-19; that day's leaf `previous_root` = `0f13f9e1a51dd941d50303c1b286b6513921066010cb0ed8574790488c4e930d` = 2026-09-15's `chain_root`, bridging the four-day gap directly with no fabricated intermediate leaves. Verification runs clean: `signed_snapshot.py --verify 2026-09-19` returns `signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`.

**Anchor #7 delayed one day** — the Friday 2026-09-18 ceremony was skipped because no fresh chain_root existed to anchor. It happened Sat 2026-09-19 at 20:13:51 UTC (ledger 107098884, tx hash `A59DE2FAFD517EEFC4C2B85381773A108C2E75FA50290460326F172A76702A5C`) — recorded here as delayed with the outage as the on-record reason. Sequence 106138937 on the anchor account, chain_root of the 2026-09-19 leaf. Rule in force from 2026-09-19: **workers offline Sep 15–19 (power outage). The gap IS the record. Past dates are never signed.**

---

## Anchor #7 — 2026-09-19 (delayed one day; deploy-host power outage)

| Field | Value |
|-------|-------|
| Type | A (weekly, **delayed one day** — Fri 2026-09-18 skipped, held Sat 2026-09-19) |
| Tx hash | `A59DE2FAFD517EEFC4C2B85381773A108C2E75FA50290460326F172A76702A5C` |
| Ledger | 107098884 |
| Close time | 2026-09-19 20:13:51 UTC |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138937 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-09-19\|b202095ae84d2456e29444f92736b38fb93eee18b8380f449c796b3e3d2e93ab` |
| chain_root verified | `b202095ae84d2456e29444f92736b38fb93eee18b8380f449c796b3e3d2e93ab` matches live `/.well-known/snapshots/chain.json` `current_root` at time of stamp; today's leaf `previous_root` = `0f13f9e1a51dd941d50303c1b286b6513921066010cb0ed8574790488c4e930d` = 2026-09-15's `chain_root`, bridging the four-day outage gap with zero fabricated intermediate leaves. Validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107098884`, `Sequence=106138937`; MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle. |
| Day of week | Saturday (verified from ledger close_time — cadence break: first non-Friday anchor, driven by the outage) |
| On-ledger result (⍐7) | `tesSUCCESS`, `validated=true` |
| Notes | **First anchor stamped after a chain gap; first anchor whose sealed leaf was later restored from backup.** Signing walker was offline Tue 2026-09-15 ~11:15 AM ET → Sat 2026-09-19 ~11:20 AM ET (~96 hours; the deploy host lost AC power). Anchor #7 was originally scheduled for Fri 2026-09-18 and was skipped because no fresh chain_root existed to anchor — rule in force from 2026-09-19: **past dates are never signed; the gap IS the record**. **Post-stamp incident (2026-09-19 17:28 ET):** the same-day pull-plug test that validated `autorestart=1` triggered `RunAtLoad=true` on `signed_snapshot`'s plist post-boot; the walker recomputed the 09-19 leaf with fresh post-boot walker/registry/editorial inputs and produced `chain_root=4d8c2c9a6bec9484ae6fbef983511555fd54c37b9dfc52cc73e38505d88ffe53`, silently orphaning anchor #7's on-ledger `b202095a...` claim. Recovered by restoring `signed_snapshots/2026-09-19.json` from the 11:27 offline mirror backup, rebuilding `chain.json` (`current_root`, `leaves[-1]`, `root_history[-1]` all set to `b202095a...` with `leaf_hash=4bd01371f0b5b0fc84dc5f9c46d498a3771c65045dfa0b7c76e99de2d49114a3`), re-writing the envelope + chain head to Postgres via `db.write_signed_snapshot`, and flushing Render's 300 s TTL. `signed_registry_snapshots/2026-09-19.json` was double-signed the same way and restored from the same offline mirror (canonical_hash matches the git-committed `a9f819b` version). Post-recovery proofs (2026-09-19 18:2x ET): `signed_snapshot.py --verify 2026-09-19` returns 5-of-5 OKs; anchor #7 memo `chain_root` = `chain.json.current_root` = `b202095a...`; Render `/.well-known/snapshots/chain.json` matches disk. Tier 0 debounce landed in the same session (commit `16360af`): `signed_snapshot.py` and `signed_registry_snapshot.py` refuse to write a leaf for a date that already has one unless `--force`; skip path exits 0 without touching walker_health. The post-anchor-#6 debounce work-item that was filed and never landed cost an hour today. See the `Chain gap — 2026-09-16 → 2026-09-18` section above and `~/xrpl_test_private_triage/MAC_OUTAGE_2026-09-15.md`. Recovery completed today: 5 daily walkers kicked back to green, tunnel, sig-service and offline-mirror TCC survived, `nft_activity_summary` plist restored to `~/Library/LaunchAgents/` (had never been install-copied and did not survive cold boot — `PRE_MACOS_UPDATE_2026-09-12.md` §1 corrected 52→53 expected loaded), meta-watcher backlog left to self-clear (wrapper-stamp legacy pattern filed for post-anchor systematic normalization). Full nine-point pre-flight re-ran clean before the stamp: verify 2026-09-19 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); leaves 09-12/13/14/15/19 present, 09-16/17/18 correctly missing per outage; published==local (Render `current_root` == disk); own node full (`state=full · validated_seq=107,098,250 · peers=10 · complete_ledgers 107018362-107098250`); anchor sequence 106138937 monotonic (`106138931(#1)→106138932(#2)→106138933(#3)→106138934(#4)→106138935(#5)→106138936(#6)→106138937(#7)`); anchor account balance 23.999933 XRP with OwnerCount=0; sig-service state=running (PID 1256); git clean at 0 uncommitted paths after four dispositions (walker diff on `token_names.json` reverted to preserve Render name lookups; scratch `REGULATION_HARD_TRIGGER_2026-09-14.txt` moved to `~/xrpl_test_private_triage/tmp_2026-09-19/`; `docs/scope/LOCAL_LLM_2026-09-13.md` committed as `011fd7c`; `signed_registry_snapshots/2026-09-15.json` committed as `f61e4d6` per the standing daily-registry carve-out — pre-outage signed 2026-09-15T02:15:04Z, missed push window when the deploy host lost power). Sequence-continuity proof relies on Clio + our own node returning the same `ledger_index` / `Sequence` / `TxnResult` — chain of custody preserved end-to-end with no public-s1/s2 or external oracle in the verification path. |

---

## Anchor #8 — 2026-09-25 (back on Friday cadence)

| Field | Value |
|-------|-------|
| Type | A (weekly, **Friday** — cadence restored after #7's one-off Saturday outage exception) |
| Tx hash | `3CA7C4E34274C5C742FF0DA924B6DC3EC6C6FC0BC7983494A53C72BFF5130619` |
| Ledger | 107233208 |
| Close time | 2026-09-25 20:13:11 UTC (16:13 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138938 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-09-25\|34be89f4c274f1438709c416367517df455f53da7d16f00511951db740f5186d` |
| chain_root verified | `34be89f4c274f1438709c416367517df455f53da7d16f00511951db740f5186d` matches live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (both `34be89f4…`, pre-flight point 3+4 MATCH). Validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107233208`, `Sequence=106138938`; MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle. |
| Day of week | Friday (verified from ledger close_time — **cadence restored**; #7 was the one-off Saturday outage exception, not a schedule change) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | Routine Friday anchor — first clean weekly ceremony since the Sep-15–19 outage saga. Full pre-flight GREEN on all gates: verify 2026-09-25 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-09-25.json` MATCH; local `chain.json` `current_root` == published `current_root` == `34be89f4…` (the earlier pre-flight `?` was a wrong path — local chain lives at `signed_snapshots/chain.json`, resolved before stamp); own node full (`state=full · validated_seq=107,231,924`); anchor sequence 106138938 monotonic (`106138931(#1)→106138932(#2)→106138933(#3)→106138934(#4)→106138935(#5)→106138936(#6)→106138937(#7)→106138938(#8)`); anchor account balance 23.99992 XRP with OwnerCount=0 pre-stamp (23.999907 post-stamp); git clean at 0 uncommitted paths after four dispositions (commit `712dba6`: `token_names.json` walker-curated MPT metadata committed — TRACKED, standing pattern; `signed_registry_snapshots/2026-09-{22,23,24,25}.json` daily-registry carve-out committed; `signed_verified_tokens_latest.json` + `static/coin_emblems/` walker output gitignored). Session context: same day as the /amendments BatchV1_1 majority-reset verification + flag-ledger presentation fix (commits `8b54cf2`, `395d0f0`) and the walker_health `run_in_progress != ok=false` tri-state fix (`2ddbe0c`). Sequence-continuity proof relies on our own node returning `validated=true`/`Sequence=106138938`/`tesSUCCESS` — chain of custody preserved end-to-end with no public s1/s2 or external oracle in the verification path. |

---

## Anchor #9 — 2026-10-04 (late; Friday Oct 2 cadence missed)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — **late one-off**: the Fri 2026-10-02 stamp was missed and caught by the staleness alarm at 195.9h/192h; stamped Sat night ET = Sun 2026-10-04 08:29 UTC. Not a schedule change; next returns to Friday.) |
| Tx hash | `D5C515F164AC3E41337206CB4A0A35A3703962C870CAD003E097ED7F9BF8732E` |
| Ledger | 107423070 |
| Close time | 2026-10-04 08:29:21 UTC (04:29 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138939 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-10-04\|d0acffad86597c744f79e38e433f42e2389073fb38b67a26c3ba7aa70f8f79d7` |
| chain_root verified | `d0acffad86597c744f79e38e433f42e2389073fb38b67a26c3ba7aa70f8f79d7` matches live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight points 3+4 MATCH). Validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107423070`, `Sequence=106138939`; MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle. |
| Day of week | Sunday (verified from ledger close_time — **late exception**, not a cadence change; #10 returns to Friday) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | **Late anchor.** Friday 2026-10-02's weekly stamp was missed; caught by the staleness alarm (last anchor #8 Fri 2026-09-25, flagged at 195.9h vs the 192h threshold). Stamped the following Saturday night ET (Sun 08:29 UTC). Full pre-flight GREEN on all gates, re-run on CURRENT data after a fresh daily leaf landed overnight (the 2026-10-03 values prepared the prior evening were correctly discarded — never stamp a stale root): verify 2026-10-04 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-10-04.json` JSON-canonical MATCH (only a served trailing-newline byte diff); local `chain.json` `current_root` == published `chain_root` == `d0acffad…`; own node full (`state=full`); anchor sequence 106138939 monotonic (`…→106138938(#8)→106138939(#9)`); anchor account balance 23.999907 XRP; git clean at 0 uncommitted paths after dispositions across two hygiene commits (`f19f26e`: walker-curated `token_names.json` + `scripts/standing_orders_daily_report.py` report item 8 (own-node disk line) + `signed_registry_snapshots/2026-09-26..2026-10-03.json` daily carve-out committed, `analytics_reports/`+`nav_screenshots_archive/` local output gitignored; `93df847`: `signed_registry_snapshots/2026-10-04.json` daily carve-out). **Root-cause note on the miss (report-only, no change made):** our own node's `xrpld-anchor-canary.service` ran cleanly every day incl. Fri 2026-10-02 but is a divergence canary (published-anchor-vs-chain cross-check), NOT a cadence reminder — it has no "a stamp is due/overdue" code path, and no anchor-reminder job exists in OpenClaw automations or launchd. The staleness alarm is after-the-fact (fires only once past 192h), so by the time it tripped Friday was already missed. A proactive Friday pre-stamp reminder was not built at the time (added later). Sequence-continuity + validation proof from our own node only — chain of custody preserved, no public s1/s2 or external oracle in the verify path. |

---

## Anchor #10 — 2026-10-09 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday; back on schedule after #9's late Sunday stamp) |
| Tx hash | `182B25FE918D0FCD9DC229616B0E1A6038C2991BAD17A240C265C164756B2561` |
| Ledger | 107548122 |
| Close time | 2026-10-09 22:26:20 UTC (18:26 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138940 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-10-09\|f57a75cc930e95853d92a7af00bc88811dc0ee71419308e894e0bd9fdcdf3b65` |
| chain_root verified | `f57a75cc930e95853d92a7af00bc88811dc0ee71419308e894e0bd9fdcdf3b65` matches live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107548122`, `Sequence=106138940`; MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle. |
| Day of week | Friday (verified from ledger close_time — on cadence) |
| On-ledger result | `tesSUCCESS`, `validated=true` |
| Notes | **Routine Friday anchor — cadence restored** after #9's late Sunday stamp. Full pre-flight GREEN on all five gates, re-run on CURRENT data immediately before the stamp: verify 2026-10-09 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-10-09.json` JSON-canonical MATCH (only the served trailing-newline byte diff, 9062 vs 9063); local `chain.json` `current_root` == published `current_root` == `f57a75cc…`; own node full (`state=full`, validated_seq 107,547,807, 12 peers, build 3.4.1); anchor sequence 106138940 monotonic (`…→106138939(#9)→106138940(#10)`); anchor account balance 23.999894 XRP with OwnerCount=0 pre-stamp. **Process change — the git-clean gate was cleared by PR, not a direct commit to `main`.** Anchors #8 and #9 committed the daily-registry carve-out straight to `main`; #10 routed it through branch `anchor10-registry-snapshots-2026-10-09` (merged as `50507a1`), with the five leaves `signed_registry_snapshots/2026-10-05..09.json` copied byte-identical from the live checkout and verified by SHA-256 both before the push and again against the merged `main` before the local untracked copies were removed. **Checkout drift caught at the gate:** the live checkout was 17 commits behind `origin/main` (three amendments PRs merged earlier the same day) and was fast-forwarded before the gates were re-run, so this anchor signs a tree identical to `origin/main` at `50507a1`. **Xaman display note:** Xaman showed `Available: 22.999894` against the ledger's 23.999894 — the 1 XRP base reserve is excluded from spendable balance, not a discrepancy. Verification and sequence-continuity proof came from our own node only — chain of custody preserved end-to-end, no public s1/s2 or external oracle in the verify path. |

---

## Anchor #11 — 2026-10-16 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `92B26D2EA273E845B59C5DFF35A14A6B06455875506A49ADB51E7BE3B2F46130` |
| Ledger | 107701855 |
| Close time | 2026-10-16 19:57:50 UTC (15:57 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 0.000001 XRP (1 drop) |
| Fee | 12 drops |
| Sequence | 106138941 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-10-16\|6cef46c11e391ba3e87aec6da2e6563477ac3db5e6ef8e51d97b7d46470f895a` |
| chain_root verified | `6cef46c11e391ba3e87aec6da2e6563477ac3db5e6ef8e51d97b7d46470f895a` matches live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `rippled tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107701855`, `Sequence=106138941`; MemoData hex decoded byte-for-byte to the third-segment root; no public s1/s2, no external oracle. |
| Notes | Routine on-time Friday anchor. Full pre-flight GREEN on all five gates, re-run after the hygiene merge against the then-current leaf: verify 2026-10-16 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-10-16.json` canonical-JSON IDENTICAL (9161 vs 9160 bytes — the served trailing newline only); local `chain.json` `current_root` == published == `6cef46c1…`; own node full; anchor sequence 106138941 monotonic (`…→106138939(#9)→106138940(#10)→106138941(#11)`); anchor account balance 23.999881 XRP; git clean at 0 uncommitted paths with the tree identical to `origin/main` (ahead/behind 0/0), both hosts at `ba350be`. Gate-5 dispositions went through PR `anchor-11-hygiene-2026-10-16`: `signed_registry_snapshots/2026-10-10..16.json` daily carve-out committed (7 files), `evernorth_daily_snapshot.json` gitignored as walker output, three `.bak` strays moved to private triage. **`token_names.json` deliberately NOT committed this ceremony:** its 128 pending lines are 14 MPT entries carrying no `verified_via`, and `TOKEN_NAMES.md` requires a first-party source before publication — the diff was preserved byte-identical in triage and the working copy reverted, so the anchor signs a tree matching what is actually deployed; curation pass pending. Two process notes: the first gate-3 probe hit `/.well-known/chain.json` (404, HTML error page parsed as an empty root) before being corrected to `/.well-known/snapshots/chain.json` — a parse-miss is a wrong path, not a mismatch; and the post-merge `git pull --ff-only` on the deploy host aborted with "untracked working tree files would be overwritten", resolved only because byte-identity check 2/2 against `git show origin/main:<path>` ran BEFORE the local untracked copies were deleted. Sequence-continuity and validation proof from our own node only — chain of custody preserved, no public s1/s2 or external oracle in the verify path. |

---

## Anchor #12 — 2026-10-23 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `53A9C22E1161E7DF5A40C0E171BB9D159AC6F6185B8EEEC1B9CB9798F016C0B8` |
| Ledger | 107858509 |
| Close time | 2026-10-23 22:37:20 UTC (18:37 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138942 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-10-23\|4eaaa1c9896c33c01a90f639f4636afe0049e5bbe010b51679234c2d712d3527` |
| chain_root verified | `4eaaa1c9896c33c01a90f639f4636afe0049e5bbe010b51679234c2d712d3527` is the `chain_root` of the `2026-10-23` leaf (`signed_snapshots/2026-10-23.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=107858509`, `Sequence=106138942`; MemoData hex decoded byte-for-byte to the third-segment root after the spec's strip rule (one trailing `\n` from Xaman this time, not six); no public s1/s2, no external oracle. |
| Notes | Routine on-time Friday anchor; signed in Xaman, with the pre-flight run by a scheduled one-shot at 14:30 ET. Full pre-flight GREEN on all five gates against the then-current leaf: verify 2026-10-23 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-10-23.json` canonical-JSON IDENTICAL (9159 vs 9158 bytes — the served trailing newline only); local `chain.json` `current_root` == published == `4eaaa1c9…`; own node full; the expected sequence was read from the ledger (`account_info`, validated) rather than from this file — 106138942, which equals #11 + 1 as a sanity check (`…→106138940(#10)→106138941(#11)→106138942(#12)`); anchor account balance 23.999868 XRP pre-stamp, 23.999855 after; git clean at 0 uncommitted paths with the tree identical to `origin/main` (ahead/behind 0/0), both hosts at `a6a2165`. Gate-5 dispositions went through PR `anchor-12-hygiene-2026-10-23`: `signed_registry_snapshots/2026-10-17..23.json` daily carve-out committed (7 files), byte-identity proven twice. **Trailing-newline check, run before recording:** XRPScan showed the MemoData ending in `\n`; the raw bytes from our own node are 100 bytes ending `0x0A`. `tools/anchor_canary.py` (`parse_anchor_memo`, rstrip + per-field strip) and `xrpl_notary_verify.py` (`.strip()` before `_parse_memo`) both parsed the live bytes to the correct root; `/.well-known/anchors.json` reads this file's decoded cell, written without the newline. Accepted per `ONLEDGER_ANCHOR_SPEC` §Verifier requirements. **Chain state after the stamp:** the `2026-10-24` leaf landed at 21:00 ET (01:00 UTC Oct 24), after the 18:37 ET stamp, so `current_root` is now `25da7c29…` — the anchored root is the 10-23 leaf's root by construction, not a stale value. Sequence-continuity and validation proof from our own node only — chain of custody preserved, no public s1/s2 or external oracle in the verify path. |

---

## Anchor #13 — 2026-10-30 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `426948979C1B24A5D2A97FA6C3BA08B841C517F31DA253814FEC81730184A0EF` |
| Ledger | 108008808 |
| Close time | 2026-10-30 20:45:32 UTC (16:45 ET) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138943 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-10-30\|761bd7791da86623d0a76ca12efa95cbe6cbfee5c9d1a958539a7af00588c852` |
| chain_root verified | `761bd7791da86623d0a76ca12efa95cbe6cbfee5c9d1a958539a7af00588c852` is the `chain_root` of the `2026-10-30` leaf (`signed_snapshots/2026-10-30.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108008808`, `Sequence=106138943`; MemoData was 100 bytes decoding byte-for-byte to the third-segment root after the spec's strip rule (one trailing `\n` from Xaman); no public s1/s2, no external oracle. |
| Notes | Routine on-time Friday anchor, signed in Xaman. Full pre-flight GREEN on all five gates against the current leaf: verify 2026-10-30 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-10-30.json` canonical-JSON IDENTICAL (9157 vs 9158 bytes — the served trailing newline only); local `chain.json` `current_root` == published == `761bd779…`; own node full (`complete_ledgers 107918362-108008486`); the expected sequence was read from the ledger (`account_info`, validated) rather than from this file — 106138943, which equals #12 + 1 as a sanity check (`…→106138941(#11)→106138942(#12)→106138943(#13)`); anchor account balance 23.999855 XRP pre-stamp, 23.999842 after; git clean at 0 uncommitted paths with the tree identical to `origin/main` (ahead/behind 0/0), both hosts at `97f0f8d`. Gate-5 dispositions went through PR #112 `anchor-13-hygiene-2026-10-30`: the `signed_registry_snapshots/2026-10-24..30.json` daily carve-out committed (7 files) and `amm_rank.lock` gitignored as walker lock state, byte-identity proven twice. **Curation finding during that carve-out:** committing the live `token_names.json` turned the chain red on `tests/test_curation_walker_9.py` — the walker had added three further SCPO entries from `rM75v2Ssm6W7ZP3iKi8FCaMbSsUaiQhYKC` ("Refresh Timing 2", "Oil Sample", "Nails") carrying no suppression, leaving them one merge from rendering. Verified against our own node and both full-history witnesses that the issuer has no Domain, no discoverable xrp-ledger.toml, no XRPScan label, an account 21 days old funded from Uphold, an `example.com` placeholder icon, `MaximumAmount 1`, zero supply, zero holders and zero trades; all three were suppressed on issuer-cluster evidence before the anchor proceeded. The anchored tree therefore contains no unsuppressed walker-discovered lookalike. |

---

## Anchor #14 — 2026-11-06 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `9582A681B290E96D74ED3446EAE15CE3732CA4D7EE996DC4FF2DDAC4E29C534E` |
| Ledger | 108160657 |
| Close time | 2026-11-06 4:10 PM ET (21:10 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138944 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-11-06\|18877738492d59878ef7a3685037f4615ca34abbd5b2cdaaf744ae2ae45226d1` |
| chain_root verified | `18877738492d59878ef7a3685037f4615ca34abbd5b2cdaaf744ae2ae45226d1` is the `chain_root` of the `2026-11-06` leaf (`signed_snapshots/2026-11-06.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108160657`, `Sequence=106138944`; MemoData was 100 bytes decoding byte-for-byte to the third-segment root after the spec's strip rule (one trailing `\n` from Xaman); no public s1/s2, no external oracle in the verify path. Independently confirmed afterwards on both full-history witnesses (Clio and xrplcluster), which agreed on `validated`, `tesSUCCESS`, ledger 108160657, sequence 106138944 and the stripped memo. |
| Notes | Routine on-time Friday anchor, signed in Xaman. Full pre-flight GREEN on all five gates against the current leaf: verify 2026-11-06 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-11-06.json` canonical-JSON IDENTICAL; local `chain.json` `current_root` == published == `18877738…`, with 173 published leaves newest 2026-11-06; own node `server_state=full`; the expected sequence was read from the ledger (`account_info`, validated) rather than from this file — 106138944, which equals #13 + 1 as a sanity check; anchor account balance 23.999842 XRP pre-stamp; git clean at 0 uncommitted paths with the tree identical to `origin/main` (ahead/behind 0/0), both hosts level. Gate-5 dispositions went through PR `anchor14-carveout-2026-11-06`: the `signed_registry_snapshots/2026-10-31..11-06.json` daily carve-out committed (7 files) plus a curation decision on all 20 walker-discovered `token_names.json` entries, byte-identity proven twice. **Curation findings during that carve-out:** 10 `VQUOTE` entries across two issuers were suppressed as per-quote noise (names are `Q-<date>-<hex>` quote identifiers, not tradeable asset names); two self-declared test issuances were suppressed on their own metadata; four were suppressed on issuer-cluster evidence — three further `SCPO` siblings of `rM75v2Ssm6W7ZP3iKi8FCaMbSsUaiQhYKC` whose own names lack the word test, and `YBB`, which shares an issuer with a self-declared test fund and has `OutstandingAmount` 0; `nXRP` ("Native XRP Yield Shares") was suppressed as an XRP-adjacent impersonation risk pending review, its issuer returning `actNotFound` with no MPT issuance node on-ledger. A fifth `SCPO` entry ("12222") proved to belong to a different, ~11-day-newer issuer rather than the test cluster, so it was not swept in on cluster evidence and is held as pending review alongside `BOTC` and `DATEC`, which rest on no evidence against them and remain reversible. The anchored tree therefore contains no unsuppressed walker-discovered lookalike. A display-collision guard was also corrected in the same branch to compare only entries that can render, since a suppressed entry cannot create reader-visible ambiguity. |

---

## Anchor #15 — 2026-11-13 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `EB13BC0790B0939916FA6EF4C55166E4E56BF5C774BDBF7A577387F36637D8CF` |
| Ledger | 108310050 |
| Close time | 2026-11-13 3:03 PM ET (20:03 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138945 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-11-13\|d0fe366e292c05fd91d3e65498831bc3f90036387a4997bedab3be70076abf97` |
| chain_root verified | `d0fe366e292c05fd91d3e65498831bc3f90036387a4997bedab3be70076abf97` is the `chain_root` of the `2026-11-13` leaf (`signed_snapshots/2026-11-13.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH). Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108310050`, `Sequence=106138945`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop; MemoData decoded byte-for-byte to the third-segment root after the spec's strip rule. Independently confirmed on both witnesses, `s1.ripple.com` and `xrplcluster.com` (and additionally `s2.ripple.com`), all agreeing on `validated=true`, `tesSUCCESS`, ledger 108310050, sequence 106138945, close time 2026-11-13T20:03:21Z and the stripped memo. |
| Notes | Routine on-time Friday anchor, signed in Xaman. Full pre-flight GREEN on all five gates against the current leaf: verify 2026-11-13 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-11-13.json` canonical-JSON IDENTICAL; local `chain.json` `current_root` == published == `d0fe366e…`, with 180 published leaves newest 2026-11-13; own node `server_state=full`; expected sequence read from the ledger (`account_info`, validated) rather than from this file — 106138945, which equals #14 + 1 as a sanity check; anchor account balance 23.999829 XRP pre-stamp; git clean at 0 uncommitted paths with the tree identical to `origin/main` (ahead/behind 0/0), both hosts level at `3a9e9f8`. Gate-5 dispositions went through PR `anchor15-carveout-2026-11-13` (PR #152): the `signed_registry_snapshots/2026-11-07..13.json` daily carve-out committed (7 files) plus a curation decision on all 81 walker-discovered `token_names.json` entries, byte-identity proven twice before push and a third time after merge. **Curation findings during that carve-out:** all 81 new entries were suppressed. 67 were `bulk_serial_mint_unreviewed` from a single undomained issuer (`r3iMKCiKqu522oRGQcAdyvwoRUaTn7s8fi`) minting machine-numbered series (FIT, TOSB, GRN, FLW, NTS, ZVA, MPI) where name equals ticker on every row; 4 `self_declared_test` whose own name fields read testing/testing1/test123/temp; 1 `issuer_cluster_test` (`YBB`, sibling of an already-suppressed cluster on its issuer); 1 `display_collision_unreviewed` (a second `YBB` from a different issuer, which would have rendered identically); 1 `impersonation_risk_pending_review` (`PUBXRP`, XRP-adjacent self-declared name); and 7 `pending_review` — three vault receipt notes (`CRSIV`/`CRSTV`/`CRCFV`, issuer inception 2026-11-04) held for recheck 2026-11-20, plus `WFWD`, `DZD`, `TVV` and `BESTV`. An XRPScan cross-check of the seven least-settled entries returned `accountName` null and `advisory` null on all six issuers queried, with no TOML-backed first-party claim; it did add that `PUBXRP`, `TVV` and `BESTV` share one funding parent (`rLMcdvrDhznoK3KbHCmECU7mXH3JcKGnEX`) with all three accounts created on 2026-11-03 within about six hours, and that `DZD`'s on-ledger `Domain` reads `bithomp.com`, a public explorer rather than a first party for that token. The suppressed-entry census in `tests/test_curation_walker_9.py` moved 34 → 115 in its one authoritative home. The anchored tree therefore contains no unsuppressed walker-discovered entry. |

---

## Anchor #16 — 2026-11-20 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `6356EE41A75D8894F4387B9333A0F8A60DD54661B71B1084C5CCF41E3B3F6FC7` |
| Ledger | 108461275 |
| Close time | 2026-11-20 3:54:50 PM ET (20:54:50 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138946 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-11-20\|4e9ddee54755873ef5008b2ab81ee8baa021d4a72af629b45ac620d41ddf59ea` |
| chain_root verified | `4e9ddee54755873ef5008b2ab81ee8baa021d4a72af629b45ac620d41ddf59ea` is the `chain_root` of the `2026-11-20` leaf (`signed_snapshots/2026-11-20.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root` at stamp time (pre-flight gates 2+3 MATCH), with all three values compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138946, which returned exactly one match, and that hash was then validated. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108461275`, `Sequence=106138946`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops; MemoData was 102 bytes on-ledger: the 99-byte canonical string followed by **three** trailing line feeds (`0x0a 0x0a 0x0a`) appended by the signing client, with no leading whitespace (first byte `0x78`, `x`). Stripping them yields the canonical 99-byte string byte-for-byte, so the spec strip rule holds, but the count is worth recording: anchor #15 carried 100 bytes with exactly **one** trailing line feed, and #14's note described that single newline as the expected shape. The padding is therefore not a fixed one byte and must never be assumed — compare the decoded string after stripping, never the byte length. The 102-byte MemoData hex was byte-identical across all four sources queried (our own node, `s1.ripple.com`, `s2.ripple.com`, `xrplcluster.com`), so the extra bytes are what the ledger actually holds and not an artefact of one API. For #15 the same check was run on the three public witnesses only, because ledger 108310050 predates our own node's retained history. Independently confirmed on all three witnesses, `s1.ripple.com`, `s2.ripple.com` and `xrplcluster.com`, every one agreeing on `validated=true`, `tesSUCCESS`, ledger 108461275, sequence 106138946 and the exact decoded memo. Close time was read from the ledger header (`close_time` of 108461275, ledger hash `32D2A42A94EC562E6305…`), because this rippled build returns no `close_time_iso` on the `tx` response. |
| Notes | Routine on-time Friday anchor, signed in Xaman. Full pre-flight GREEN on all five gates against the current leaf: verify 2026-11-20 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-11-20.json` canonical-JSON IDENTICAL (the 1-byte difference being the served trailing newline); local `chain.json` `current_root` == published == `4e9ddee5…`, with 187 published leaves newest 2026-11-20; own node `server_state=full`; the expected sequence was read from the ledger (`account_info`, validated) rather than from this file — 106138946, which equals #15 + 1 as a sanity check; anchor account balance 23.999816 XRP pre-stamp. Gate 5 was RED on arrival at the 9:30 AM pre-flight with 8 paths (`token_names.json` modified plus seven untracked `signed_registry_snapshots/2026-11-14..20.json`) and was cleared by PR #171 before any value was handed over. Gate-5 dispositions went through PR `anchor16-carveout-2026-11-20` (PR #171): the seven daily registry snapshots committed plus a curation decision on all 28 walker-discovered `token_names.json` entries undecided since #15, byte-identity proven twice with `shasum -a 256`. **Curation findings during that carve-out:** three entries were PUBLISHED on first-party evidence — `YELLOW` at tier `toml`, whose issuer `Domain` reads `yellow.org` and whose TOML names the issuer in `[[ACCOUNTS]]` and pairs code `59454C4C4F5700…` with that exact issuer in `[[CURRENCIES]]`, making it currency-level; and `LOOM` and `HVI3` at tier `domain_fallback`, both carrying `Domain = hvi3.com` and both named in that TOML `[[ACCOUNTS]]` block, which is issuer-level only because a `[[CURRENCIES]]` block cannot describe an MPT and that TOML serves none. Twenty were suppressed: twelve `WFWD` issuances from one undomained issuer that all render one identical display; `HVIT`, `HVI3T`, `HVIV` and `CGGT`, whose own metadata names each a test and whose issuer has no `Domain` and is absent from the `hvi3.com` TOML its naming borrows from; three further machine-numbered entries from the undomained bulk serial minter already suppressed 67 times at #15; and `TEMP01`, self-declared in its own name and description fields. Five are held `pending_review` with a recheck date of 2026-11-27 — `CRRVN1`, `CRXVN2`, `CRXVN3`, `SWT01` and `SWR01`, each descriptive but resting on no first-party source — and the three vault receipt notes held at #15 had their recheck extended to the same date. The suppressed-entry census in `tests/test_curation_walker_9.py` moved 115 → 140 rather than the 135 first projected, because a `pending_review` hold is stored in the same `suppressed` field and therefore counts, exactly as #15 seven holds did; the figure was counted rather than re-baselined. The anchored tree therefore contains no unsuppressed walker-discovered entry. Six daily notes for 2026-11-14 through 11-19 were also reconstructed on 11-19 after a six-day recording gap, and the 8 PM summary automation gained a daily-note step so the forcing function lives in the job rather than in memory alone. |

---

## Anchor #17 — 2026-11-27 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `B7C21A7690DFAFEA2B622BA182AFC39D1F44820527F68223C6B2A76C8BDA462F` |
| Ledger | 108612431 |
| Close time | 2026-11-27 2:52:40 PM ET (19:52:40 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138947 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-11-27\|139998bf1a201e24f25281fb5bdc8b6c0dbbd116a1e376b5072faadf01a278d1` |
| chain_root verified | `139998bf1a201e24f25281fb5bdc8b6c0dbbd116a1e376b5072faadf01a278d1` is the `chain_root` of the `2026-11-27` leaf (`signed_snapshots/2026-11-27.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, with all three values compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138947, which returned exactly one match, and that hash was then validated. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108612431`, `Sequence=106138947`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. **MemoData was exactly 99 bytes on-ledger with no trailing padding at all** — the 99-byte canonical string and nothing else, so the raw decode equals the canonical string before any strip is applied, with no leading whitespace either (first byte `0x78`, `x`). That is a third distinct padding count in three weeks: #15 carried 100 bytes with exactly one trailing line feed, #16 carried 102 bytes with three, and #17 carries none. The padding is an artefact of the signing client; it is not fixed and it is not even guaranteed to be present, so a verifier must compare the decoded string after stripping and must never assert a byte length in either direction — a reader written against “99 + 1” or “99 + 3” would have rejected this anchor. The 99-byte MemoData hex was byte-identical across all three sources queried (our own node, `s2-clio.ripple.com:51234`, `xrplcluster.com`), so the absence of padding is what the ledger actually holds and not an artefact of one API. Independently confirmed on both public full-history witnesses, each agreeing on `validated=true`, `tesSUCCESS`, ledger 108612431, sequence 106138947 and the exact decoded memo. Walking the anchor account's own history on both witnesses returned 17 anchor memos with #17 newest and #16 (sequence 106138946) directly beneath it, so the sequence chain is contiguous and #17 is not a duplicate. Close time was read from the ledger header (`close_time` of 108612431, ledger hash `F14E364C88777C1B0E25…`), because this rippled build returns no `close_time_iso` on the `tx` response. |
| Notes | Routine on-time Friday anchor, signed in Xaman. Full pre-flight GREEN on all five gates against the current leaf: verify 2026-11-27 5-of-5 OKs (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`); published==local for `2026-11-27.json` canonical-JSON IDENTICAL (9367 served bytes against 9366 local, the 1-byte difference being the served trailing newline); local `chain.json` `current_root` == published == `139998bf…`, with 194 published leaves newest 2026-11-27; own node `server_state=full`; the expected sequence was read from the ledger (`account_info`, validated) rather than from this file — 106138947, which equals #16 + 1 as a sanity check; anchor account balance 23.999790 XRP read after the stamp, 13 drops below the 23.999803 held before it (1 drop sent plus the 12-drop fee). Gate 5 was RED on arrival with the week's accumulated walker output and was cleared by PR #185 before any value was handed over: seven daily signed registry envelopes for 2026-11-21 through 11-27, plus 15 `token_names.json` entries walked since #16 and 9 changed. **Curation decisions in that carve-out:** fourteen entries were suppressed — five machine-numbered issuances (`FIT25`, `FIT26`, `FIT27`, `TOSB29`, `LYNV21`) from the one undomained bulk serial minter already suppressed at #15 and #16; `TSWR01` and `TSWT01` on issuer-cluster evidence, being siblings of the `SWT01`/`SWR01` holds at the same issuer; `BESTV` and `MPTOK1` as unreviewed; and five on impersonation evidence — `NXRP` at both of its issuers, `NRLUSD`, `카카오`, and `LRC` — each imitating an established asset or brand, on the `PUBXRP` precedent of 2026-11-13. `LKT` was published UNTIERED, so it renders with the `unverified` source tag: its issuer carries no on-ledger `Domain`, so no citation is reachable and no tier can be earned, and its outstanding supply is 0. `WRENCH` was published at tier `domain_fallback`, issuer level: `hvi3.com` names its issuer in `[[ACCOUNTS]]` and that issuer's on-ledger `Domain` points back to `hvi3.com`, a two-way basis, while currency level is unreachable there because that TOML serves no `[[CURRENCIES]]` block — the same footing as the `HVI3` and `LOOM` entries tiered at #16. Eight `pending_review` holds had their recheck date moved 2026-11-27 → 2026-12-04 with their original evidence notes kept (`CRSIV`, `CRSTV`, `CRCFV`, `CRRVN1`, `CRXVN2`, `CRXVN3` at one issuer; `SWT01` and `SWR01` at another), because the holder walk behind them is still incomplete. A cross-issuer display collision surfaced and closed inside the same carve-out: `NXRP` had a second, older record at a different issuer, which the per-issuer sibling check cannot see because it compares only within one issuer, and that record is now suppressed on the same evidence — so neither `NXRP` renders. The suppressed-entry census in `tests/test_curation_walker_9.py` moved 226 → 240, the measured suppressed-key delta against `origin/main` rather than a re-baseline, and `tests/test_display_labelled.py` kept its label dict as an EQUALITY assertion — `NXRP` left it because both of its records are now suppressed, `WRENCH` joined it at issuer level. A control worktree at `origin/main` passed both test files while the branch failed, proving the reds came from this data rather than being pre-existing. Nothing was un-suppressed, and at stamp time none of the 15 newly walked entries was left undecided. |
| Correction (2026-11-27) | Two curation records described in the Notes above changed after this anchor was stamped. The transaction, ledger, close time, sequence, memo and anchored `chain_root` recorded here are unchanged. `LKT`'s `unverified` tag printed on the MPT issuer page only; it did not print on the MPT list page or the MPT detail page. `LKT` was later suppressed as a self-declared test, on its own on-ledger metadata naming it a test issuance. `LRC`'s reason class was changed from imitation to unfinished placeholder: its description field holds a literal placeholder, its outstanding supply is 0, and its display is an initialism of its own issuance name, so the resemblance to an established ticker appears coincidental. `LRC` remains suppressed. The suppressed-entry census was 240 at the time of this anchor and rose to 242 afterward. |

---

## Anchor #18 — 2026-12-04 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `7024FC2FC41EBBAC0CA1E921CE297CBCFC55608107EBDDE284667D688FCF8364` |
| Ledger | 108766610 |
| Close time | 2026-12-04 3:37 PM ET (20:37 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138948 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-12-04\|65af833f2baed521cfbbe8b60401f24585fbdde0628d1e8e07c492f3f3977e8d` |
| chain_root verified | `65af833f2baed521cfbbe8b60401f24585fbdde0628d1e8e07c492f3f3977e8d` is the `chain_root` of the `2026-12-04` leaf (`signed_snapshots/2026-12-04.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, with all three values compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138948, which returned exactly one match, and that hash was then validated. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108766610`, `Sequence=106138948`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. The snapshot verifier passed 5-of-5 on the same leaf (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`), and the published leaf matched the local one on canonical JSON. **MemoData carried no trailing padding at all** — the 99-byte canonical string and nothing else, so the raw decode equals the canonical string before any strip is applied. That is a fourth distinct padding count in four weeks: #15 carried one trailing line feed, #16 carried three, #17 none, and #18 none. The padding is an artefact of the signing client; it is neither fixed nor guaranteed to be present, so **a verifier must compare the decoded string after stripping whitespace and must never assert a byte length in either direction** — a reader written against any one of those counts would reject a valid anchor. |
| Notes | Routine on-time Friday anchor, signed in Xaman. The anchored `chain_root` `65af833f…` is the published `current_root` at stamp time, carried in the memo and verified from our own node rather than from a public server. Anchor account balance 23.999790 XRP read at pre-flight; the stamp costs 1 drop sent plus a 12-drop fee. Before the stamp, both public full-history witnesses independently agreed that #17 was still the newest anchor on chain and that no memo was dated 2026-12-04, so #18 is the next number and not a duplicate. |

---

## Anchor #19 — 2026-12-11 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `8CA7464D10D195BEF6C55DD4588BA2203E94A252BB0ACE5923D4A51016C2320C` |
| Ledger | 108922741 |
| Close time | 2026-12-11 3:28 PM ET (20:28 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138949 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-12-11\|d5f1ae6357c98aeafee9c75cc4e0ddf24ba2872f0d90792261e0d6e9fe21c443` |
| chain_root verified | `d5f1ae6357c98aeafee9c75cc4e0ddf24ba2872f0d90792261e0d6e9fe21c443` is the `chain_root` of the `2026-12-11` leaf (`signed_snapshots/2026-12-11.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, with all three values compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138949, which returned exactly one match, and that hash was then validated; the separately reported hash was compared against it afterwards and agreed. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=108922741`, `Sequence=106138949`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. The snapshot verifier passed 5-of-5 on the same leaf (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`), and the published leaf matched the local one on canonical JSON. **MemoData carried no trailing padding** — the 99-byte canonical string and nothing else, so the raw decode equals the canonical string before any strip is applied. Three consecutive anchors have now carried none (#17, #18, #19), against one trailing line feed on #15 and three on #16. The padding is an artefact of the signing client; it is neither fixed nor guaranteed to be present, so **a verifier must compare the decoded string after stripping whitespace and must never assert a byte length in either direction** — a reader written against any one of those counts would reject a valid anchor. |
| Notes | Routine on-time Friday anchor, signed in Xaman. The anchored `chain_root` `d5f1ae63…` is the published `current_root` at stamp time, carried in the memo and verified from our own node rather than from a public server. The chain stood at 208 leaves with `2026-12-11` newest, and the `previous_root` links run unbroken from #18's root through to this one. Anchor account balance 23.999777 XRP read at pre-flight; the stamp costs 1 drop sent plus a 12-drop fee. Before the stamp, both public full-history witnesses independently agreed that #18 was still the newest anchor on chain and that no memo was dated 2026-12-11, so #19 is the next number and not a duplicate. |

---

## Anchor #20 — 2026-12-18 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `1A165AC5A72E971555127D1F35B41DDBE948DD5791F055786713EF5D17197EAE` |
| Ledger | 109078848 |
| Close time | 2026-12-18 2:38 PM ET (19:38 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138950 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-12-18\|7cf625c148a8e4720f368d6fb7985abc0175e71311081d9b8f1f02a704757d80` |
| chain_root verified | `7cf625c148a8e4720f368d6fb7985abc0175e71311081d9b8f1f02a704757d80` is the `chain_root` of the `2026-12-18` leaf (`signed_snapshots/2026-12-18.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, with all three values compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138950, which returned exactly one match, and that hash was then validated; the separately reported hash was compared against it afterwards and agreed. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=109078848`, `Sequence=106138950`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. The snapshot verifier passed 5-of-5 on the same leaf (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`), and the published leaf matched the local one on canonical JSON. **MemoData carried no trailing padding** — the 99-byte canonical string and nothing else, so the raw decode equals the canonical string before any strip is applied. Four consecutive anchors have now carried none (#17, #18, #19, #20), against one trailing line feed on #15 and three on #16. The padding is an artefact of the signing client; it is neither fixed nor guaranteed to be present, so **a verifier must compare the decoded string after stripping whitespace and must never assert a byte length in either direction**. |
| Notes | Routine on-time Friday anchor, signed in Xaman. The anchored `chain_root` `7cf625c1…` is the published `current_root` at stamp time, carried in the memo and verified from our own node rather than from a public server. The chain stood at 215 leaves with `2026-12-18` newest, and the `previous_root` links run unbroken from #19's root through to this one. Anchor account balance 23.999764 XRP read at pre-flight; the stamp costs 1 drop sent plus a 12-drop fee. Before the stamp, both public full-history witnesses independently agreed that #19 was still the newest anchor on chain and that no memo was dated 2026-12-18, so #20 is the next number and not a duplicate. The working tree was anchor-clean at stamp time. |

---

## Anchor #21 — 2026-12-25 (on-time Friday)

| Field | Value |
|-------|-------|
| Type | A (weekly cadence — on-time Friday) |
| Tx hash | `7DF2A2B3832B1E2E62C9A88B47C8E168D7B58FE233AEAF7D0143EA80012C83CF` |
| Ledger | 109235920 |
| Close time | 2026-12-25 3:29 PM ET (20:29 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` (Anchor) |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` (Dashboard) |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138951 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2026-12-25\|36ea35f3a2739a4dedb147c5494294cca1d679e15498ab2362acf84c62b45475` |
| chain_root verified | `36ea35f3a2739a4dedb147c5494294cca1d679e15498ab2362acf84c62b45475` is the `chain_root` of the `2026-12-25` leaf (`signed_snapshots/2026-12-25.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, all three compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138951, which returned exactly one match. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=109235920`, `Sequence=106138951`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. The snapshot verifier passed 5-of-5 on the same leaf (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`), and the published leaf matched the local one on canonical JSON. **MemoData carried no trailing padding** — the 99-byte canonical string and nothing else, so the raw decode equals the canonical string before any strip is applied. Five consecutive anchors have now carried none (#17–#21). The padding is an artefact of the signing client; it is neither fixed nor guaranteed, so a verifier must compare the decoded string after stripping whitespace and must never assert a byte length in either direction. |
| Notes | Routine on-time Friday anchor, signed in Xaman. The anchored `chain_root` `36ea35f3…` is the published `current_root` at stamp time, carried in the memo and verified from our own node rather than a public server. The published chain held 222 leaves with `2026-12-25` newest. Both full-history witnesses independently confirmed #20 was still the newest anchor on chain and that no memo dated `2026-12-25` existed before this stamp, which is what makes this #21 and not a duplicate; the anchor account's `Sequence` was also one above #20's. The working tree was anchor-clean at stamp time. |

---

## Anchor #22 — 2027-01-02 (signed Friday evening ET; Saturday UTC — recorded exception)

| Field | Value |
| --- | --- |
| Type | Payment (anchor → ops), 1 drop, memo-only |
| Tx hash | `24A09A22BBE67DC14E5A0218405854149002B0512CD8EF7AB252A482C9A614A9` |
| Ledger | 109397799 |
| Close time | 2027-01-01 9:47 PM ET (02:47 UTC) |
| From | `rL2yMECEyUT94pLDrAcetMNMG1H4xqpNWQ` |
| To | `rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd` |
| Amount | 1 drop |
| Fee | 12 drops |
| Sequence | 106138952 |
| MemoData (decoded) | `xrpldashboard/anchor/v1\|2027-01-02\|a767ae67e4136d99f95d6f92a342a0e4cfe74b835b1703a1853bde8b0715746d` |
| chain_root verified | `a767ae67e4136d99f95d6f92a342a0e4cfe74b835b1703a1853bde8b0715746d` is the `chain_root` of the `2027-01-02` leaf (`signed_snapshots/2027-01-02.json`) and matched live `/.well-known/snapshots/chain.json` `current_root` AND local `signed_snapshots/chain.json` `current_root`, all three compared against each other rather than two of them. The transaction was **located from the ledger, not from a supplied hash**: `account_tx` on the anchor account was filtered for a Payment at the expected `Sequence` 106138952, which returned exactly one match. Validated end-to-end from our own node — `tx` returned `validated=true`, `tesSUCCESS`, `ledger_index=109397799`, `Sequence=106138952`, `Destination=rwrcJL3Exd1ZUYz11Wug6wvWC448CiTXfd`, `Amount=1` drop, `Fee=12` drops, and no `DestinationTag`. The snapshot verifier passed 5-of-5 on the same leaf (`signature OK, audit_path OK, leaf_hash OK, fingerprint OK, chain_link OK`), and the published leaf matched the local one on canonical JSON. Both public full-history witnesses independently showed #21 as the newest anchor and no memo dated `2027-01-02` before this stamp. |
| Notes | Weekly cadence; signed in Xaman at 9:47 PM ET Friday, which is 02:47 UTC Saturday, so the memo carries the leaf date `2027-01-02` and this records as a one-off exception to the Friday convention rather than a cadence change. MemoData carried no trailing padding — the 99-byte canonical string and nothing else — making six consecutive anchors (#17–#22) with none; the padding is an artefact of the signing client, so a verifier must still compare after stripping whitespace and must never assert a byte length in either direction. First leaf priced from the live XRP/RLUSD reference; see `/methodology#corrections`. |
