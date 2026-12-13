"""Three self-declaring crawlers are labelled, not dumped in UNLISTED.

WHY. The 2026-12-13 traffic review found UNLISTED dominated by our own
homepage auto-refresh polls plus three crawlers that announce themselves:

    ExaSearchBot      22,621 hits / 18,964 visitor hashes /   946 paths
                      2026-09-08 -> 2026-12-13, declares crawler.exa.ai
    ShapBot            8,800 hits /    327 visitor hashes / 1,056 paths
                      2026-06-20 -> 2026-12-13, name + version only
    stylecrawl-pilot   1,110 hits /      1 visitor hash   /   866 paths
                      single day 2026-12-07, berkeley.edu contact address

LABELING ONLY -- every row of all three was ALREADY is_bot=TRUE all-time, so
the human pv/visitors they contribute is 0/0 and no human-count leak is being
fixed. What changes is that a bot-category breakdown stops filing three known
crawlers under "unclassified", which is what makes the UNLISTED number worth
reading at all.

THE INVARIANT THIS FILE EXISTS FOR. Labelling a crawler takes TWO entries and
one without the other is silently useless:

  * AI_CRAWLER_UA_SUBSTRINGS is where classify_ai_crawler() gets the label.
    Every one of these three UAs contains "bot" or "crawl", so without an
    entry there they fall through _BOTLIKE_UA_HINTS to UA_CLASS_UNLISTED.
  * CRAWLER_BUCKETS maps that label to a bucket. Without an entry there
    bucket_for() answers "other".

A CRAWLER_BUCKETS entry alone is INERT -- the label it keys on is never
produced. That was the first cut of this change, and stylecrawl-pilot is the
live proof of the inverse: it has been a KNOWN_BOT fragment in
public_analytics_filters.py since 2026-12-07 and STILL read as UNLISTED,
because that module does not feed bucket_for(). So the test asserts the
PAIRING, not either dict alone.

Hermetic: imports the module and calls the real classifier. No DB, no network.
"""
from __future__ import annotations

import pytest

import agent_tier_rate_limit as atrl

# Real User-Agent strings as observed in page_views, 2026-12-13.
OBSERVED = {
    "exasearchbot": (
        "Mozilla/5.0 (compatible; ExaSearchBot/1.0; +https://crawler.exa.ai/)",
        "search-seo",
    ),
    "shapbot": (
        "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; "
        "ShapBot/0.1.0",
        "scraper",
    ),
    "stylecrawl-pilot": (
        "stylecrawl-pilot/0.1 (+shinwonl@berkeley.edu)",
        "scraper",
    ),
}


@pytest.mark.parametrize("fragment", sorted(OBSERVED))
def test_fragment_is_in_the_label_source(fragment):
    """Without this, classify_ai_crawler() can never emit the label."""
    assert fragment in atrl.AI_CRAWLER_UA_SUBSTRINGS, (
        f"{fragment!r} missing from AI_CRAWLER_UA_SUBSTRINGS, so "
        "classify_ai_crawler() falls through to UA_CLASS_UNLISTED and any "
        "CRAWLER_BUCKETS entry for it is inert"
    )


@pytest.mark.parametrize("fragment", sorted(OBSERVED))
def test_fragment_has_a_bucket(fragment):
    """Without this, bucket_for() answers 'other'."""
    assert fragment in atrl.CRAWLER_BUCKETS, (
        f"{fragment!r} has a label but no bucket, so it reports as 'other'"
    )
    assert atrl.CRAWLER_BUCKETS[fragment] in atrl.BUCKET_ORDER


@pytest.mark.parametrize("fragment", sorted(OBSERVED))
def test_the_real_ua_classifies_end_to_end(fragment):
    """THE behavioural assertion: real UA -> label -> expected bucket."""
    ua, want_bucket = OBSERVED[fragment]
    label = atrl.classify_ai_crawler(ua)
    assert label == fragment, (
        f"classify_ai_crawler({ua[:40]!r}…) returned {label!r}; expected "
        f"{fragment!r}. UNLISTED here means the allowlist entry is missing."
    )
    assert label != atrl.UA_CLASS_UNLISTED
    assert atrl.bucket_for(label) == want_bucket


def test_every_one_of_the_three_is_in_BOTH_dicts():
    """The pairing invariant, stated once over the whole set."""
    missing = [
        fr for fr in OBSERVED
        if fr not in atrl.AI_CRAWLER_UA_SUBSTRINGS
        or fr not in atrl.CRAWLER_BUCKETS
    ]
    assert not missing, (
        f"these are in one dict but not both: {missing}. A label without a "
        "bucket reports 'other'; a bucket without a label is never reached."
    )


def test_exa_is_not_filed_as_an_answer_engine():
    """crawler.exa.ai builds a search INDEX; it is not a per-query fetch.

    Deliberate: filing it ai-answer would inflate the answer-engine metric
    that tracks whether assistants cite us, which is a different question
    from whether a search index crawls us.
    """
    assert atrl.CRAWLER_BUCKETS["exasearchbot"] == "search-seo"
    ai = {k for k, v in atrl.CRAWLER_BUCKETS.items() if v == "ai-answer"}
    assert "exasearchbot" not in ai


def test_an_unknown_botlike_ua_still_falls_through_to_unlisted():
    """Control: the allowlist must not have become a catch-all.

    If this ever returns a label, UNLISTED has stopped meaning
    "genuinely unclassified" and the whole breakdown loses its point.
    """
    label = atrl.classify_ai_crawler(
        "Mozilla/5.0 (compatible; TotallyNewBot/9.9; +http://example.invalid/)")
    assert label == atrl.UA_CLASS_UNLISTED
    assert atrl.bucket_for(label) == "other"


def test_a_plain_browser_ua_is_not_classified_at_all():
    """A reader must never acquire a crawler label."""
    assert atrl.classify_ai_crawler(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/27.2 Safari/605.1.15") is None


def test_the_existing_buckets_were_not_disturbed():
    """Spot-check the four bucket populations against the 2026-12-13 sizes."""
    from collections import Counter
    sizes = Counter(atrl.CRAWLER_BUCKETS.values())
    assert sizes["ai-answer"] == 24, "ai-answer must stay at 24 classes"
    assert sizes["training"] == 3
    assert sizes["search-seo"] == 8, "7 before + exasearchbot"
    assert sizes["scraper"] == 5, "3 before + shapbot + stylecrawl-pilot"
