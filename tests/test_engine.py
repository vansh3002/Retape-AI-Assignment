"""End-to-end behaviour: the chosen schedule, and the Part 2 minima."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest
from builders import make_client, make_offer, make_rules

from feasibility.engine import _fee_profile, best_plan, evaluate_offer
from feasibility.models import (
    LedgerEntry,
    load_case,
    load_offer,
    offer_total_cents,
    program_fee_cents,
)
from feasibility.shapes import payment_floors
from feasibility.simulate import cadence_dates, run_plan

CASES = ["case1_feasible_even", "case2_infeasible_minima", "case3_balloon", "case4_tiers"]


def run_case(name):
    client, offer, rules = load_case(f"cases/{name}")
    return client, offer, rules, evaluate_offer(client, offer, rules)


# --- money ----------------------------------------------------------------

def test_offer_total_rounds_half_up_not_half_to_even():
    # 0.5 * 12345 = 6172.5; Python's round() would answer 6172.
    assert offer_total_cents(make_offer(balance=12345, pct=0.5)) == 6173


def test_program_fee_rounds_half_up_not_half_to_even():
    # 0.125 * 4 = 0.5; Python's round() would answer 0.
    offer = make_offer(balance=4, pct=0.5, original=4)
    assert program_fee_cents(offer, make_rules(program_fee_pct=0.125)) == 1


def test_percentages_survive_binary_floating_point():
    # 0.4 * 150000 is 60000.00000000001 as a float.
    assert offer_total_cents(make_offer(balance=150000, pct=0.4)) == 60000


def test_loader_accepts_either_spelling_of_the_creditor_balance(tmp_path):
    path = tmp_path / "offer.json"
    path.write_text(json.dumps({
        "creditor": "RenamedCo", "creditor_balance_cents": 100000,
        "original_balance_cents": 120000, "settlement_pct": 0.5,
    }))
    offer = load_offer(path)
    assert offer.creditor_balance_cents == 100000
    assert offer.current_balance_cents == 100000  # back-compat alias


# --- the four provided cases ---------------------------------------------

def test_exact_sum_holds_on_every_feasible_case():
    for name in CASES:
        _, offer, _, result = run_case(name)
        if result.feasible:
            paid = sum(r.creditor_payment_cents for r in result.schedule)
            assert paid == offer_total_cents(offer), name


def test_case1_pays_evenly_and_banks_the_fee_immediately():
    _, offer, rules, result = run_case("case1_feasible_even")
    payments = [r.creditor_payment_cents for r in result.schedule]

    assert result.pay_shape_used == "even"
    assert payments == [8333, 8333, 8333, 8333, 8334, 8334]
    # Every spare cent on the first date goes to the fee: 20000 draft, less the
    # 8333 payment and the 1000 bank fee, leaves 10667 and a zero balance.
    first = result.schedule[0]
    assert (first.program_fee_cents, first.balance_cents) == (10667, 0)
    # ...and the whole fee is banked by the third date, not dribbled out.
    assert sum(r.program_fee_cents for r in result.schedule[:3]) == program_fee_cents(offer, rules)


def test_case3_defers_into_a_balloon():
    *_, result = run_case("case3_balloon")
    payments = [r.creditor_payment_cents for r in result.schedule]
    assert result.pay_shape_used == "balloon"
    assert payments == [2500, 2500, 2500, 2500, 20000]
    # The committed 15000 debit on Feb 1 leaves the account at exactly zero.
    assert result.schedule[1].balance_cents == 0


def test_case4_holds_the_token_floor_until_the_tier_bites():
    *_, rules, result = run_case("case4_tiers")
    payments = [r.creditor_payment_cents for r in result.schedule]

    assert result.pay_shape_used == "staircase"
    assert len(set(payments)) <= rules.max_segments
    assert payments[:5] == [2500] * 5  # held at the base minimum as long as allowed
    assert all(p >= 5000 for p in payments[6:])  # the tier floor from payment 7
    assert sum(1 for p in payments if p == rules.min_payment_cents) <= rules.max_token_pays


def test_infeasible_case_reports_no_schedule_and_no_shape():
    *_, result = run_case("case2_infeasible_minima")
    assert (result.feasible, result.schedule, result.pay_shape_used) == (False, None, None)
    assert result.to_dict()["schedule"] is None


# --- fee timing -----------------------------------------------------------

def test_no_fee_is_collected_before_the_first_payment_date():
    # Four drafts have landed by the time payments start; none of that cash may
    # be taken as fee before the first creditor payment.
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=6)
    offer = make_offer(balance=20000, pct=0.5, original=20000,
                       first_payment=date(2026, 4, 30))
    rules = make_rules(max_payments=2, min_payment=2500, max_token_pays=2,
                       program_fee_pct=0.25)

    result = evaluate_offer(client, offer, rules)

    assert result.feasible is True
    assert min(r.date for r in result.schedule) == date(2026, 4, 30)
    assert sum(r.program_fee_cents for r in result.schedule) == 5000


def test_a_fee_only_date_carries_no_bank_fee():
    # Two cadence dates but only one payment allowed. The 11000 draft barely
    # covers the 10000 payment plus its 500 bank fee, so only 500 of the 5000
    # fee fits on the first date and the rest spills onto a fee-only date --
    # which must not attract a bank fee, because no payment rides on it.
    client = make_client(draft_amount=11000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=20000, pct=0.5, original=20000,
                       first_payment=date(2026, 1, 31))
    rules = make_rules(max_payments=1, min_payment=2500, max_token_pays=1,
                       bank_fee=500, program_fee_pct=0.25)

    result = evaluate_offer(client, offer, rules)
    fee_only = [r for r in result.schedule if r.creditor_payment_cents == 0]

    assert [r.program_fee_cents for r in result.schedule] == [500, 4500]
    assert [r.bank_fee_cents for r in result.schedule] == [500, 0]
    assert [r.date for r in fee_only] == [date(2026, 2, 28)]
    assert result.schedule[0].balance_cents == 0


# --- Part 2 ---------------------------------------------------------------

def _with_lump(client, amount, when=date(2026, 1, 1)):
    return replace(client, ledger=list(client.ledger) + [LedgerEntry(when, amount, "credit")])


def _with_increment(client, amount):
    return replace(client, ledger=[
        replace(e, amount_cents=e.amount_cents + amount)
        if e.type == "credit" and e.date > client.as_of_date else e
        for e in client.ledger
    ])


def test_case2_reports_both_minima_within_guardrails():
    *_, result = run_case("case2_infeasible_minima")
    funds = result.additional_funds

    assert funds.lump_sum.amount_cents == 10000
    assert funds.lump_sum.date == date(2026, 1, 1)
    assert funds.lump_sum.within_guardrail is True
    assert funds.monthly_increment.amount_cents == 2500
    assert funds.monthly_increment.num_drafts == 5
    assert funds.monthly_increment.within_guardrail is True


def test_case2_lump_sum_is_genuinely_the_smallest_that_works():
    client, offer, rules, _ = run_case("case2_infeasible_minima")
    assert evaluate_offer(_with_lump(client, 9999), offer, rules).feasible is False
    assert evaluate_offer(_with_lump(client, 10000), offer, rules).feasible is True


def test_case2_increment_is_genuinely_the_smallest_that_works():
    client, offer, rules, _ = run_case("case2_infeasible_minima")
    assert evaluate_offer(_with_increment(client, 2499), offer, rules).feasible is False
    assert evaluate_offer(_with_increment(client, 2500), offer, rules).feasible is True


def test_the_two_minima_can_disagree_because_late_cash_is_wasted():
    # 5 drafts get the increment but only 4 of them land before the last usable
    # cadence date, so 5 * 2500 buys the same feasibility as a single 10000.
    *_, result = run_case("case2_infeasible_minima")
    funds = result.additional_funds
    total_via_increment = funds.monthly_increment.amount_cents * funds.monthly_increment.num_drafts
    assert total_via_increment > funds.lump_sum.amount_cents


def test_guardrail_rejects_an_oversized_lump_but_accepts_the_increment():
    # 3000 of drafts against a 10000 settlement: the lump has to cover 8000,
    # which is past 65% of the offer, but 4000/month stays under the 10000 cap.
    client = make_client(draft_amount=1000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=100000, pct=0.1)
    rules = make_rules(max_payments=3, min_payment=2500, max_token_pays=3)

    funds = evaluate_offer(client, offer, rules).additional_funds

    assert funds.lump_sum.amount_cents == 8000
    assert funds.lump_sum.within_guardrail is False
    assert "6500" in funds.lump_sum.reason
    assert funds.monthly_increment.amount_cents == 4000
    assert funds.monthly_increment.within_guardrail is True


def test_guardrail_rejects_an_oversized_increment():
    # Only one cadence date is reachable and only one draft lands before it, so
    # the whole 30000 has to arrive in a single month.
    client = make_client(draft_amount=1000, first_draft=date(2026, 1, 1), months=2)
    offer = make_offer(balance=60000, pct=0.5)
    rules = make_rules(max_payments=2, min_payment=2500, max_token_pays=2, max_segments=1)

    funds = evaluate_offer(client, offer, rules).additional_funds

    assert funds.monthly_increment.amount_cents == 29000
    assert funds.monthly_increment.num_drafts == 2
    assert funds.monthly_increment.within_guardrail is False
    assert "10000" in funds.monthly_increment.reason
    assert funds.lump_sum.within_guardrail is False


def test_money_cannot_fix_a_schedule_the_creditor_would_never_accept():
    # The minimum payment alone exceeds the entire settlement, so no vector of
    # payments is legal at any funding level -- this is not a cash problem.
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=10000, pct=0.5)
    rules = make_rules(max_payments=2, min_payment=100000, max_token_pays=2, max_segments=1)

    result = evaluate_offer(client, offer, rules)
    funds = result.additional_funds

    assert result.feasible is False
    assert funds.lump_sum.amount_cents is None
    assert funds.monthly_increment.amount_cents is None
    assert "any funding level" in funds.lump_sum.reason
    assert result.to_dict()["additional_funds"]["lump_sum"]["amount_cents"] is None


def test_increment_is_unavailable_when_no_drafts_remain():
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=3,
                         as_of=date(2026, 12, 31))
    offer = make_offer(balance=60000, pct=0.5, first_payment=date(2026, 1, 31))
    funds = evaluate_offer(client, offer, make_rules()).additional_funds

    assert funds.monthly_increment.amount_cents is None
    assert funds.monthly_increment.num_drafts == 0
    assert "no drafts remain" in funds.monthly_increment.reason


# --- the search itself ----------------------------------------------------

def _every_legal_vector(k, total, rules):
    """Brute force: all non-decreasing vectors clearing the floors, summing
    exactly, and using no more than max_segments distinct levels."""
    floors = payment_floors(k, rules)
    found = []

    def extend(position, previous, left, sofar):
        if position == k:
            if left == 0 and len(set(sofar)) <= max(rules.max_segments, 1):
                found.append(list(sofar))
            return
        for value in range(max(previous, floors[position]), left + 1):
            sofar.append(value)
            extend(position + 1, value, left - value, sofar)
            sofar.pop()

    extend(0, 0, total, [])
    return found


def test_the_pruned_search_finds_the_same_optimum_as_brute_force():
    # Deliberately tiny numbers (cents are just integers) so that enumerating
    # every legal vector is cheap. This is the check that the k-pruning and the
    # block-layout enumeration do not skip past the real winner.
    client = make_client(draft_amount=9, first_draft=date(2026, 1, 1), months=4)
    offer = make_offer(balance=24, pct=0.5, original=24)  # offer total 12
    rules = make_rules(max_payments=4, min_payment=3, max_token_pays=4,
                       max_segments=2, bank_fee=1, program_fee_pct=0.25)  # fee 6

    cadence = cadence_dates(client, offer)
    scored = []
    for k in range(1, min(rules.max_payments, len(cadence)) + 1):
        for vector in _every_legal_vector(k, 12, rules):
            run = run_plan(client, cadence, vector, rules, 6)
            if run is not None:
                scored.append((_fee_profile(cadence, run.fees), -k, vector))
    assert scored, "the brute-force scenario should have some feasible vector"
    best_profile, best_k, best_vector = max(scored)

    plan = best_plan(client, offer, rules)
    assert plan is not None
    assert (_fee_profile(cadence, plan.fees), -len(plan.payments)) == (best_profile, best_k)
    assert plan.payments == best_vector == [3, 3, 6]  # floors early, remainder last


# --- serialization --------------------------------------------------------

@pytest.mark.parametrize("name", CASES)
def test_result_serializes_to_the_documented_shape(name):
    *_, result = run_case(name)
    payload = json.loads(json.dumps(result.to_dict()))  # must be JSON-clean

    assert set(payload) == {"feasible", "pay_shape_used", "schedule", "additional_funds"}
    if payload["feasible"]:
        assert payload["pay_shape_used"] in {"even", "staircase", "balloon"}
        for row in payload["schedule"]:
            assert set(row) == {
                "date", "creditor_payment_cents", "program_fee_cents",
                "bank_fee_cents", "balance_cents",
            }
            assert row["balance_cents"] >= 0
    else:
        assert payload["schedule"] is None
        assert set(payload["additional_funds"]) == {"lump_sum", "monthly_increment"}
