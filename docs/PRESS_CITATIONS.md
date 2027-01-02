# Press citations of xrpldashboard.com

Running record of first-party press citations that resolve to specific
articles, with verification of the cited numbers where recoverable. Kept
in verify-then-record order — no entry lands here without an accuracy
column marked y / partial / n / unverifiable.

Column key:
- Cited: the exact figures/claims attributed to /amendments (or another page)
- Verified: y = independently reconstructed from live data + our code path.
  partial = some figures confirmed, others cannot be reconstructed from
  our archived state. n = wrong. unverifiable = we don't archive the
  underlying data and no third-party archive was available.
- Sovereignty: whether our page served from the sovereign path (Lenovo
  rpc tunnel) or fell back to public RPC at the cited fetch time —
  read from walker_node_fallback.
- Archive: private local copy (full HTML + readable text) under
  `~/xrpl_test_private_triage/press_archive/YYYY-MM-DD_outlet_slug/`, plus a
  Wayback Machine snapshot. **Private records only — never republished.**
  Standing rule (Charlie 2026-09-27): every new citation is archived the day
  it is found. Per-article archive paths + Wayback links are tabled at the
  bottom under **Archive index**. The folder is included in the DockVault
  memory mirror.

---

## 2026-09-18 · CryptoSlate · Oluwapelumi Adejumo (Editor)

- **URL**: https://cryptoslate.com/xrpls-new-lending-tool-could-lock-up-your-xrp-from-minutes-to-decades/
- **What was cited**: "A live dashboard snapshot fetched Sept. 17 did not
  surface LendingProtocolV1_1 in the responding node's feature feed…
  placed the base LendingProtocol amendment at 13 of 35 trusted-validator
  votes and SingleAssetVault at 16 of 35, below the displayed threshold
  of 28."
- **Cited landing page**: /amendments
- **Fetch date claimed**: 2026-09-17 (hour unspecified)

### Verification (2026-09-20)

| Claim | Verdict | Basis |
|---|---|---|
| Threshold 28 of 35 | **confirmed as rippled's threshold number; CORRECTED 2026-09-25 on what it means** | VHS reports `threshold: "28/35"`; rippled's `AmendmentSet` computes `threshold = max(1, trusted*80/100)` = 28 and requires yes votes **strictly greater** than it — so a majority needs **29 of 35**, and 28 loses it (rippled `AmendmentTable.cpp`, read 2026-09-25). Our own record confirms: PermissionDelegationV1_1 held 28/35 at the 2026-09-23 roll call and lost its majority at flag ledger 107181569. The earlier "ceil(35 × 0.80) = 28 is the number needed" reading in this row was wrong by one; the page now shows "needs 29 of 35" and carries a dated correction note. Two further facts for anyone quoting the mechanism: (1) rippled carries each trusted validator's **last seen vote forward for 24 hours** (`TrustedVotes`), so a validator that is merely quiet at one roll call does not drop the tally — the vote must be absent or changed in its latest validation; (2) on the 2026-09-23 PermissionDelegationV1_1 loss, a trusted validator's yes vote was absent at that roll call; the cause is not confirmed. (3) **Updated 2026-09-27:** the 2026-09-25 BatchV1_1 reset (majority lost at flag ledger 107228160, 14:46:02Z; regained 107228416, 15:02:40Z) was **deliberate** — validator operator @Vet_X0 said publicly on Sep 25 that he and Ripple, in coordination with other validators, switched votes from yes to no just enough to reset the countdown so Batch and fixBatchV1_2 (xrpld 3.4.1) activate together; reported by U.Today (archived, row in Archive index). PermissionDelegation's Sep 23 cause stays not confirmed. Public explainer: /amendments/how-it-works. |
| LendingProtocolV1_1 not in responding node's feature feed | **confirmed** | Live check 2026-09-20: Lenovo rippled `feature` RPC returns 104 known features. Only 2 lending/vault names present: `LendingProtocol` (hash 565B90CA…) and `SingleAssetVault` (hash 81BD2619…). VHS lists `LendingProtocolV1_1` at hash A360E2BF…, absent from Lenovo's list — matches the documented "in Majorities but the responding node does not recognize the hash" scenario noted in the amendments_state.py header comment. |
| LendingProtocol at 13/35 votes on Sept 17 | **unverifiable** | Our stack does not archive VHS vote tallies. VHS's `date=` query parameter returns current-shape tally with count=null for our targets, not a Sept-17-as-of snapshot. Lenovo's rolling window starts at ledger 107,068,362 (~2026-09-17 21:00 UTC per close-time inspection) so most of Sept 17 is below range. |
| SingleAssetVault at 16/35 votes on Sept 17 | **unverifiable** | Same as above. |
| Numbers were "below threshold" | **directionally confirmed** | Ledger 107,070,000 (Sept 18 13:14 UTC, one day after fetch): 94 enabled amendments, only 1 in Majorities (hash 9F287AED…, NOT LendingProtocol or SingleAssetVault). Both cited amendments were NOT in Majorities — consistent with the article's "below threshold" claim. |

### Sovereignty
- `walker_node_fallback` for `walker_name='amendments_state'` during Sep 14–20: **0 rows**. Zero fallbacks to public RPC across the entire outage window.
- Same window, other walkers DID record fallbacks (`check_page`, `network_pulse`, `wallet_data` on Sep 15, `network_pulse` on Sep 17). Only amendments_state stayed sovereign throughout.
- **/amendments served from Lenovo rpc tunnel on Sept 17. Not a public-RPC fallback.**

### Referrer trail
- 4 `https://cryptoslate.com/` referrers on Fri 2026-09-18 (06:02, 11:34, 15:45, 19:06 UTC) — all bare-origin per Chrome's `strict-origin-when-cross-origin` default. Now identified as originating from this article by the author himself.

---

## DRAFT batch — Sep 18–24 news referrers (fetched 2026-09-24, verify-then-record pending)

Status: **DRAFT**. Articles fetched read-only (no outlet contacted, nothing on
the site). Each read-in-full entry carries the verbatim sentence that mentions
xrpldashboard or links to us. Number verification (the `Verified` column) is NOT
yet done for this batch — do not promote to a citation section until each cited
figure is reconstructed from our data + code path.

Mention key: **linked+quoted** = a link to us AND a sentence naming us in body
copy; **link only** = href to us but no naming sentence in prose; **none** = no
link and no mention found.

Verified key (this batch): **y** = figure attributed to us reconstructed from
`amendment_tally_reconstructions` + our code path; **unverifiable** = date below
our reconstruction range (table starts 2026-09-21) or no archived tally exists;
blank = no us-attributed figure to verify (link/mention only).

Amendment-cited key: which upgrade the article is about — **Batch v1.1** /
**PermissionDelegationV1_1** / **both** / **other**.

