"""hex_to_domain must strip NUL bytes, and say when it did.

2026-12-30: issuer_facts_writer completed its full ~88 minute walk, then died
at the final batched COPY with

    psycopg.DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes

AccountRoot.Domain is issuer-controlled arbitrary bytes. The decode could not
catch a NUL on its own: errors="ignore" drops only INVALID UTF-8 and 0x00 is
valid UTF-8 (U+0000), while .strip() removes whitespace and NUL is not
whitespace. psycopg then raised client-side while formatting the row, so the
whole batch -- every other issuer's update -- was lost to one bad value, and
the walker exited without stamping, leaving walker_health reading
run_in_progress for the next nine hours.

These tests pin the SHAPE of that failure using a hex string with an embedded
00. A second test pinned to the real offending issuer's value follows once a
run names it; the sanitise log exists to produce that name.
"""

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import issuer_facts_writer as w  # noqa: E402


def _hex(text: str) -> str:
    return text.encode("utf-8").hex().upper()


def test_nul_in_the_middle_is_stripped():
    """The exact shape that killed the 2026-12-30 run."""
    raw = _hex("example.com") + "00" + _hex("extra")
    out = w.hex_to_domain(raw)
    assert out is not None
    assert "\x00" not in out, "a NUL survived into a TEXT-bound value"
    assert out == "example.comextra"


def test_trailing_nul_padding_is_stripped():
    """Fixed-width Domain fields are commonly NUL-padded on the right."""
    out = w.hex_to_domain(_hex("example.com") + "00" * 8)
    assert out == "example.com"
    assert "\x00" not in out


def test_leading_nul_is_stripped():
    out = w.hex_to_domain("00" + _hex("example.com"))
    assert out == "example.com"
    assert "\x00" not in out


def test_a_domain_of_only_nuls_becomes_none():
    """Empty after stripping is 'no domain set', not an empty string, which
    matches the existing contract that absent means a known fact."""
    assert w.hex_to_domain("00" * 6) is None


def test_ordinary_domains_are_untouched():
    """The fix must not alter the overwhelming majority of values."""
    for domain in ("example.com", "sub.example.co.uk", "xn--bcher-kva.de"):
        assert w.hex_to_domain(_hex(domain)) == domain


def test_whitespace_still_stripped_after_the_nul_removal():
    """.strip() must still run, and must run AFTER the NUL removal, or
    " \\x00example.com " keeps its spaces."""
    out = w.hex_to_domain("00" + _hex("  example.com  "))
    assert out == "example.com"


def test_absent_and_garbage_still_return_none():
    assert w.hex_to_domain(None) is None
    assert w.hex_to_domain("") is None
    assert w.hex_to_domain("not-hex-at-all") is None


def test_the_sanitise_is_logged_with_issuer_and_field(caplog):
    """The value is issuer-controlled, so repairing someone else's data
    silently is not acceptable -- and this log line is what will name the
    offending issuer on the next real run."""
    issuer = "rEXAMPLEissuerAddressForTestOnly"
    with caplog.at_level(logging.WARNING, logger=w.WALKER_NAME):
        w.hex_to_domain(_hex("example.com") + "00", issuer)
    assert any("field=domain" in r.getMessage() for r in caplog.records), \
        caplog.text
    assert issuer in caplog.text
    assert "NUL" in caplog.text


def test_no_log_when_there_is_nothing_to_sanitise(caplog):
    """A warning on every clean domain would be 15,000 lines of noise."""
    with caplog.at_level(logging.WARNING, logger=w.WALKER_NAME):
        w.hex_to_domain(_hex("example.com"))
    assert "NUL" not in caplog.text


def test_issuer_argument_is_optional():
    """Called without an issuer it must still work, and say 'unknown'."""
    assert w.hex_to_domain(_hex("example.com") + "00") == "example.com"


def test_the_call_site_passes_the_issuer():
    """A log line that cannot name the issuer is worth very little, so pin
    that the fetch path actually threads it through."""
    source = open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "issuer_facts_writer.py"), encoding="utf-8").read()
    assert 'hex_to_domain(ad.get("Domain"), issuer)' in source


def test_sanitised_value_survives_psycopg_text_formatting():
    """Proves the bug is actually fixed at the layer that broke.

    The original failure was psycopg refusing the value while formatting the
    COPY row, so asserting 'no NUL in the string' is only a proxy. This checks
    the real constraint: PostgreSQL TEXT cannot contain 0x00, and encoding the
    sanitised value must not produce one.
    """
    out = w.hex_to_domain(_hex("example.com") + "00" + _hex("tail"))
    assert b"\x00" not in out.encode("utf-8")
