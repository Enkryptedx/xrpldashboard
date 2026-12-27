"""SEOkicks is excluded from human counts, and labelled rather than UNLISTED.

WHY. The 2026-12-27 traffic review (Dec 25 08:00 -> Dec 27 08:00 ET vs the
48h before) found SEOkicks sitting INSIDE the human set. Sized read-only
all-time via jj_ro on 2026-12-27:

    SEOkicks   1,675 rows total -- is_bot=TRUE 90, is_bot IS NULL 1,585
               NULL rows by ET day: 2026-12-25 869, 2026-12-26 653,
                                    2026-09-21 63
               In the human set for the review window:
               1,522 pv / 5 visitor hashes / 1,210 distinct paths
               Top paths: /contact 180, /check 90, then a long
               /amendments/<name> tail at ~4 each

THIS ONE IS NOT LABELING-ONLY. Every earlier addition to
KNOWN_BOT_UA_FRAGMENTS (#292 ExaSearchBot/ShapBot/stylecrawl-pilot, #296
RiverBot/SpiderLing/pircrawl/KakaoBot, the 2026-10-26 and 2026-12-08 pairs)
was cosmetic: those crawlers were already is_bot=TRUE, so they contributed
0 human pageviews and 0 human visitors. SEOkicks was NOT stamped. Its 1,522
pageviews were 19% of the window's raw human pageview total and had to be
subtracted mid-report (7,919 -> 6,388 human pv). Unique visitors moved only
5,217 -> 5,204, because the entire cluster is 5 visitor hashes -- which is
exactly why a pageview-weighted leak can hide behind a healthy-looking
visitor count.

WHY THE WRITER MISSED IT. page_view_classification_meta.last_classified_ts
was already PAST those rows when they were sized, so this is a real
classifier gap, not writer lag. (Contrast KakaoBot's 19 rows in #296 and
ExaSearchBot's 6 in #292, which were both lag and needed no fix.) The UA
carries no "bot" or "crawl" token, so neither the behavioural is_bot_writer
nor the not-bot-UA clause's bot-shaped-UA hints excluded it.

Hermetic: imports the modules and calls the real predicates. No DB, no
network. The row counts above are documentation; the assertions below run
against the real observed UA string.
"""
from __future__ import annotations

import pytest

import agent_tier_rate_limit as atrl
import public_analytics_filters as paf

# The exact User-Agent as observed in page_views, 2026-12-25 -> 2026-12-27.
SEOKICKS_UA = (
    "Mozilla/5.0 (compatible; SEOkicks; "
    "+https://www.seokicks.de/robot.html)"
)

# A real reader UA from the same window, used as the control throughout: the
# change must not widen to ordinary browsers.
READER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
)


def _excluded_by_not_bot_ua(user_agent: str) -> bool:
    """Mirror the semantics of sql_not_bot_ua_clause() for one UA.

    The clause is a NOT(...) over case-insensitive substring matches against
    SELF_PROBE_UA_FRAGMENTS + KNOWN_BOT_UA_FRAGMENTS. A row is kept as human
    only when none of them match, so "excluded" == some fragment matches.
    """
    ua = (user_agent or "").lower()
    fragments = (
        paf.SELF_PROBE_UA_FRAGMENTS + paf.KNOWN_BOT_UA_FRAGMENTS
    )
    return any(f.lower() in ua for f in fragments)


# ---------------------------------------------------------------- the leak


def test_seokicks_is_a_known_bot_fragment():
    assert "SEOkicks" in paf.KNOWN_BOT_UA_FRAGMENTS


def test_the_observed_ua_drops_out_of_human_counts():
    """THE DISCRIMINATING CASE.

    This is the assertion that fails against pre-change code: before the
    fragment was added, no entry in either tuple matched this UA, so the
    clause kept all 1,522 pageviews as human.
    """
    assert _excluded_by_not_bot_ua(SEOKICKS_UA), (
        "SEOkicks UA still passes the not-bot-UA clause, so its rows are "
        "still counted as human pageviews"
    )


def test_the_generated_sql_clause_names_seokicks():
    """The clause is what every human count actually runs, so the fragment
    has to reach the rendered SQL and not just the tuple."""
    clause = paf.sql_not_bot_ua_clause("p")
    assert "seokicks" in clause.lower()


def test_the_leak_closes_at_query_time_for_existing_rows():
    """Forward-only stamping does NOT gate this fix.

    is_bot stays NULL on the 1,585 historical rows, but the human predicate
    applies the UA clause at query time, so those rows leave human counts
    immediately. This pins that the exclusion does not depend on is_bot.
    """
    clause = paf.sql_not_bot_ua_clause("p")
    assert "is_bot" not in clause, (
        "the not-bot-UA clause must not reference is_bot; the caller ANDs "
        "is_bot IS NULL separately, and this fix must work on rows the "
        "writer never stamped"
    )


