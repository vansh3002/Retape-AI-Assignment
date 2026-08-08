"""The cash side: cadence dates, the date-by-date walk, and the validator."""

from __future__ import annotations

from datetime import date

from builders import make_client, make_offer, make_rules

from feasibility.engine import ScheduleRow, evaluate_offer
from feasibility.models import LedgerEntry, load_case
from feasibility.simulate import cadence_dates, future_events, run_plan, validate


# --- cadence --------------------------------------------------------------

def test_cadence_stops_at_the_horizon():
    # Drafts run Jan..May, so the horizon is May 1 and the May 31 cadence date
    # is out of reach -- this is exactly what makes case2 infeasible.
    client = make_client(first_draft=date(2026, 1, 1), months=5)
    offer = make_offer(first_payment=date(2026, 1, 31))
    assert cadence_dates(client, offer) == [
        date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30),
    ]


def test_the_horizon_date_itself_is_allowed():
    client = make_client(first_draft=date(2026, 1, 1), months=6)  # horizon Jun 1
    offer = make_offer(first_payment=date(2026, 6, 1))
    assert cadence_dates(client, offer) == [date(2026, 6, 1)]


def test_cadence_defaults_to_the_end_of_the_first_draft_month():
    client = make_client(first_draft=date(2026, 1, 1), months=3)
    assert cadence_dates(client, make_offer())[0] == date(2026, 1, 31)


def test_cadence_is_empty_when_the_first_payment_is_past_the_horizon():
    client = make_client(first_draft=date(2026, 1, 1), months=3)  # horizon Mar 1
    assert cadence_dates(client, make_offer(first_payment=date(2026, 4, 30))) == []


def test_a_mid_month_cadence_clamps_without_drifting():
    # Day 30 is not end-of-month, so the day-of-month is preserved. February
    # clamps to the 28th, but March must come back to the 30th rather than
    # walking forward from the clamped date.
    client = make_client(first_draft=date(2026, 1, 1), months=6)
    offer = make_offer(first_payment=date(2026, 1, 30))
    assert cadence_dates(client, offer) == [
        date(2026, 1, 30), date(2026, 2, 28), date(2026, 3, 30),
        date(2026, 4, 30), date(2026, 5, 30),
    ]


# --- the ledger walk ------------------------------------------------------

def test_entries_up_to_as_of_date_are_already_in_the_balance():
    client = make_client(
        first_draft=date(2026, 2, 1),
        months=2,
        as_of=date(2026, 1, 15),
        balance=5000,
        extra=(LedgerEntry(date(2026, 1, 3), 99999, "credit"),),
    )
    events = future_events(client)
    assert date(2026, 1, 3) not in events  # would double-count the 99999
    assert sorted(events) == [date(2026, 2, 1), date(2026, 3, 1)]


def test_credits_land_before_debits_on_the_same_day():
    # Draft and payment share every date, and each payment is the whole draft.
    # This only works if the credit is applied first; debit-first overdraws.
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 31), months=3)
    offer = make_offer(balance=60000, pct=0.5, first_payment=date(2026, 1, 31))
    rules = make_rules(max_payments=3, min_payment=10000, max_token_pays=3, max_segments=1)

    result = evaluate_offer(client, offer, rules)

    assert result.feasible is True
    assert [r.creditor_payment_cents for r in result.schedule] == [10000, 10000, 10000]
    # ...and the account is allowed to sit at exactly zero, not just above it.
    assert [r.balance_cents for r in result.schedule] == [0, 0, 0]


def test_a_plan_that_would_overdraw_is_rejected():
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=3)
    rules = make_rules(bank_fee=0)
    cadence = [date(2026, 1, 31), date(2026, 2, 28)]
    assert run_plan(client, cadence, [25000, 25000], rules, 0) is None  # only 10000 by Jan 31
    assert run_plan(client, cadence, [5000, 5000], rules, 0) is not None


def test_bank_fee_has_to_be_affordable_too():
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=2)
    cadence = [date(2026, 1, 31)]
    assert run_plan(client, cadence, [10000], make_rules(bank_fee=0), 0) is not None
    assert run_plan(client, cadence, [10000], make_rules(bank_fee=1), 0) is None


