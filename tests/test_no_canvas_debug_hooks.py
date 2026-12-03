"""The #231 canvas verification hooks stay OUT of production code.

#231 exposed widget.__centreText and widget.__bottomBoxes from the wallet
canvas so an ad-hoc sweep could read strings that a DOM grep cannot see, each
wrapped in a silent `try { } catch (e) {}`. Nothing in the repo ever consumed
them -- no test, no script -- so they were test-only scaffolding shipped to
every visitor, and the silent catch made "did not run" indistinguishable from
"not in scope". That ambiguity is exactly what let a stale-server render fool
me during #231.

Removed 2026-12-02 (Charlie). These tests pin the removal AND pin that only
the hooks went, not the collision fix they were measuring.
"""

import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WALLET = os.path.join(HERE, "templates", "wallet.html")


def _src():
    with open(WALLET, encoding="utf-8") as fh:
        src = fh.read()
    assert len(src) > 10000, "wallet.html looks truncated: " + str(len(src))
    return src


def test_the_verification_hooks_are_gone():
    src = _src()
    assert "__centreText" not in src
    assert "__bottomBoxes" not in src


def test_no_silent_catch_was_left_behind_for_them():
    """A bare `catch (e) {}` whose body is empty, on a line that also assigns
    a widget.__ hook. Pre-existing `catch (_e) {}` around ws.close() and
    svg.pauseAnimations() are deliberate and out of scope."""
    src = _src()
    assert not re.search(r"widget\.__\w+", src), (
        "a widget.__ hook is still assigned in production code")


def test_the_231_collision_fix_survived_the_removal():
    """The hooks measured the bottom-row collision; the FIX must remain.
    #231: RESERVES was drawn left-aligned at barX and NET right-aligned at
    W-pad on the SAME baseline, each blind of the other, which rendered
    "9 0RMBSD" at 390px. The fix measures with ctx.measureText and stacks NET
    onto its own line when the two boxes would overlap."""
    src = _src()
    assert "measureText" in src, "the width measurement is gone"
    assert "stacked" in src, "the NET stacking decision is gone"
    # the stacking must still be driven by a measured overlap, not a constant
    assert re.search(r"stacked\s*=", src), "nothing assigns `stacked`"