@pytest.mark.parametrize(
    "case_variant",
    ["SEOkicks", "seokicks", "SEOKICKS", "SeoKicks"],
)
def test_matching_is_case_insensitive(case_variant):
    """The fragment is matched as a case-insensitive substring, so a UA
    casing change by the operator cannot reopen the leak."""
    ua = f"Mozilla/5.0 (compatible; {case_variant}; +https://example/)"
    assert _excluded_by_not_bot_ua(ua)


def test_a_real_reader_is_not_excluded():
    """Control: the change must not widen to ordinary browsers."""
    assert not _excluded_by_not_bot_ua(READER_UA)


# ------------------------------------------------------- the labelling half


def test_seokicks_is_in_the_label_source():
    """A CRAWLER_BUCKETS entry alone is inert -- the label it keys on is
    never produced without an AI_CRAWLER_UA_SUBSTRINGS entry."""
    assert "seokicks" in atrl.AI_CRAWLER_UA_SUBSTRINGS


def test_seokicks_has_a_bucket():
    assert atrl.CRAWLER_BUCKETS.get("seokicks") == "search-seo"


def test_the_real_ua_classifies_end_to_end():
    """Both halves together, through the real classifier."""
    label = atrl.classify_ai_crawler(SEOKICKS_UA)
    assert label == "seokicks"
    assert atrl.bucket_for(label) == "search-seo"


def test_seokicks_is_in_BOTH_dicts():
    """The pairing invariant this suite exists for. stylecrawl-pilot is the
    live proof of the inverse: a KNOWN_BOT fragment since 2026-12-07 that
    still read as UNLISTED until it was given both halves."""
    assert "seokicks" in atrl.AI_CRAWLER_UA_SUBSTRINGS
    assert "seokicks" in atrl.CRAWLER_BUCKETS


def test_seokicks_is_not_filed_as_an_answer_engine():
    """Its operator declares a backlink/SEO index crawler, not an answer
    engine -- filing it under ai-answer would inflate that metric."""
    assert atrl.CRAWLER_BUCKETS["seokicks"] != "ai-answer"


def test_no_earlier_fragment_shadows_seokicks():
    """AI_CRAWLER_UA_SUBSTRINGS returns on FIRST match, so an earlier
    seo-bearing fragment would relabel these rows. Checked 2026-12-27: the
    only other one is 'dataforseobot', which cannot match 'seokicks'."""
    ua = SEOKICKS_UA.lower()
    matches = [f for f in atrl.AI_CRAWLER_UA_SUBSTRINGS if f in ua]
    assert matches == ["seokicks"], (
        f"expected 'seokicks' to be the only matching fragment, got {matches}"
    )


# ----------------------------------------------- regressions / scope pins


def test_kakaobot_is_deliberately_NOT_a_known_bot_fragment():
    """DO NOT 'FIX' THIS.

    The 2026-12-27 review initially read KakaoBot as 1,833 unlabeled rows.
    That figure was measured against KNOWN_BOT_UA_FRAGMENTS, which governs
    HUMAN COUNTS -- not against the bucket dicts, which govern LABELLING.
    KakaoBot is absent from this tuple by design: all 1,833 of its rows are
    is_bot=TRUE, so it contributes 0 human pageviews and there is no leak to
    close. #296 labelled it correctly and completely; the daily report buckets
    it as search-seo. Adding it here would be cosmetic churn on a crawler that
    is already fully handled.
    """
    assert not any(
        f.lower() == "kakaobot" for f in paf.KNOWN_BOT_UA_FRAGMENTS
    )
    assert "kakaobot" in atrl.AI_CRAWLER_UA_SUBSTRINGS
    assert atrl.CRAWLER_BUCKETS["kakaobot"] == "search-seo"


def test_the_existing_known_bot_fragments_were_not_disturbed():
    for fragment in (
        "TalarionSearchBot",
        "ibou-search",
        "stylecrawl-pilot",
        "DataForSeoBot",
    ):
        assert fragment in paf.KNOWN_BOT_UA_FRAGMENTS


def test_the_existing_buckets_were_not_disturbed():
    for fragment, bucket in (
        ("exasearchbot", "search-seo"),
        ("kakaobot", "search-seo"),
        ("riverbot", "training"),
        ("spiderling", "scraper"),
        ("woxasearch", "search-seo"),
    ):
        assert atrl.CRAWLER_BUCKETS[fragment] == bucket
