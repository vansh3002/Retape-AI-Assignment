"""Money helpers.

Everything in the engine is integer cents. Percentages arrive as floats, which
is where the two traps live:

  * ``round()`` in Python is round-half-to-even, and the spec asks for
    round-half-up;
  * ``0.4 * 150000`` is ``60000.00000000001`` in binary floating point, so
    rounding the raw product can land on the wrong side of a .5 boundary.

Both are avoided by going through ``Decimal(str(pct))``, which reproduces the
decimal literal the JSON actually contained.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def round_half_up(value: Decimal | int | float) -> int:
    """Round to the nearest integer with .5 always going away from zero."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def pct_of(pct: float, cents: int) -> int:
    """``round_half_up(pct * cents)`` without float drift."""
    return round_half_up(Decimal(str(pct)) * cents)