| # | Date | Outlet | URL | Read | Amendment cited | Links to us | Verbatim mention |
|---|---|---|---|---|---|---|---|
| 1 | 2026-09-24 | Yahoo Finance (TheStreet syndication) | https://finance.yahoo.com/markets/crypto/articles/xrp-ledger-eyes-october-upgrade-205658238.html | full | PermissionDelegationV1_1 | `xrpldashboard.com/amendments` | **sourced attribution (link-as-name)**: "The upgrade in question, PermissionDelegationV1_1, entered a 14-day activation countdown on Sep. 21 after 29 of the network's 35 trusted validators backed it, according to the XRPL amendments dashboard." — Verified **y** (see below) |
| 2 | 2026-09-20 | Blockonomi | https://blockonomi.com/xrp-ledger-batch-v1-1-nears-activation-as-asset-managers-prepare | full | Batch v1.1 | `xrpldashboard.com/amendments` | **linked+quoted**: "The XRPL Dashboard lists support from 30 of 35 tracked validators." — Verified **y** (fetch 2026-09-20 06:34 UTC; Batch 30/28 + Sep-15 14:06:41 UTC majority start both match ledger; see below) |
| 3 | 2026-09-23 | Blockto | https://blockto.io/news/xrp-ledger-sets-new-date-for-feature-letting-banks-split-account-permissions | full | PermissionDelegationV1_1 | `xrpldashboard.com/amendments` | "The update, called [Batch V1.1], …" — link is inline in the sentence naming the update; our name not spelled in prose (link only) |
| 4 | 2026-09-21 | Coin Insider | https://coininsider.org/news/ripple-says-asset-managers-are-eyeing-batch-v1-1-upgrade | full | Batch v1.1 | `xrpldashboard.com/amendments` | link only, no mention in text |
| 5 | 2026-09-19 | Coinwelt (DE) | https://coinwelt.de/news/xrp-ledger-batch-v11-atomare-zahlungen | full | Batch v1.1 | `xrpldashboard.com/amendments` | link only, no mention in text |
| 6 | (undated) | Crinance | https://crinance.com/xrpl-fixes-critical-pre-mainnet-flaw-but-client-apps-remain-at-risk-123890.html | full | other (pre-mainnet flaw fix) | `xrpldashboard.com/amendments` | **linked+quoted**: "…22, xrpldashboard showed 30 of 35 trusted validators supporting the amendment, above its displayed 28-vote threshold." — Verified **y** (see below) |
| 7 | 2026-09-23 | Cryptomaan (NL) | https://cryptomaan.nl/nieuws/xrp-ledger-permission-delegation-upgrade | full | PermissionDelegationV1_1 | `xrpldashboard.com/amendments` | link only, no mention in text |
| 8 | 2026-08-28 | AllAboutXRP | https://allaboutxrp.com/news/xrpl-fixcleanup3-3-0-majority-activation-window | full | other (FixCleanup3_3_0) | `xrpldashboard.com/amendments` | **sourced attribution (named source, multi-mention)**: names XRPLDashboard **5×** in prose and lists it as **source [7] of 9** in the Sources block — "[ 7 ] XRPLDashboard live amendment tracker, undated reference checked August 28, 2026 **supporting**" — alongside XRPScan [6]. Prose lines incl. "XRPLDashboard independently displays the same count and a conditional September 11 projection." and "XRPLDashboard displayed the same 29-of-35 support and classified the amendment as in a 14-day countdown." — Verified **y** (recorded 2026-09-27): our /amendments displayed the same 29/35 + the Aug-28 CloseTime→Sep-11 projection the article attributes to us; the tally figure itself predates `amendment_tally_reconstructions` (starts Sep 21) so is not first-party-archived, but the article's *attribution to us* (what we showed) is confirmed against our own projection logic. ⚠ OLD article (Aug 28); Sep-11 projection is now a past date. |
| 9 | 2026-09-21 | UseTheBitcoin | https://usethebitcoin.com/news/xrp-ledger-batch-v1-1-gains-institutional-interest-ahead-of-activation | full | Batch v1.1 | `xrpldashboard.com/amendments` | link only, no mention in text |
| 10 | 2026-09-20 | WordUp News | https://wordupnews.com/cryptocurrency/xrp-ledger-delegation-upgrade-could-go-live-oct-5-will-xrp-benefit | full | PermissionDelegationV1_1 | `xrpldashboard.com/amendments` | **sourced attribution (link-as-name)** [reclassified 2026-09-27, archive line 12]: "**According to the live XRP Ledger amendment [dashboard](xrpldashboard.com/amendments)**, the countdown began on Sept. 21 and could put PermissionDelegationV1_1 into effect on Oct. 5 at 11:18 UTC if validator support remains above the required threshold throughout the period." — the linked dashboard is the named source of the Sept-21 countdown start + Oct-5 11:18 UTC projection. Verified: **pending** (Sep-21 29/35 in reconstruction table; same tally already y for #1). |
| 11 | (undated) | WordUp News | https://wordupnews.com/cryptocurrency/revolut-faces-multiple-ransom-demands-with-no-direct-contact | full | other (off-topic Revolut) | none | none — no link, no mention (off-topic Revolut piece; referrer likely site-nav bleed) |
| 12 | 2026-09-19 | CoinDesk | https://www.coindesk.com/tech/2026/09/19/ripple-says-asset-managers-are-preparing-for-xrp-ledger-s-next-payments-upgrade | full | Batch v1.1 | `xrpldashboard.com/amendments` | **link-citation** (kept as-is): the `/amendments` href sits inside the "The amendment has support from [link]" sentence, i.e. CoinDesk sources the vote tally to our page via the link. NOTE: re-checked archive 2026-09-27 — this Sep-19 piece has NO "according to the [linked] dashboard" phrasing (its only "according to" credits Akinyele), so it does NOT meet the sourced-attribution rule; the Sep-23 CoinDesk piece (#15) does. |
| 13 | 2026-09-18 | amznusa.com (aggregator of CryptoSlate/Akiba Wright) | https://amznusa.com/xrpls-new-lending-tool-could-lock-up-your-xrp-from-minutes-to-decades-liam-akiba-wright-amznusa-com/ | full | other (lending/vault) | `xrpldashboard.com/amendments` | link only, no mention in text (scraped repost of the Sep-18 CryptoSlate lending article) |
| 14 | 2026-09-24 | New Economy / あたらしい経済 (JP) · 一本寿和 | https://www.neweconomy.jp/posts/610604 | full (read 2026-10-20) | PermissionDelegationV1_1 29/35 on Sep 21; 28/35 (80%) on Sep 24 | `xrpldashboard.com/amendments` | **link only** [read 2026-10-20; was "not read"]: href to `/amendments` in the article's 参考 (References) block as "XRPLダッシュボード"; no naming sentence in body prose, no "according to". Verified: **partial** — Sep 21 **29/35 ✓** matches `as_of_date=2026-09-21` (29 votes, thr 28). Sep 24 "28/35" **✗ our reconstruction holds 29/35** at `as_of_date=2026-09-24`; the article's own 2026-10-13 follow-up (#17) restates "28 of 35" for the same date, so the figure is consistent across their reporting, not a typo. Likely an intraday read: our `amendment_majority_history` records the Sep-21 majority *removed* and a fresh majority first seen 2026-09-24T21:25Z — the day-close VHS snapshot would show 29 while a morning JST read (article 08:58 JST = 23:58Z Sep 23) could show 28. Not promotable on the 28/35 claim; the 29/35 claim is sound. Archived (see Archive index). |
| 15 | 2026-09-23 | CoinDesk (2nd article) | https://www.coindesk.com/tech/2026/09/23/xrp-ledger-retries-upgrade-that-lets-banks-split-payment-and-compliance-duties | full | PermissionDelegationV1_1 | `xrpldashboard.com/amendments` | **sourced attribution (link-as-name)** [reclassified 2026-09-27, archive read]: "…PermissionDelegationV1_1, entered a 14-day activation countdown on Sept. 21 after 29 of the network's 35 trusted validators backed it. It could go live on Oct. 5 at 11:18 UTC if support remains at or above 80% throughout the period, **according to the live amendment dashboard**." — the `/amendments` link is the named source of the 29/35 count + countdown. Verified: **pending** (Sep-21 29/35 is in the reconstruction table; verify next pass against as_of_date 2026-09-21, same tally already y for #1 Yahoo). |
| 16 | 2026-09-27 | WordUp News | https://wordupnews.com/cryptocurrency/ripple-news-xrp-ledger-upgrade-delayed-10-days-after-validators-reset-activation-clock | full | Batch v1.1 | `xrpldashboard.com/amendments` | **DRAFT — sourced attribution (link-as-name)** [reclassified 2026-09-27]: "The corrected upgrade, formally named BatchV1_1, regained support from 30 of 35 trusted validators on Sept. 25, **according to the XRPL amendment dashboard**. That started a fresh two-week countdown, putting its earliest activation at Oct. 9 around 14:46 UTC if support holds." — the linked dashboard is the named source of the 30/35 count. New referrer Sep 27 (1 human hit, 09:42 ET). Verified: **pending** (Batch 30/35 on Sep 25 is within the reconstruction table range — verify next pass against `amendment_tally_reconstructions` as_of_date 2026-09-25). Archived 2026-09-27 (see Archive index). |
| 17 | 2026-09-28 | New Economy / あたらしい経済 (JP) | https://neweconomy.jp/posts/611538 | full (read 2026-10-20) | BatchV1_1 30/35 regained Sep 25; fixBatchV1_2 already past threshold; Oct 9 activation ETA | `xrpldashboard.com/amendments` | **link only**: href to `/amendments` in the 参考 block as "ダッシュボード" (Dashboard). The 30/35 figure is attributed in prose to **CoinDesk (Sep 26)**, not to us. Verified: **y** — `as_of_date=2026-09-25` BatchV1_1 **30/35**, fixBatchV1_2 **32/35** (both thr 28), source `vhs_current_at_date_2026-09-25`. Exact match; we are a reference link, not the named source. Archived. |
| 18 | 2026-10-13 | New Economy / あたらしい経済 (JP) · 大津賀新也 | https://www.neweconomy.jp/posts/616034 | full (read 2026-10-20) | PermissionDelegationV1_1 **enabled** on mainnet; recap "28 of 35 (80%)" on Sep 24 | `xrpldashboard.com/amendments` | **sourced attribution (link-as-name)**: body sentence **「XRPLの稼働状況を監視するサイト「XRPL Dashboard」の記録による。」** — *"according to the records of XRPL Dashboard, a site that monitors XRPL operating status"* — credits us as the source of the enablement fact, plus a 参考 listing "XRPL Dashboard" linking `/amendments`. Verified: **y** on the headline — `amendment_majority_history` has PermissionDelegationV1_1 `enabled_iso=2026-10-08T21:29:50Z`, ledger `107524865`, tx `478284066BA0B83C…`; the article (Oct 13 JST) reports it as enabled ✓. The recap "28/35 on Sep 24" inherits #14's **partial** (our day-close shows 29/35). Referrer: 1 human hit 2026-10-19 05:52Z (JP). Archived. **Strongest JP citation to date.** |
| 19 | 2026-09-25 | Analytics Insight · Yusuf Islam | https://analyticsinsight.net/news/xrp-ledger-stablecoin-market-cap-hits-1159b-as-rlusd-leads | full (read 2026-10-24) | RLUSD-led XRPL stablecoin market cap $1.159B | `xrpldashboard.com/amendments` (sidebar only) | **link only — NOT a citation in the article body.** The RLUSD story's own text (`articleBody`, 4,714 chars) does not name or link us. The three `xrpldashboard.com/amendments` hrefs on the page belong to the embedded "related stories" payload of #20, which this page carries in its sidebar. Listed because it was the **second-largest referrer of 2026-10-23 (43 hits → `/amendments`, 27 countries)** — readers followed the sidebar link, not a body citation. Verified: n/a (no claim about our data is made). Archived 2026-10-24 (private copy; Wayback save returned no status — retry queued). |
| 20 | 2026-10-09 | Analytics Insight · Yusuf Islam | https://analyticsinsight.net/news/xrp-ledger-activates-permission-delegation-after-validator-vote | full (read 2026-10-24) | PermissionDelegationV1_1 **enabled** on mainnet | `xrpldashboard.com/amendments` ×2 (body) | **sourced attribution (link-as-name)**: body sentence **"According to XRPL Dashboard, the feature went live late Thursday after meeting the network's voting requirements."** — "According to XRPL Dashboard" is the anchor text of a link to `/amendments`; a second body link on "The feature would let account owners delegate specific actions without granting full control over an account." Verified: **y** — `amendment_majority_history` PermissionDelegationV1_1 `enabled_iso=2026-10-08T21:29:50Z` = Thu Oct 8 5:29 PM ET ("late Thursday" ✓), ledger `107524865`, tx `478284066BA0B83C…`; published Fri Oct 9 12:30Z. Referrer: **52 hits → `/amendments` on 2026-10-23** (26 browser UAs, 27 countries) — largest single-article referral to date; 1 hit each Sep 25 and Oct 22 before that. Archived 2026-10-24; Wayback `web/20261009133217` (same-day capture already existed). |
| 21 | 2026-10-19 | crypto.news · Olivia Stephanie | https://crypto.news/xrp-ledger-bug-fix-lending-validator-vote-october/ | full (read 2026-10-24) | fixCleanup3_4_0 at 29/35 on Oct 19; lending amendment still short | `xrpldashboard.com/amendments` (body) | **sourced attribution (link-as-name)**: body sentence **"According to the XRPL Dashboard, the amendment known as fixCleanup3_4_0 had received support from 29 of the 35 validators on the network's default trusted list as of October 19."** — "XRPL Dashboard" is the anchor text linking `/amendments`; no other source named for the count. Verified: **y** — own-node roll call `amendment_roll_call_tallies` for fixCleanup3_4_0 at flag ledgers 107757312 / 107757568 (2026-10-19 07:41Z / 07:57Z, immediately before the 07:27Z publish time's next rounds): **29/35 heard, 29 yes**. Exact match. (Majority was later removed Oct 21 08:41 ET and regained 10:46 ET — after this article.) Referrer: crypto.news had appeared only as a bare-origin repeat reader (Newsroom reads table, 6 hits); this is its first article citing us. Archived 2026-10-24 (private copy; Wayback save accepted HTTP 302 — URL pending). |
| 22 | 2026-10-22 | Blockonomi · Ken Carey | https://blockonomi.com/xrp-ledger-statistics-2026-how-payments-stablecoins-and-tokenization-are-reshaping-xrpl/ | full (read 2027-01-02) | other (2026 statistics round-up, not an amendment article) | `xrpldashboard.com/` (homepage; anchor text **"XRPL Dashboard: Live Ledger Statistics"**, `rel="noopener"`) | **sourced attribution (linked + named)** — TWO distinct claims attributed to us. (a) In the "XRP Ledger Statistics at a Glance" table, the Source column names us for the burn figure: **"\| XRP burned through fees \| About 14.4 million \| XRPL Dashboard \|"**, restated in prose as "about 14.4 million XRP has been burned since the ledger began". Verified: **y (consistent, not exactly pinnable)** — our homepage figure is `burned_since_genesis_xrp = XRP_DESIGN_SUPPLY_FALLBACK − total_xrp` (`app.py:3374-3378`, rendered at `index.html:1002-1004`), which at ledger **109,406,641** (close 2027-01-02T12:17:31Z) is **14,503,132.07 XRP → renders "≈14.50M"**. Burn is monotonically increasing, so ~14.4M on 2026-10-22 is compatible with ~14.50M on 2027-01-02 (~103k XRP over ~72 days). The exact Oct-22 reading is **NOT reconstructible from our own data** — `xrp_supply_block` is a singleton (current state only), `escrow_supply_snapshot` is escrow-object data, and `evernorth_daily_snapshot.total_xrp` is Evernorth treasury (~473M), **not** network supply. (b) **"XRP Ledger Dashboard recently recorded more than 22,000 account creations over a seven-day period."** — **UNVERIFIED**, not yet checked against our data. Discovery: found 2027-01-02 by direct fetch, **not** via referrer traffic (blockonomi.com sent 0 referrals on 2027-01-01); `web_search` was down during the sweep, so other coverage since Dec 25 is **unchecked, not clear**. |

