"""Creditor-side rules: floors, and the three payment-vector families.

Nothing here touches the client's cash -- these tests pin down what the
creditor would accept, independently of whether it can be afforded.
"""

from __future__ import annotations

from builders import make_rules

from feasibility.shapes import (
    balloon_vectors,
    even_vectors,
    payment_floors,
    staircase_vectors,
)


# --- floors ---------------------------------------------------------------

def test_floor_is_the_base_minimum_when_nothing_else_applies():
    rules = make_rules(min_payment=2500, max_token_pays=4)
    assert payment_floors(4, rules) == [2500, 2500, 2500, 2500]


def test_token_cap_lifts_the_floor_by_one_cent_once_exhausted():
    # Only two payments may sit *at* 2500; the rest must strictly exceed it.
    rules = make_rules(min_payment=2500, max_token_pays=2)
    assert payment_floors(4, rules) == [2500, 2500, 2501, 2501]


def test_zero_token_pays_forbids_the_base_minimum_outright():
    rules = make_rules(min_payment=2500, max_token_pays=0)
    assert payment_floors(3, rules) == [2501, 2501, 2501]


def test_tier_raises_the_floor_from_its_position_onward():
    rules = make_rules(min_payment=2500, max_token_pays=6, tiers=((3, 5000),))
    assert payment_floors(4, rules) == [2500, 2500, 5000, 5000]


def test_tiers_are_applied_as_a_running_maximum():
    # Out of order, and overlapping: payment 4 must respect the stricter of the two.
    rules = make_rules(min_payment=2500, max_token_pays=6, tiers=((4, 3000), (2, 7000)))
    assert payment_floors(4, rules) == [2500, 7000, 7000, 7000]


# --- even -----------------------------------------------------------------

def test_even_pushes_the_remainder_cents_onto_the_latest_payments():
    rules = make_rules(min_payment=2500, max_token_pays=6)
    [vector] = list(even_vectors(6, 50000, rules))
    assert vector == [8333, 8333, 8333, 8333, 8334, 8334]
    assert sum(vector) == 50000
    assert vector == sorted(vector)  # stays non-decreasing


def test_even_is_rejected_when_the_equal_split_falls_below_the_floor():
    rules = make_rules(min_payment=2500, max_token_pays=6)
    assert list(even_vectors(4, 6000, rules)) == []  # 1500 each


# --- balloon --------------------------------------------------------------

def test_balloon_holds_the_floor_then_absorbs_the_remainder():
    rules = make_rules(min_payment=2500, max_token_pays=6)
    [vector] = list(balloon_vectors(5, 30000, rules))
    assert vector == [2500, 2500, 2500, 2500, 20000]


def test_balloon_still_obeys_the_token_cap_inside_the_early_run():
    # max_token_pays=2, so payments 3 and 4 have to clear 2500 by a cent even
    # though they are only there to keep the balloon at the end.
    rules = make_rules(min_payment=2500, max_token_pays=2)
    [vector] = list(balloon_vectors(5, 30000, rules))
    assert vector == [2500, 2500, 2501, 2501, 19998]
    assert sum(vector) == 30000


def test_balloon_still_obeys_tier_floors():
    rules = make_rules(min_payment=2500, max_token_pays=6, tiers=((3, 5000),))
    [vector] = list(balloon_vectors(4, 40000, rules))
    assert vector == [2500, 2500, 5000, 30000]


def test_balloon_is_rejected_when_the_remainder_undercuts_the_final_floor():
    rules = make_rules(min_payment=2500, max_token_pays=6, tiers=((3, 5000),))
    assert list(balloon_vectors(3, 7500, rules)) == []  # remainder would be 2500


# --- staircase ------------------------------------------------------------

def _staircases(k, total, rules):
    return list(staircase_vectors(k, total, rules))


def test_every_staircase_hits_the_total_exactly_and_never_decreases():
    rules = make_rules(min_payment=2500, max_token_pays=6, max_segments=3)
    vectors = _staircases(6, 47000, rules)
    assert vectors
    for vector in vectors:
        assert sum(vector) == 47000
        assert vector == sorted(vector)


def test_staircase_never_exceeds_max_segments_distinct_levels():
    rules = make_rules(min_payment=2500, max_token_pays=6, max_segments=2)
    for vector in _staircases(8, 61000, rules):
        assert len(set(vector)) <= 2


def test_staircase_offers_the_layout_that_holds_the_low_level_longest():
    # case4's numbers: six token pays at 2500, then the tier forces 5000+.
    rules = make_rules(
        max_payments=12, min_payment=2500, max_token_pays=6,
        tiers=((7, 5000),), max_segments=2,
    )
    assert [2500] * 6 + [7500] * 6 in _staircases(12, 60000, rules)


def test_staircase_solves_awkward_divisibility():
    # 10003 does not divide by 4, so the levels have to be nudged to land exactly.
    rules = make_rules(min_payment=2500, max_token_pays=4, max_segments=2)
    vectors = _staircases(4, 10003, rules)
    assert vectors
    assert all(sum(v) == 10003 for v in vectors)


def test_no_staircase_when_the_floors_already_exceed_the_total():
    rules = make_rules(min_payment=2500, max_token_pays=4, max_segments=3)
    assert _staircases(4, 5000, rules) == []


def test_single_segment_requires_the_total_to_divide_evenly():
    rules = make_rules(min_payment=2500, max_token_pays=6, max_segments=1)
    assert _staircases(4, 10003, rules) == []
    assert _staircases(4, 10000, rules) == [[2500, 2500, 2500, 2500]]
