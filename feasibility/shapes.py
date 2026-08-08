"""Creditor-side payment structures.

Nothing here knows about the client's cash. These functions answer only "which
vectors of creditor payments would this creditor accept?" -- feasibility against
the account is decided afterwards, in simulate.py. Keeping the two apart is what
makes the search cheap: the vectors for a given ``k`` are generated once and
then re-simulated against different cash scenarios during the Part 2 bisection.
"""

from __future__ import annotations

from itertools import combinations
from typing import Iterator

from feasibility.models import CreditorRules

# A creditor with a large max_payments *and* a large max_segments produces
# combinatorially many block layouts. Real rule sets sit at max_segments <= 4,
# where this is never reached; the cap just stops a pathological input from
# hanging the process. See README "Known limitations".
MAX_LAYOUTS_PER_K = 20_000


def payment_floors(k: int, rules: CreditorRules) -> list[int]:
    """The minimum allowed size of each of ``k`` payments (index 0 = payment 1).

    Payments are non-decreasing, so every payment sitting exactly at the base
    minimum necessarily forms a prefix of the schedule. That collapses the
    token-pay rule ("at most max_token_pays payments may *equal* the base
    minimum") into a plain per-position floor: from position max_token_pays + 1
    onward a payment has to clear the base minimum by at least one cent.

    Tiers are applied as a running maximum so that out-of-order or overlapping
    tier entries still produce a non-decreasing floor.
    """
    floors = []
    for position in range(1, k + 1):
        base = rules.min_payment_cents
        if position > rules.max_token_pays:
            base += 1
        tier = max(
            (cents for frm, cents in rules.min_payment_tiers if frm <= position),
            default=0,
        )
        floors.append(max(base, tier))
    return floors


def even_vectors(k: int, total: int, rules: CreditorRules) -> Iterator[list[int]]:
    """All payments equal, remainder cents pushed onto the latest payments."""
    quotient, remainder = divmod(total, k)
    vector = [quotient] * (k - remainder) + [quotient + 1] * remainder
    if _respects(vector, payment_floors(k, rules)):
        yield vector


def balloon_vectors(k: int, total: int, rules: CreditorRules) -> Iterator[list[int]]:
    """Every payment at its floor, with the last one absorbing the remainder.

    This is the maximally-deferred vector for a given ``k``, so it is also the
    fee-optimal one (README, "Why the shape falls out of the objective"). Note
    the early payments sit at the *floor*, not at min_payment_cents -- the token
    cap and the tiers still bite inside a balloon.
    """
    floors = payment_floors(k, rules)
    head = floors[: k - 1]
    last = total - sum(head)
    if last >= floors[-1]:
        yield head + [last]


def staircase_vectors(k: int, total: int, rules: CreditorRules) -> Iterator[list[int]]:
    """One vector per legal block layout, under the max_segments cap.

    Because payments are non-decreasing, equal payments are always contiguous,
    so "at most max_segments distinct levels" is exactly "split the k positions
    into at most max_segments consecutive blocks". For each layout we emit the
    lexicographically smallest set of levels, which is also the layout's
    cheapest prefix -- i.e. the one leaving the most cash in the account early.
    Comparing layouts against each other is left to the solver, which scores
    them on the real objective rather than guessing.
    """
    floors = payment_floors(k, rules)
    max_blocks = min(max(rules.max_segments, 1), k)
    layouts = 0
    for blocks in range(1, max_blocks + 1):
        for cuts in combinations(range(1, k), blocks - 1):
            layouts += 1
            if layouts > MAX_LAYOUTS_PER_K:
                return
            edges = (0,) + cuts + (k,)
            sizes = [edges[i + 1] - edges[i] for i in range(blocks)]
            block_floors = [max(floors[edges[i] : edges[i + 1]]) for i in range(blocks)]
            levels = _solve_levels(sizes, block_floors, total)
            if levels is None:
                continue
            vector: list[int] = []
            for size, level in zip(sizes, levels):
                vector.extend([level] * size)
            yield vector


def _solve_levels(
    sizes: list[int], block_floors: list[int], total: int
) -> list[int] | None:
    """Lowest non-decreasing levels with ``sum(size * level) == total``.

    Start every block at its floor (carried forward as a running maximum so the
    levels can't dip), which leaves ``slack`` cents to place. Slack placed on an
    early block is money taken out of the account sooner than it had to be, so
    we push it as late as possible -- ideally all of it onto the final block.

    The final block can only absorb slack in multiples of its size, so when the
    division doesn't come out exactly we lend a little to the blocks just before
    it. Scanning ``sizes[-1]`` consecutive values of the second-to-last block
    covers every residue that block can reach, so this finds a solution whenever
    one exists with the slack confined to the last three blocks.
    """
    blocks = len(sizes)
    minimums: list[int] = []
    running = 0
    for floor in block_floors:
        running = max(running, floor)
        minimums.append(running)

    slack = total - sum(size * level for size, level in zip(sizes, minimums))
    if slack < 0:
        return None
    if blocks == 1:
        if slack % sizes[0]:
            return None
        return [minimums[0] + slack // sizes[0]]

    window = sizes[-1]
    third_last = range(window + 1) if blocks >= 3 else [0]
    for lend_b in third_last:
        for lend_a in range(window + 1):
            spent = sizes[-2] * lend_a + (sizes[-3] * lend_b if blocks >= 3 else 0)
            rest = slack - spent
            if rest < 0:
                break
            if rest % sizes[-1]:
                continue
            extra = [0] * blocks
            extra[-1] = rest // sizes[-1]
            extra[-2] = lend_a
            if blocks >= 3:
                extra[-3] = lend_b
            levels = [m + e for m, e in zip(minimums, extra)]
            if _non_decreasing(levels):
                return levels
    return None


def _non_decreasing(values: list[int]) -> bool:
    return all(a <= b for a, b in zip(values, values[1:]))


def _respects(vector: list[int], floors: list[int]) -> bool:
    return _non_decreasing(vector) and all(v >= f for v, f in zip(vector, floors))