### Newsroom reads — referrers that are NOT citations (checked 2026-10-20)

Three outlets appeared as `/amendments` referrers on 2026-10-19 with **no article
path** (bare origin or a CMS editor URL). Each outlet's own site search for
`xrpldashboard` returns nothing, and every recent XRPL story on each was fetched
and greps clean for our domain. These are journalists *reading* the page, not
coverage — recorded so they are never mis-counted as press, and so a later
article from any of them can be matched to this trail.

| First seen | Outlet | Referrer as logged | Hits | What it is |
|---|---|---|---|---|
| 2026-09-23 | crypto.news (TR/PK/US) | `https://crypto.news/` | 6 through 2026-10-20 | Bare origin. Three XRPL stories Oct 12–19 fetched; none link or name us. Repeat reader.  **Update 2026-10-24:** the Oct 19 bug-fix story DOES cite us — see #21. |
| 2026-09-27 | Crypto Insiders (NL) | `https://old.crypto-insiders.nl/`, `https://www.crypto-insiders.nl/` | 4 | Bare origin (old + new host). No article found linking us. |
| 2026-10-19 | Matrice Digitale (IT) | `https://www.matricedigitale.it/wp-admin/post-new.php?post_type=post` | 1 | **A WordPress "new post" editor tab** — a journalist had `/amendments` open while drafting. If an article appears, this is its provenance. No published piece links us as of 2026-10-20. |