def test_fee_is_taken_as_early_as_the_lookahead_allows():
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=3)
    cadence = [date(2026, 1, 31), date(2026, 2, 28)]
    run = run_plan(client, cadence, [2500, 2500], make_rules(), 12000)
    assert run.fees == {date(2026, 1, 31): 7500, date(2026, 2, 28): 4500}


def test_plan_fails_when_the_fee_cannot_be_collected_by_the_horizon():
    client = make_client(draft_amount=10000, first_draft=date(2026, 1, 1), months=3)
    cadence = [date(2026, 1, 31), date(2026, 2, 28)]
    # 20000 of cash reaches the last cadence date; payments take 15000 of it.
    assert run_plan(client, cadence, [7500, 7500], make_rules(), 5000) is not None
    assert run_plan(client, cadence, [7500, 7500], make_rules(), 5001) is None


def test_committed_debits_are_respected():
    client = make_client(
        draft_amount=10000,
        first_draft=date(2026, 1, 1),
        months=3,
        extra=(LedgerEntry(date(2026, 1, 15), 9000, "debit"),),
    )
    cadence = [date(2026, 1, 31)]
    assert run_plan(client, cadence, [1000], make_rules(min_payment=1000), 0) is not None
    assert run_plan(client, cadence, [1001], make_rules(min_payment=1000), 0) is None


# --- the validator --------------------------------------------------------

def _case_rows(name):
    client, offer, rules = load_case(f"cases/{name}")
    return client, offer, rules, evaluate_offer(client, offer, rules)


def test_every_provided_case_produces_a_schedule_that_validates():
    for name in ("case1_feasible_even", "case3_balloon", "case4_tiers"):
        client, offer, rules, result = _case_rows(name)
        assert validate(client, offer, rules, result.schedule, result.pay_shape_used) == []


def test_validator_catches_a_broken_sum():
    client, offer, rules, result = _case_rows("case1_feasible_even")
    rows = list(result.schedule)
    rows[0] = ScheduleRow(rows[0].date, rows[0].creditor_payment_cents + 1,
                          rows[0].program_fee_cents, rows[0].bank_fee_cents,
                          rows[0].balance_cents)
    problems = validate(client, offer, rules, rows, result.pay_shape_used)
    assert any(p.startswith("(5.2)") for p in problems)


def test_validator_catches_a_decreasing_schedule():
    client = make_client(draft_amount=50000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=20000, pct=0.5, first_payment=date(2026, 1, 31))
    rules = make_rules(max_payments=2, min_payment=2500, max_token_pays=2)
    rows = [
        ScheduleRow(date(2026, 1, 31), 7500, 0, 0, 42500),
        ScheduleRow(date(2026, 2, 28), 2500, 0, 0, 90000),
    ]
    problems = validate(client, offer, rules, rows, "staircase")
    assert any(p.startswith("(5.3)") for p in problems)


def test_validator_catches_a_bank_fee_on_a_fee_only_date():
    client = make_client(draft_amount=50000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=20000, pct=0.5, original=20000, first_payment=date(2026, 1, 31))
    rules = make_rules(max_payments=2, min_payment=2500, max_token_pays=2,
                       bank_fee=500, program_fee_pct=0.1)
    rows = [
        ScheduleRow(date(2026, 1, 31), 10000, 0, 500, 39500),
        ScheduleRow(date(2026, 2, 28), 0, 2000, 500, 87000),
    ]
    problems = validate(client, offer, rules, rows, "staircase")
    assert any(p.startswith("(5.5)") for p in problems)


def test_validator_catches_a_balloon_the_creditor_did_not_allow():
    client = make_client(draft_amount=50000, first_draft=date(2026, 1, 1), months=3)
    offer = make_offer(balance=20000, pct=0.5, first_payment=date(2026, 1, 31))
    rules = make_rules(max_payments=2, min_payment=2500, max_token_pays=2, balloon=False)
    rows = [
        ScheduleRow(date(2026, 1, 31), 2500, 0, 0, 47500),
        ScheduleRow(date(2026, 2, 28), 7500, 0, 0, 90000),
    ]
    assert any(p.startswith("(5.8)") for p in validate(client, offer, rules, rows, "balloon"))
