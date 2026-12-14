"""Self-declaring crawlers are labelled, not dumped in UNLISTED.

WHY. The 2026-12-13 traffic review found UNLISTED dominated by our own
homepage auto-refresh polls plus three crawlers that announce themselves:

    ExaSearchBot      22,621 hits / 18,964 visitor hashes /   946 paths
                      2026-09-08 -> 2026-12-13, declares crawler.exa.ai
    ShapBot            8,800 hits /    327 visitor hashes / 1,056 paths
                      2026-06-20 -> 2026-12-13, name + version only
    stylecrawl-pilot   1,110 hits /      1 visitor hash   /   866 paths
                      single day 2026-12-07, berkeley.edu contact address

SECOND WAVE, same day 22:14 ET. The follow-up review found UNLISTED had
TRIPLED (660 -> 2,388) on the very day the first wave shrank it, because four
more self-declaring crawlers had arrived. Sized read-only all-time via jj_ro
on 2026-12-13:

    RiverBot           1,442 hits /  49 visitor hashes / 1,104 paths
                       2026-10-24 -> 2026-12-13, declares river.ai/bot
    SpiderLing         1,685 hits /  34 visitor hashes /   798 paths
                       2026-10-08 -> 2026-12-13, declares sketchengine.eu
    pircrawl           1,130 hits /   1 visitor hash   /   882 paths
                       single day 2026-12-13, berkeley.edu contact
    KakaoBot             739 hits / 478 visitor hashes /   511 paths
                       2026-10-14 -> 2026-12-13, declares cs.kakao.com

LABELING ONLY -- every row of all seven was ALREADY is_bot=TRUE all-time, so
the human pv/visitors they contribute is 0/0 and no human-count leak is being
fixed. (KakaoBot showed 19 is_bot=NULL rows at sizing time, stamped
22:19:57-22:22:13 ET against an is_bot_writer watermark of 22:19:50 ET: writer
lag past the watermark, not unclassified traffic -- the same shape as
ExaSearchBot's 6 rows in the first wave.) What changes is that a bot-category
breakdown stops filing known crawlers under "unclassified", which is what
makes the UNLISTED number worth reading at all.

BUCKETS COME FROM THE OPERATOR'S OWN DECLARED PURPOSE, read at the URL in each
UA on 2026-12-13 -- not guessed from traffic shape. That is what makes
RiverBot 'training' (its page: pages "we use to train and evaluate our AI
models") while SpiderLing and pircrawl, whose pages explicitly DISCLAIM
training, are 'scraper'. Getting this backwards would either inflate the
training metric or hide a stated training use.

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
    # Second wave, 2026-12-13 22:21 ET.
    "riverbot": (
        "RiverBot/1.0 (+https://river.ai/bot)",
        "training",
    ),
    "spiderling": (
        "Mozilla/5.0 (compatible; SpiderLing; "
        "+https://www.sketchengine.eu/crawler/)",
        "scraper",
    ),
    "pircrawl": (
        "pircrawl/0.1 (+https://swlee.me/pircrawl/; "
        "pirwebcrawl@berkeley.edu)",
        "scraper",
    ),
    "kakaobot": (
        "Mozilla/5.0 (compatible; KakaoBot/1.0; "
        "+https://cs.kakao.com/helps_html/1073213012)",
        "search-seo",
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
    """The pairing invariant, stated once over the whole set.

    Named for the first wave of three; now covers all seven.
    """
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


def test_riverbot_is_training_because_its_operator_says_so():
    """The one DECLARED training crawler of the second wave.

    river.ai/bot states the pages are ones "we use to train and evaluate our
    AI models". Filing it ai-answer would inflate the citation metric; filing
    it scraper would hide a stated training use. Its two same-wave siblings
    whose pages explicitly disclaim training must NOT be training.
    """
    assert atrl.CRAWLER_BUCKETS["riverbot"] == "training"
    training = {k for k, v in atrl.CRAWLER_BUCKETS.items() if v == "training"}
    assert "spiderling" not in training, (
        "sketchengine.eu states it is 'not a generative-AI or search-engine "
        "crawler', so it is corpus-building, not training"
    )
    assert "pircrawl" not in training, (
        "swlee.me/pircrawl states the pages are 'not used to train "
        "machine-learning models'"
    )


def test_sketchengine_is_not_a_fragment_so_spiderling_keeps_its_label():
    """Regression guard for a substring collision that would silently relabel.

    Lexical Computing documents 'SketchEngine' as an alternate UA token for
    the SAME crawler, but it has never been seen here as a User-Agent: an
    ILIKE '%sketchengine%' probe returns exactly SpiderLing's 1,685 rows,
    because the string occurs inside SpiderLing's own operator URL. Since
    AI_CRAWLER_UA_SUBSTRINGS returns on FIRST match, adding 'sketchengine'
    above 'spiderling' would relabel every one of those rows.
    """
    assert "sketchengine" not in atrl.AI_CRAWLER_UA_SUBSTRINGS
    ua, _ = OBSERVED["spiderling"]
    assert "sketchengine" in ua.lower(), "fixture must retain the colliding URL"
    assert atrl.classify_ai_crawler(ua) == "spiderling"


def test_the_existing_buckets_were_not_disturbed():
    """Spot-check the four bucket populations against the 2026-12-13 sizes."""
    from collections import Counter
    sizes = Counter(atrl.CRAWLER_BUCKETS.values())
    assert sizes["ai-answer"] == 24, "ai-answer must stay at 24 classes"
    assert sizes["training"] == 4, "3 before + riverbot"
    assert sizes["search-seo"] == 9, "7 + exasearchbot + kakaobot"
    assert sizes["scraper"] == 7, (
        "3 + shapbot + stylecrawl-pilot + spiderling + pircrawl"
    )