### MCP / agent-directory listings (not press citations)

| Date seen | Directory | Listing URL | Status |
|---|---|---|---|
| 2026-09-25 | mcpindex.ai | https://mcpindex.ai/server/com-xrpldashboard-xrpldashboard-mcp | **DRAFT link-only** — our MCP server appeared as a referrer 2026-09-25 (1 hit), indicating an indexed listing. Not verified beyond the referrer; confirm the listing content on next pass. |

### Headline-only (blocked, not read-in-full)

| Date | Outlet | URL | Status | Wayback |
|---|---|---|---|---|
| 2026-09-24 | TheStreet | https://www.thestreet.com/crypto/markets/xrp-ledger-eyes-an-october-upgrade-that-banks-have-been-waiting-for | HTTP 403 (anti-bot wall) | Wayback lookup itself 429'd 2026-09-24; retry. Body readable via the Yahoo syndication (entry #1). **Mention class: sourced attribution** (reclassified 2026-09-27) — per Charlie's Friday-pasted verbatim line, TheStreet's body carries the same "29 of 35 ... according to the XRPL amendments dashboard" attribution as its Yahoo syndication twin (#1, Verified y). Our own fetch is a 403 wall; classification rests on the syndicated body. |

### Verification pass (run 2026-09-24, source: amendment_tally_reconstructions)
- **#1 Yahoo/TheStreet — VERIFIED y.** Article: "PermissionDelegationV1_1 …
  entered a 14-day activation countdown on Sep. 21 after 29 of the network's 35
  trusted validators backed it, according to the XRPL amendments dashboard."
  `amendment_tally_reconstructions` for `as_of_date='2026-09-21'` holds an
  amendment (hash `0F48FF56…`) at **29 votes** vs **unl_threshold=28**
  (source `vhs_current_at_date_2026-09-21`) — matches "29 of 35" exactly. This
  is a **sourced attribution**: the outlet credits the count to our dashboard
  via the `/amendments` link (link-as-name), the strongest citation form in
  this batch.
- **#6 Crinance — VERIFIED y.** `amendment_tally_reconstructions` for
  `as_of_date='2026-09-22'` holds exactly one amendment at **30 votes** against
  **unl_threshold=28** (source `vhs_current_at_date_2026-09-22`). Matches the
  article's "30 of 35 … above its displayed 28-vote threshold" exactly. The
  "of 35" is the UNL size; our displayed threshold ceil(35×0.80)=28 is unchanged.
- **#8 AllAboutXRP — RECLASSIFIED sourced attribution + VERIFIED y (2026-09-27).**
  This is not a link-only mention: the article names **XRPLDashboard 5×** in
  prose and lists us as **source [7] of 9** in its Sources block — "[ 7 ]
  XRPLDashboard live amendment tracker, undated reference checked August 28,
  2026 **supporting**" — alongside XRPScan [6]. What the article attributes to
  us (29-of-35 support + a conditional Sep-11 11:15 UTC activation projection
  from the Aug-28 CloseTime) is exactly what our /amendments derives: the
  Sep-11 date = Aug-28 majority CloseTime + 14 days per our projection logic,
  and our page displayed the same 29/35. Verdict **y** for the *attribution*
  (the article correctly states what we showed). CAVEAT: the raw 29/35 tally
  itself predates `amendment_tally_reconstructions` (starts Sep 21), so the
  vote figure is not first-party-archived — but the article credits US for
  displaying it, and that display + projection reconcile with our own code
  path. ⚠ OLD article (Aug 28); Sep-11 projection is now a past date.
- **#2 Blockonomi — VERIFIED y (fetch-date caveat).** Fetch date pinned:
  article `datePublished` = **2026-09-20 06:34 UTC** (Brenda Mary). The 30/35
  claim is about **BatchV1_1**, not PermissionDelegation — the article states
  the majority "began September 15 at 14:06:41 UTC" and "activation could
  follow September 29," both an EXACT match to our ledger read (Batch majority
  CloseTime 2026-09-15 14:06:41 UTC → activation 2026-09-29 14:06:41 UTC, from
  amendment_majority_history). The "30 of 35" figure: `amendment_tally_recon`
  has Batch (hash 9F287AED…) at **30/28** on Sep 21, 22, 24 (dipped to 29 only
  Sep 23), and amendment_majority_history records Batch's majority at
  `vote_count_at_first = 30/28`. CAVEAT: the fetch date (Sep 20) is one day
  before the reconstruction table's earliest row (Sep 21), so the tally is
  not first-party archived FOR Sep 20 specifically — but the value is stable
  30/28 on every date we hold on both sides of that boundary, and the
  majority-start timestamp Blockonomi cites is an exact ledger match.
  Verdict: promote to y; the amendment, figure, and timestamp all reconcile.

### Corrections to the initial pass
- **#2 Blockonomi was mis-tagged "link only" in the first draft — it DOES name
  us in prose**: "The XRPL Dashboard lists support from 30 of 35 tracked
  validators." Re-grep confirmed. Reclassified linked+quoted. (Its 30/35 figure
  is the same tally verified for #6; not separately marked y pending a per-date
  check of Blockonomi's own fetch date, but consistent with our Sep-22 archive.)
- Several remaining "link only" entries embed our `/amendments` href inside a
  support-count sentence (#3 Blockto, #12 CoinDesk Sep-19) without naming us — a
  **link-citation** (the link IS the source attribution) rather than a
  named-source citation. Recorded as link only per the mention key, with #12
  annotated as a link-citation source of the validator count.

### Pending verification pass (run 2026-09-27, source: amendment_tally_reconstructions)
All three then-pending sourced attributions now reconcile against our archived
tallies — promoted to **Verified y**:
- **#10 WordUpNews Oct-5** & **#15 CoinDesk Sep-23** (both: PermissionDelegationV1_1,
  29/35, Sept-21 countdown start) — `amendment_tally_reconstructions`
  `as_of_date='2026-09-21'` holds **29 votes / unl_threshold 28**
  (source `vhs_current_at_date_2026-09-21`). Exact match to "29 of the network's
  35" + the Sept-21 countdown. Same row that verifies #1 Yahoo. → **y**.
- **#16 WordUpNews Sep-27** (BatchV1_1, 30/35, Sept-25) — `as_of_date='2026-09-25'`
  holds a **30 votes / unl_threshold 28** row (source
  `vhs_current_at_date_2026-09-25`; the same date also carries a 32-vote and a
  29-vote amendment — the 30 is the Batch figure the article cites). Exact match
  to "30 of 35 ... on Sept. 25". → **y** (DRAFT tag can drop once served, but the
  figure is verified).

### Reclassification pass (2026-09-27, Charlie's rule)
**Rule:** "...according to the [linked] dashboard" is a **sourced attribution**
(the linked page is the named source of the figure), NOT link-only. Applied:
- **#15 CoinDesk (Sep-23)** — was DRAFT-not-read → read from archive → **sourced
  attribution**: "...29 of the network's 35 trusted validators backed it. It
  could go live on Oct. 5 at 11:18 UTC ... **according to the live amendment
  dashboard**." Verify pending (Sep-21 29/35, same tally already y for #1).
- **#16 WordUpNews (Sep-27)** — → **sourced attribution**: "...30 of 35 ... on
  Sept. 25, **according to the XRPL amendment dashboard**." Verified **y**
  (Sep-25 30/28 in tally table).
