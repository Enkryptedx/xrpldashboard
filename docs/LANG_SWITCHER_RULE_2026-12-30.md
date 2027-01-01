# /lang switcher-only fetcher rule — 2026-12-30

Record for v6 behavioural rule 5 (`LANG_SWITCHER_PATH_PREFIX` in `db.py`).
Owner approved 2026-12-30; proposal raised and parked 2026-12-16.

## The public annotation (approved wording goes live with this change)

This is the dated annotation that sits with the published series. Charlie's
ruling 2026-12-16, unchanged: **dated annotation, no restatement.** Figures
published before the date keep their values.

> From 2026-12-30, single-pageview visitors whose entire history is one
> no-referrer hit on the `/lang/<code>` locale switcher are classified as
> automated and excluded from human counts. Figures before that date are
> unchanged and include them. The switcher-only shape grew from about
> 290 matches a month in October–November to about 350 a day in December, so
> day-over-day comparisons spanning this date show a step down of roughly
> 14% of visitors that is a definition change, not a traffic change.

Two deliberate differences from the 2026-12-16 draft of this paragraph:

- **"roughly 14%"**, not "14–16%". Measured at go-time over Dec 24–29:
  −343, −351, −398, −353, −340, −350 against daily human visitor lines of
  2,485 / 2,355 / 2,533 / 2,376 / 2,401 / 2,411. That is 13.8%–15.7%, and
  14% is the honest round number for the recent run rather than the top of
  the draft's range.
- The date is stated as the rule's own effective date, not "2026-12-__".

## Why forward-only

December alone was ~83% of all matches — a ~16x step change, not drift.
Applying the rule retroactively would rewrite the most recently published
numbers hardest, including the daily human figures reported on 2026-12-16 and
again on 2026-12-30. Existing rows keep their `is_bot` values.

**Reversibility, stated precisely.** `page_view_bot_hashes` is a diff-based
sync, so reverting the arm and re-running emits `removed=<n>` and un-tags
cleanly. The writer separately re-stamps matched rows' `is_bot` to TRUE, and
**removing a hash does NOT return those rows to NULL** — that second half
needs its own explicit update. Do not call a run reversible without saying
which half.

## Go-time sizing (2026-12-30, read-only via `jj_ro`)

Re-derived at go-time. The 2026-12-16 proposal figures (6,358 hashes /
−5,356 human) are **superseded** — the actor kept running for 14 more days
and the match set nearly doubled.

| | |
|---|---|
| Writer match (what `added=` will equal) | **11,471** visitor hashes |
| Of those, already `is_bot=TRUE` | **1,335** |
| Human visitors removed, all-time | **−10,135** of 137,082 = **−7.39%** |
| Human pageviews removed, all-time | **−9,711** of 207,971 = **−4.67%** |
| Width check — shape violations | **0** ✅ |
| Width check — off-scope paths | **0** ✅ |

`added=` exceeding the human-filtered impact is expected and is the 1,335
already-tagged visitors; a correct run must not be read as over-matching.

Per ET day the rule removes ~340–400 human visitors. On the 72h window
reported to the owner on 2026-12-30 it moves visitors 7,167 → 6,114
(−14.7%) and pageviews 8,620 → 7,597 (−11.9%).

## Scope deliberately NOT taken

A **second, larger** population exists and is excluded by owner ruling: in the
2026-12-16 sizing, 5,977 visitors / 8,361 pv with an **own-site referrer** but
still no other pageview. An own-site referrer is exactly what a genuine
switcher click looks like, so scoping a rule over it risks real users.

**Every share above is therefore a FLOOR on this actor's footprint, not its
extent.**

## Dated backup before the first forward run

Required by the owner, 2026-12-30: take a dated backup of the two tables the
first forward run mutates **before** that run, so the pre-rule state is
recoverable independently of the diff semantics above.

```bash
~/.openclaw/workspace/scripts/backup_is_bot_pre_rule.sh
```

It writes `page_view_bot_hashes` and the `is_bot` column's matching row ids to
`/Volumes/DockVault/is_bot_pre_lang_rule_<YYYYMMDD>/` with a `SHA256SUMS.txt`,
read-only via `jj_ro`, and refuses if that dated directory already exists.

## Verification trail

Every read went through `~/.openclaw/workspace/scripts/jj_query.sh` as the
`jj_ro` SELECT-only role. No owner credentials. Nothing was written to the DB
by the sizing or the dry run.