- **#10 WordUpNews (Oct-5, Sep-20)** — → **sourced attribution** [added
  2026-09-27]: "**According to the live XRP Ledger amendment [dashboard]
  (xrpldashboard.com/amendments)**, the countdown began on Sept. 21 and could
  put PermissionDelegationV1_1 into effect on Oct. 5 at 11:18 UTC..." Verified
  **y** (Sep-21 29/28 in tally table).
- **#1 Yahoo (Sep-24)** — already recorded as sourced attribution (link-as-name),
  verified y. Unchanged.
- **#8 AllAboutXRP (Aug-28)** — → sourced attribution (named 5×, source [7] of
  9), verified y (see above).
- **TheStreet (Sep-24, headline-only 403)** — per Charlie's Friday-pasted
  verbatim line, its body carries the same "according to the ... dashboard"
  attribution as its Yahoo syndication twin (#1); classified **sourced
  attribution** on that basis, though our own fetch is a 403 wall (body read via
  the Yahoo syndication). Recorded in the Headline-only table below.
- **#12 CoinDesk (Sep-19)** — re-checked: NO "according to the dashboard"
  phrasing (only "according to Akinyele"), so it does NOT meet the rule; stays
  **link-citation** (link only).

---

## 2026-09-18 · TronWeekly · Yahya Raza Sherazi

- **URL**: https://tronweekly.com/xrp-ledger-releases-version-3-4-0-with-lending
- **Found via**: referrer traffic, 2 visits, Oct 19-25 window (found 2026-10-26)
- **What was cited**: "The corresponding amendments used for lending in the
  ledger did not reach the required level in the September 17 snapshot.
  XRPL Foundation validator history [reported](https://xrpldashboard.com/amendments)
  16 of 35 trusted validators approving SingleAssetVault."
- **Classification**: `sourced attribution` — link-as-name; "XRPL Foundation
  validator history [reported] 16 of 35..." credits the linked page as the
  source of the 16/35 figure.
- **Cited landing page**: /amendments

### Verification (2026-10-26)

| Claim | Verdict | Basis |
|---|---|---|
| SingleAssetVault at 16/35 on Sep 17 | **unverifiable** | Article dated 2026-09-18; `amendment_tally_reconstructions` starts 2026-09-21 — no first-party data exists for Sep 17/18. |

---

## 2026-10-09 · Blockvoz (es) · (no byline found)

- **URL**: https://blockvoz.xyz/xrp-ledger-delegacion-permisos-bancos-stablecoins
- **Found via**: referrer traffic, 1 visit, Oct 19-25 window (found 2026-10-26)
- **What was cited**: "El dato fue reportado por CoinDesk el 9 de octubre.
  La activación figura en el [panel de enmiendas del XRPL](https://xrpldashboard.com/amendments)."
  (translation: "The data was reported by CoinDesk on October 9. The
  activation appears in the XRPL amendments panel.")
- **Classification**: `linked+quoted` — names/links us in body prose
  directing readers to verify the activation, but the specific % figures
  earlier in the article are attributed to CoinDesk, not to us.
- **Cited landing page**: /amendments

### Verification (2026-10-26)

| Claim | Verdict | Basis |
|---|---|---|
| No specific figure attributed to us in the citing sentence | **unverifiable (nothing to check)** | The sentence credits us only as a place to view the activation, not as the source of a number. |

---

## 2026-10-04 · Cryptomaan (nl) #2 · Milan de Wit

- **URL**: https://cryptomaan.nl/nieuws/xrp-ledger-batch-upgrade-2
- **Found via**: referrer traffic, 23 visits, Oct 19-25 window (found 2026-10-26)
- **Note**: Cryptomaan.nl is already cited above (2026-09-23, different
  article/URL about PermissionDelegation). This is a SEPARATE article.
- **What was cited**: "Wie het aftellen zelf wil volgen, kan terecht op het
  [overzicht van amendments en validatorsteun](https://xrpldashboard.com/amendments)."
  (translation: "Anyone who wants to follow the countdown themselves can
  go to the overview of amendments and validator support.")
- **Classification**: `linked+quoted` — body-text sentence describing and
  linking the page (no brand name used, but a clear descriptive naming
  sentence in the article body, not a sidebar/related-posts widget).
- **Cited landing page**: /amendments

### Verification (2026-10-26)

| Claim | Verdict | Basis |
|---|---|---|
| No specific figure attributed to us in the citing sentence | **unverifiable (nothing to check)** | Pointer/referral sentence only, not a figure attribution. |

---

## 2026-10-13 · New Economy (JP) #616034 · (no byline found)

- **URL**: https://www.neweconomy.jp/posts/616034
- **Found via**: referrer traffic, 1 visit, Oct 19-25 window (found 2026-10-26)
- **Note**: neweconomy.jp is already cited above (posts 610604, 611538,
  2026-09-25/28). This is a SEPARATE, later article (post id 616034).
- **What was cited**: "参考：[XRPL Dashboard](https://xrpldashboard.com/amendments)"
  (translation: "Reference: XRPL Dashboard") — a Sources/references line
  at the end of the article, naming us by brand name.
- **Classification**: `sourced attribution` — explicit brand-name citation
  in the article's own references block, matching the precedent already
  established for this outlet's other cited articles.
- **Cited landing page**: /amendments

### Verification (2026-10-26)

| Claim | Verdict | Basis |
|---|---|---|
| No specific figure attributed to us in the citing sentence | **unverifiable (nothing to check)** | Reference-list citation, not a figure attribution. |

---

## NOT added — reviewed and excluded (2026-10-26)

- **intraday.my** — https://intraday.my/2026/dana-bitcoin-berundur-xrp-tunggu-perubahan-penting
  (71 visits, Oct 19-25 window). The only `xrpldashboard.com/amendments`
  href in the body is a bare anchor with no visible text
  (`<a href="...amendments"><span>&nbsp;</span></a>`) immediately after a
  sentence about the upcoming XRPL feature — no naming sentence, no
  "according to" credit, no visible link text at all. Does not meet the
  "real body citation" bar (not even `link only` in the strict sense —
  there's no reader-visible citation, just an orphaned href). Logging here
  rather than adding to the dated citation list above.

---

## 2026-09-01 · Agentic Tribune · (no byline)

- **URL**: https://agentictribune.com/article/20260901-500-million-xrp-unlocked-on-sept-1-was-routine-ripple-escrow-release-trackers-show
- **What was cited**: xrpldashboard "showed Ripple escrow accounts aligned
  with a Sept. 1, 2026, monthly unlock schedule and listed a Ripple escrow
  account with roughly 500 million XRP as liquid, or unlocked." The article
  also states it could not find the Sept 1 `EscrowFinish` transaction hash.
- **Cited landing page**: /cold-storage
- **Fetch date claimed**: 2026-09-01 (hour unspecified)
- **Found via**: one human deep-link referrer in the 2026-10-26..11-01
  traffic window (1 visitor). Only article-shaped referrer in that window.
- **Classification**: **AI-generated outlet** — machine-written aggregator,
  no byline. Sourced attribution (names us in body as the source of the
  escrow figures), not link-only. Treat as coverage for record-keeping, not
  as an editorial endorsement.
- **Verified**: **partial** — our numbers were right; two of the article's
  own claims are wrong (below).

### Verification (2026-11-01)

Escrow facts read from the full-history witnesses (`s2-clio.ripple.com`
genesis-to-tip, cross-checked against `xrplcluster.com`), because our own
node's rolling window does not reach September.

| Claim | Verdict | Basis |
|---|---|---|
| Our page showed escrow accounts aligned with a Sept 1, 2026 monthly unlock | **confirmed** | The unlock is real and on-schedule: three `EscrowFinish` in ledger **106677549**, all at **2026-09-01 00:00:10 UTC (2026-08-31 20:00:10 EDT)**, submitter `rPw6JAdM9BGwH4y4LxJQBDybaGNhFLCspU`, totalling exactly **1,000,000,000 XRP** — `BBEE8110264337E2C469F36A3E1F5A0CC4C6F8E3C74EDDF281C78C83D6C7833D` (500,000,000 XRP, owner `r9NpyVfLfUG8hatuCCHKzosyDtKnBdsEN3` = Ripple Escrow #01), `77320AB230617FB014B48DF01BBEBD81AEBE8BB7756AF95B79933B700C45FC53` (400,000,000 XRP, owner `rMhkqz3DeU7GUUJKGZofusbrTwZe6bDyb1` = Ripple Escrow #20) and `42AFB95FA661CDAA064BCED694BACC8B72768C4692E032CC981A922D30EE260B` (100,000,000 XRP, same owner). Note the ET/UTC trap: a "Sept 1" monthly unlock lands at 00:00 UTC, i.e. the **evening of Aug 31 in ET**. |
| "a Ripple escrow account with roughly 500 million XRP as liquid" | **partial — right number, wrong side of the release** | ~500M was the **pre-release** liquid balance, not what the page showed on Sept 1. At ledger 106677548 (immediately before): Escrow #01 liquid **500,000,208.05 XRP** with 1 escrow object holding 500,000,000; Escrow #20 liquid **500,000,207.23** with 2 objects holding 500,000,000. At 106677550 (immediately after) both read liquid **1,000,000,208.05** and **1,000,000,207.23** with **zero** escrow objects. So for all of Sept 1 ET our page showed ~**1.0 billion** liquid in each of two accounts, ~2.0B across the cohort — not ~500M. |
| Our page mislabelled unlocked XRP as locked | **n (not what the page does)** | `cold_storage.html` renders the two quantities separately and always has: a `XRP locked` hero computed from `account_objects(type=escrow)`, and a distinct line `Liquid balance on these accounts: N XRP (unlocked but not yet swept)` from `account_info`. The footer states the data path explicitly. On Sept 1 the locked figure for #01/#20 was correctly **0** and the liquid figure correctly ~1.0B each. |
| "could not find the Sept 1 EscrowFinish transaction hash" | **n — the transactions exist** | All three hashes above are `tesSUCCESS` and `validated=true` on two independent full-history witnesses. The 500M release the headline is built on is `BBEE8110264337E2C469F36A3E1F5A0CC4C6F8E3C74EDDF281C78C83D6C7833D`. |
| The four Whale Alert hashes the article cites as evidence | **n — none are from Sept 1** | Every one resolves to an `EscrowFinish` from a **different month** of 2026: `9A4CF2EE8CE7033B6F23D26811ADB5991B1CF3D4900ECB45BAD66E674ED4CAB5` = 2026-01-01 00:00:10 UTC (ledger 101257406); `0148984927A70D088544C950259397D98909B7AC8A560186F70F5427FEB6EDA1` = 2026-03-01 00:00:21 UTC (102562368); `4CA43FBFDA69000CC1A1763A5C5504BFDB7C796FB13C16F3FB60EEC77F49A846` = 2026-04-01 00:00:10 UTC (103252856); `DC44AE742ADA1CB3B57A8AC2DBDFCAB7674644972D61881DCA9AB4C99F67AA0B` = 2026-06-01 00:00:11 UTC (104615299). The article's evidence base for the Sept 1 event is four earlier monthly unlocks. |
| Re-escrow by Ripple the same day | **corrected 2026-11-01 — re-escrow DID occur** | This row previously read "none found", because it checked only Escrow #01, Escrow #20 and `riPpLEAafgiwoQB3gyVDghMTYGvcnzx47`. Re-checked across the whole `category=ripple` cohort: Ripple re-escrowed **700,000,000 XRP** on 2026-09-01 UTC in two `EscrowCreate` transactions — `3111744D5FCF4EBA1573CB0AD1AE93A6F228DDE50A830D140B185A4559BBF17A` (200,000,000 XRP, owner `rNASJdZjY9dToHnNURi3HAUku3duPwbtD1` = Ripple Escrow #08, 18:11:30 UTC) and `6D44BFB50E4115463C45046E6A503A3A453745C34546DD05E105A3CC130CB05C` (500,000,000 XRP, owner `rU9qmGM4Y6WWDhiNzkwVKBwwatcoE7YL1T` = Ripple Escrow #09, 18:13:31 UTC). So against 1,000,000,000 XRP released, the cohort's **net released for Sept 2026 was 300,000,000 XRP** — the earlier "the full 1,000,000,000 XRP stayed liquid" framing is withdrawn as a cohort-level statement. Neither `EscrowCreate` came from #01 or #20, so the per-account liquid balances recorded below for those two accounts are unaffected and remain correct. **Lesson:** a re-escrow check scoped to the accounts that released is not a check on whether Ripple re-escrowed. |

### Our own record for 2026-09-01

- `historical_account_snapshots` for `2026-09-01` holds Escrow #01 at
  **1,000,000,208.05 XRP** and Escrow #20 at **1,000,000,207.23 XRP** —
  byte-for-byte agreement with the witness read at ledger 106680605, the
  validated ledger recorded in that day's signed snapshot.
- `signed_snapshots/2026-09-01.json` carries 12 metrics and **no**
  escrow/cold-storage metric, so the signed chain does not independently
  attest the escrow figures for that date; the account history and the
  witnesses do.
- Sourcing caveat: `/cold-storage` only became DB-backed (walker +
  `cold_storage_snapshot`) on **2026-09-03**. On Sept 1 the route still
  fetched live via `account_info` / `account_objects` through
  `xrpl_client`, so no stored copy of the rendered page exists.

### Archive
- Private copy: `press_archive/2026-09-01_agentic-tribune-article-20260901-500-million-xrp/`
  — `page.html` (30,062 B) + `readable.txt` (4,282 B) + `meta.json`, HTTP
  **200**, fetched 2026-11-01. Row appended to `_index.json`; folder
  mirrored to DockVault. **Private record only — never republished; the
  outlet was not contacted.**
- Wayback: `web/20261101222122` (snapshot 2026-11-01 22:21:22 UTC). Save
  Page Now returned HTTP 429 during the archive run — the documented
  rate-limit — and `_wayback_retry.sh` resolved the snapshot afterwards.
- **Our own page is still unarchived for that date**: no Wayback capture of
  `/cold-storage` exists for the Sept 1 window (CDX for 2026-08-20..09-10
  returned zero captures). The Sept 1 page state in the table above is
  therefore reconstructed from `historical_account_snapshots` plus the
  full-history witnesses, not from an archived render.
- Verbatim us-mention, from the archived body: "Separately, xrpldashboard
  showed Ripple escrow accounts aligned with a Sept. 1, 2026, monthly
  unlock schedule and listed a Ripple escrow account with roughly 500
  million XRP as liquid, or unlocked. Still, the sourced research did not
  independently locate a public block-explorer page identifying the
  specific Sept. 1 EscrowFinish transaction hash for this event."
- No byline: the page carries no `ld+json` article block and no author
  field — consistent with the AI-generated-outlet classification.

### Referrer trail
- 1 human deep-link referrer from this article in 2026-10-26..11-01. First
  and only appearance of `agentictribune.com` in `page_views`.

---

## 2026-11-06 · Coinpaper · Marcus Hale

- **URL**: https://coinpaper.com/38426/xrpl-lending-protocol-reaches-60-validator-support-still-below-80-activation-threshold
- **Headline**: "XRPL Lending Protocol Reaches 60% Validator Support, Still
  Below 80% Activation Threshold" — the article's `<h1>`, and identical to
  its `og:title`. The URL slug matches this too.
- **Note on `<title>`**: the HTML `<title>` tag is a shorter, different
  string — "XRPL Lending Protocol Hits 60% Validator Support" — which omits
  the "still below 80%" qualifier. Quote the `<h1>`/`og:title` as the
  headline; the `<title>` tag is not it. Both are preserved in the archived
  `page.html`.
- **What was cited**: LendingProtocol at **21/35 validators (60%)** with
  **29 needed**, and SingleAssetVault at **23 (65.7%)**.
- **Cited landing page**: /amendments/2026-11-06 (our dated permalink)
- **Fetch date claimed**: article dated 2026-11-06
- **Found via**: the single news-host referrer in the 2026-11-08 UTC traffic
  window (1 visitor, SG, not a bot, 14:03:44 UTC). Referrer header carried
  the full article path, not just the host.
- **Classification**: bylined crypto outlet. Sourced attribution — names our
  dated amendments permalink as the source of the vote figures.
- **Verified**: **partial** — two of three figures match our signed data
  exactly; the "29 needed" threshold does not.

### Verification (2026-11-09)

Read from `signed_snapshots/2026-11-06.json`, the signed leaf for the cited
date: metric `amendments_block`, `as_of_iso 2026-11-06T02:00:08Z`,
`unl_source vl.ripple.com`, `responding_node_source own_node`. So the cited
figures are attested by the signed chain, not just reconstructed.

| Claim | Verdict | Basis |
|---|---|---|
| LendingProtocol 21/35 validators | **confirmed** | `per_amendment.LendingProtocol.network_votes` = `count 21`, `validations 35`, `enabled false`, amendment hash `565B90CA1AB2B9D42208ED10884188C64F9E19083DECB9634AAF06EB03299509`. |
| LendingProtocol at 60% | **confirmed** | 21/35 = 60.0% exactly. |
| SingleAssetVault 23 (65.7%) | **confirmed** | `per_amendment.SingleAssetVault.network_votes` = `count 23`, `validations 35`; 23/35 = 65.714%, which rounds to the cited 65.7%. Amendment hash `81BD2619B6B3C8625AC5D0BC01DE17F06C3F0AB95C7C87C93715B87A4FD240D8`. |
| "29 needed" for activation | **confirmed — and OUR figure was the wrong one** | Corrected 2026-11-15 (this entry previously graded it "n — our page published 28"; that verdict was backwards). Coinpaper's 29 is right and matches rippled. rippled 3.2.0 `include/xrpl/protocol/SystemParameters.h:59` defines `kAmendmentMajorityCalcThreshold` as `std::ratio<80, 100>`, and `AmendmentSet::passes()` returns `it->second > threshold_` — strictly greater, with `>=` only in the single-trusted-validation exception. So the 80% line for 35 validators is `(35*80)/100 = 28` and activation needs **29**; 28 loses. Confirmed on-ledger by PermissionDelegationV1_1, which sat at 28/35 and LOST its majority at flag ledger 107181569 on 2026-09-23. Our `/amendments` page had already been corrected to "needs 29 of 35" on 2026-09-25, but the signed-leaf builder was never updated, so all 54 leaves dated 2026-09-22..2026-11-15 recorded `threshold 28` with `threshold_display "28/35"` — the 80% line presented as the bar. The reporter read our leaf-backed permalink and corrected our number rather than repeating it. **Our error, not theirs.** Fixed forward-only on branch `amendment-needed-count`: anchored leaves are never rewritten and still verify; schema 6 leaves carry a derived `votes_needed`, and the dated pages render the needed count with a note naming the line they came from. |

### Archive
- Private copy: `press_archive/2026-11-06_coinpaper-38426-xrpl-lending-protocol-reaches-60/`
  — `page.html` (318,199 B) + `readable.txt` (5,512 B) + `meta.json`, HTTP
  **200**, fetched 2026-11-09T15:28:52-0500. Row appended to `_index.json`
  (32 rows); folder mirrored to DockVault. **Private record only — never
  republished; the outlet was not contacted.**
- Wayback: Save Page Now returned HTTP **429** during the archive run — the
  documented rate-limit — and `_wayback_retry.sh` was launched to resolve the
  snapshot afterwards. **PENDING** at time of writing.
- Note on the archiver: `_archive_article.py` writes the folder but does not
  touch `_index.json`; the index row is a separate step. A folder without an
  index row is invisible to `_wayback_retry.sh`, which iterates the index.

## 2026-11-11 · CoinGape · (byline not captured)

- **URL**: https://coingape.com/xrp-news-ripples-xrp-ledger-lending-system-nears-approval-with-seven-more-validator-votes-needed/
- **What was cited**: "XRP Ledger's LendingProtocol has secured 22 validator
  votes, leaving seven more needed for network approval." "SingleAssetVault
  has received 23 validator votes, while the related LendingProtocolV1_1
  amendment currently holds 22 votes." "XRP Ledger lending amendments
  require 29 validator votes maintained for 14 consecutive days."
- **Cited landing page**: /amendments/2026-11-11
- **Fetch date claimed**: 2026-11-11

### Verification (2026-11-18)

| Claim | Verdict | Basis |
|---|---|---|
| LendingProtocol 22 votes | **y** | Our signed leaf 2026-11-11: `LendingProtocol count=22 validations=35 threshold=28`. |
| SingleAssetVault 23 votes | **y** | Same leaf: `SingleAssetVault count=23 validations=35`. |
| LendingProtocolV1_1 22 votes | **y** | Same leaf: `LendingProtocolV1_1 count=22 validations=35`. |
| "seven more needed" / 29 required for 14 days | **y** | 22 + 7 = 29, which is the activation bar: rippled's threshold is `max(1, trusted*80/100)` = 28 for 35 validators and `AmendmentSet::passes()` requires **strictly greater**, so 29 is needed and 28 loses. This matches what /amendments has displayed since its 2026-09-25 correction. |

Note on our own record: the leaf for this date carried
`threshold_display "28/35"` — rippled's raw 80% line, not the activation bar.
The **page** has said "needs 29 of 35" since 2026-09-25; only the signed
leaves were wrong. That leaf defect was fixed on 2026-11-15 and the first
corrected (v6) leaf is dated 2026-11-16. CoinGape's 29 is consistent with
the page they cited.

## 2026-10-18 · Coindoo · (byline not captured)

- **URL**: https://coindoo.com/xrpls-cleanup-votes-spare-lending-short/
- **What was cited**: "The XRPL Dashboard's October 18 snapshot showed 29 of
  35 monitored validators backing fixCleanup3_4_0." "The line sits at 29
  because the rule needs strictly more than 80% of trusted validators, so 28
  of 35 isn't enough, the dashboard notes."
- **Cited landing page**: /amendments/2026-10-18
- **Fetch date claimed**: 2026-10-18

### Verification (2026-11-18)

| Claim | Verdict | Basis |
|---|---|---|
| fixCleanup3_4_0 at 29 of 35 on Oct 18 | **y** | Our signed leaf 2026-10-18: `fixCleanup3_4_0 count=29 validations=35 threshold=28`. |
| "needs strictly more than 80%, so 28 of 35 isn't enough" | **y** | Correct reading of rippled's rule, and of what /amendments displays since 2026-09-25. |

## 2026-10-24 · AD-DOGE · (byline not captured)

- **URL**: https://ad-doge.com/blog/xrp-ledger-fix-upgrade-faces-november-4-earliest-activation-after-vote-reset
- **What was cited**: "At the XRPL Dashboard's October 24, 07:09 UTC
  snapshot, 32 of 35 trusted validators supported the amendment, or 91[%]."
- **Cited landing page**: /amendments
- **Fetch date claimed**: 2026-10-24 07:09 UTC

### Verification (2026-11-18)

| Claim | Verdict | Basis |
|---|---|---|
| 32 of 35 trusted validators (91%) | **y** | Our signed leaf 2026-10-24: `fixCleanup3_4_0 count=32 validations=35`. 32/35 = 91.4%. |
| The "07:09 UTC" snapshot time | **unverifiable** | We sign **one leaf per day**; the 2026-10-24 leaf is stamped `as_of_unix=1792803607` = **01:00:07 UTC**. No intraday state is archived, so whether the page read 32/35 specifically at 07:09 UTC cannot be reconstructed from our records. The count is confirmed for that date; the hour is not. |

**Overall: partial** — the figure is confirmed against the correct day's
leaf, the quoted timestamp is not verifiable from anything we keep.


## Archive index (private local copies + Wayback)

Started 2026-09-27 (Charlie). Every article referenced above has a private
local copy — full `page.html` + `readable.txt` — under
`~/xrpl_test_private_triage/press_archive/<dir>/`, mirrored to DockVault.
**Private records only — never republished; no outlet contacted.** Wayback
column: a `web.archive.org` snapshot; `PENDING` = Save Page Now retry loop
running (their API was rate-limiting on 2026-09-27; `_wayback_retry.sh`
re-resolves and updates `_index.json`). Regenerate with
`python3 press_archive/_wayback_save.py`.

**Slow pass, 2026-11-18 23:47 UTC** (`press_archive/_wayback_slow_pass.py`):
90 s between saves, hard stop at the first 429, and a row is accepted only on
a final 200 at a `/web/<14-digit>/` URL **after** re-fetching that snapshot and
getting 200. URLs came from each stored page's own `<link rel=canonical>` /
`og:url` or from a `page_views` referrer whose path matches the dir, then
host-validated — never slug token-matching. The Yahoo Finance row's canonical
points at `thestreet.com` (syndication origin), so its `finance.yahoo.com`
URL was used instead. Result: 1 verified, 2 attempted-and-unverified,
8 not attempted because the pass stopped at the first 429, 1 unrecoverable.

| Date | Outlet | Archive dir (under press_archive/) | HTTP | Wayback |
|---|---|---|---|---|
| 2026-08-28 | AllAboutXRP | `2026-08-28_allaboutxrp-news-xrpl-fixcleanup3-3-0-majority-a` | 200 | web/20261118221310 |
| 2026-09-01 | Agentic Tribune (AI-generated) | `2026-09-01_agentic-tribune-article-20260901-500-million-xrp` | 200 | web/20261101222122 |
| 2026-09-18 | CryptoSlate | `2026-09-18_cryptoslate-xrpls-new-lending-tool-could-lock-up` | 200 | web/20260920071642 |
| 2026-09-18 | amznusa.com (aggregator) | `2026-09-18_amznusa-com-aggregator-xrpls-new-lending-tool-co` | 200 | web/20261101222322 |
| 2026-09-19 | CoinDesk (Sep19) | `2026-09-19_coindesk-sep19-tech-2026-09-19-ripple-says-asset` | 200 | web/20260927210216 |
| 2026-09-19 | Coinwelt (DE) | `2026-09-19_coinwelt-de-news-xrp-ledger-batch-v11-atomare-za` | 200 | web/20261118221537 |
| 2026-09-20 | Blockonomi | `2026-09-20_blockonomi-xrp-ledger-batch-v1-1-nears-activatio` | 200 | web/20261101222511 |
| 2026-09-20 | WordUp News (Oct5 delegation) | `2026-09-20_wordup-news-oct5-delegation-cryptocurrency-xrp-l` | 200 | PENDING (slow pass 2026-11-18: save returned 520 and no snapshot resolved — throttling, retry needed; not evidence of no archive) |
| 2026-09-20 | WordUp News (Revolut off-topic) | `2026-09-20_wordup-news-revolut-off-topic-cryptocurrency-rev` | 200 | PENDING (slow pass 2026-11-18: snapshot candidate 20260927210129 found but the verification re-fetch returned 429 — unverified, so not accepted; this 429 stopped the pass) |
| 2026-09-21 | Coin Insider | `2026-09-21_coin-insider-news-ripple-says-asset-managers-are` | 200 | web/20261118221924 |
| 2026-09-21 | UseTheBitcoin | `2026-09-21_usethebitcoin-news-xrp-ledger-batch-v1-1-gains-i` | 200 | web/20261118222028 |
| 2026-09-22 | Crinance | `2026-09-22_crinance-xrpl-fixes-critical-pre-mainnet-flaw-bu` | 200 | web/20261118222110 |
| 2026-09-23 | Blockto | `2026-09-23_blockto-news-xrp-ledger-sets-new-date-for-featur` | 200 | web/20261118222230 |
| 2026-09-23 | CoinDesk (Sep23) | `2026-09-23_coindesk-sep23-tech-2026-09-23-xrp-ledger-retrie` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-09-23 | Cryptomaan (NL) | `2026-09-23_cryptomaan-nl-nieuws-xrp-ledger-permission-deleg` | 200 | web/20261118222338 |
| 2026-09-24 | TheStreet | `2026-09-24_thestreet-crypto-markets-xrp-ledger-eyes-an-octo` | 403 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-09-24 | Yahoo Finance (TheStreet syndication) | `2026-09-24_yahoo-finance-thestreet-syndication-markets-cryp` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-09-25 | New Economy (JP) (one citation; dirs `2026-09-24_` + `2026-09-25_new-economy-jp-posts-610604` are two captures of the same URL) | `2026-09-25_new-economy-jp-posts-610604` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-10-24 | crypto.news · #21 | `2026-10-19_crypto-news-xrp-ledger-bug-fix-lending-validator` | 200 | PENDING (no recoverable URL: no canonical/og:url in archive, no crypto.news article referrer) |
| 2026-10-24 | Analytics Insight · #20 | `2026-10-09_analytics-insight-news-xrp-ledger-activates-perm` | 200 | web/20261009133217 |
| 2026-10-24 | Analytics Insight · #19 | `2026-09-25_analytics-insight-news-xrp-ledger-stablecoin-mar` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-10-20 | New Economy (JP) · #17 | `2026-09-28_new-economy-jp-posts-611538` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-10-20 | New Economy (JP) · #18 | `2026-10-13_new-economy-jp-posts-616034` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-10-22 | Blockonomi (statistics 2026) · #22 | `2026-10-22_blockonomi-xrp-ledger-statistics-2026-how-paymen` | 200 | PENDING (2027-01-02: `archive.org/wayback/available` returned `archived_snapshots: {}` — no snapshot exists yet; save not confirmed, retry needed. Not evidence of no archive.) |
| 2026-09-27 | WordUp News (upgrade delayed 10 days) | `2026-09-27_wordup-news-cryptocurrency-ripple-news-xrp-ledge` | 200 | PENDING (not attempted — stopped at first 429, slow pass 2026-11-18) |
| 2026-09-25 | U.Today (Batch reset, quoting @Vet_X0) — source for /amendments/how-it-works | `2026-09-25_u-today-batch-reset-quoting-vet-x0-xrp-batch-upg` | 200 | web/20260927093235 |
| 2026-10-26 | TronWeekly | `2026-10-26_tronweekly-xrp-ledger-releases-version-3-4-0-wit` | 200 (via curl recovery) | web/20261101222953 |
| 2026-10-26 | Blockvoz | `2026-10-26_blockvoz-xrp-ledger-delegacion-permisos-bancos-s` | 200 (via curl recovery) | web/20261009234139 |
|
| 2026-10-26 | New Economy (JP) #616034 | `2026-10-26_new-economy-jp-616034-posts-616034` | 200 (via curl recovery) | web/20261013082332 |
| 2026-11-06 | Coinpaper · Marcus Hale | `2026-11-06_coinpaper-38426-xrpl-lending-protocol-reaches-60` | 200 | web/20261109202828 |
| 2026-11-11 | CoinGape (lending nears approval) | `2026-11-18_coingape-lending-nears-approval-seven-more-votes` | 200 | web/20261118213901 |
| 2026-10-18 | Coindoo (cleanup votes, lending short) | `2026-11-18_coindoo-xrpl-cleanup-votes-spare-lending-short` | 200 | web/20261118214023 |
| 2026-10-24 | AD-DOGE (fix upgrade, Nov 4 earliest) | `2026-11-18_ad-doge-fix-upgrade-nov-4-earliest-after-vote-reset` | 200 | web/20261118214150 |

Machine-readable index: `press_archive/_index.json`. Archiver:
`press_archive/_archive_article.py` (stdlib-only fetch → HTML + readable text
+ Wayback lookup/save).

