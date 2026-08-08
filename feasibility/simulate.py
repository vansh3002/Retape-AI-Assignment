"""Date-by-date simulation of the settlement account.

Two things live here:

  * ``run_plan`` -- given a vector of creditor payments, decide whether the
    account survives it and work out where the program fee lands;
  * ``validate`` -- re-check a finished schedule against every hard rule in
    ASSIGNMENT.md section 5, deriving everything from the output rows rather
    than trusting the solver. The tests lean on this, so they are checking the
    answer instead of re-running the code that produced it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)
from feasibility.shapes import payment_floors


@dataclass(frozen=True)
class PlanRun:
    """The outcome of simulating one candidate payment vector."""

    balances: dict[date, int]  # end-of-day balance on every event date
    fees: dict[date, int]  # program fee taken, per cadence date


def cadence_dates(client: Client, offer: Offer) -> list[date]:
    """Every cadence date from first_payment_date up to and including the horizon.

    These are the only dates that may carry a creditor payment or a program fee.
    The horizon is last_draft_date and the horizon date itself is allowed.
    """
    start = offer.first_payment_date or default_first_payment_date(client)
    horizon = client.last_draft_date
    if start > horizon:
        return []
    months = (horizon.year - start.year) * 12 + (horizon.month - start.month) + 1
    return [d for d in monthly_payment_dates(start, max(months, 1)) if d <= horizon]


def future_events(
    client: Client, extra_credits: tuple[tuple[date, int], ...] = ()
) -> dict[date, list[int]]:
    """``{date: [credits, debits]}`` for everything already on the books.

    Ledger entries dated on or before as_of_date are already folded into
    current_balance_cents, so replaying them would double-count.
    """
    events: dict[date, list[int]] = defaultdict(lambda: [0, 0])
    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        events[entry.date][0 if entry.type == "credit" else 1] += entry.amount_cents
    for when, amount in extra_credits:
        events[when][0] += amount
    return events


def run_plan(
    client: Client,
    cadence: list[date],
    payments: list[int],
    rules: CreditorRules,
    fee_total: int,
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> PlanRun | None:
    """Simulate one payment vector; return None if it cannot be paid.

    ``cadence`` is every date that may carry money and ``payments`` covers a
    prefix of it -- the trailing cadence dates are fee-only dates, which are
    legal and carry no bank fee.

    Fee placement is not a search. Simulate first with *no* program fee to get
    ``base(d)`` on every date. Taking F cents of fee on date t lowers the
    balance on t and on every date after it, so the most that can have been
    taken by t is the smallest base balance from t onwards:

        collected_by(t) <= min{ base(d) : d >= t }

    That suffix minimum only ever rises as t moves forward, which means taking
    the maximum allowed at the earliest date never costs anything later --
    collecting the fee as early as possible and collecting as much of it as
    possible are the same greedy pass, not competing goals.
    """
    events = future_events(client, extra_credits)
    for when, amount in zip(cadence, payments):
        events[when][1] += amount + rules.bank_fee_cents
    for when in cadence:
        events.setdefault(when, [0, 0])  # fee-only dates still need a balance

    days = sorted(events)
    balance = client.current_balance_cents
    base: dict[date, int] = {}
    for day in days:
        credits, debits = events[day]
        balance += credits - debits
        if balance < 0:
            return None  # overdrawn before we even take a fee
        base[day] = balance

    suffix_min: dict[date, int] = {}
    lowest = None
    for day in reversed(days):
        lowest = base[day] if lowest is None else min(lowest, base[day])
        suffix_min[day] = lowest

    fees: dict[date, int] = {}
    collected = 0
    for day in cadence:  # every cadence date is >= the first payment date
        room = suffix_min[day] - collected
        take = min(fee_total - collected, max(room, 0))
        if take:
            fees[day] = take
            collected += take
        if collected == fee_total:
            break
    if collected < fee_total:
        return None  # fee cannot be fully collected on or before the horizon

    balances: dict[date, int] = {}
    withdrawn = 0
    for day in days:
        withdrawn += fees.get(day, 0)
        balances[day] = base[day] - withdrawn
    return PlanRun(balances=balances, fees=fees)


def validate(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    rows,
    shape: str,
) -> list[str]:
    """Re-check a finished schedule against ASSIGNMENT.md section 5.

    Returns a list of human-readable violations; empty means the schedule is
    valid. Numbers in the messages refer to the constraint numbers in the spec.
    """
    problems: list[str] = []
    cadence = cadence_dates(client, offer)
    horizon = client.last_draft_date
    total = offer_total_cents(offer)
    fee_total = program_fee_cents(offer, rules)

    if not rows:
        return ["(5.1) schedule is empty"]

    dates = [r.date for r in rows]
    if dates != sorted(set(dates)):
        problems.append("(5.1) rows are not in strictly ascending date order")
    if any(d not in set(cadence) for d in dates):
        problems.append("(5.1) a row falls on a date that is not a cadence date")
    if any(d > horizon for d in dates):
        problems.append("(5.1) a row falls after the horizon")

    paid = [r for r in rows if r.creditor_payment_cents > 0]
    payments = [r.creditor_payment_cents for r in paid]
    k = len(payments)

    # 5.1 -- payments occupy consecutive cadence dates starting at the first one
    if paid and [r.date for r in paid] != cadence[:k]:
        problems.append("(5.1) creditor payments are not consecutive from first_payment_date")
    if k < 1:
        problems.append("(5.1) schedule contains no creditor payment")
    if k > min(rules.max_payments, rules.max_terms):
        problems.append(
            f"(5.1) {k} payments exceeds the cap of "
            f"{min(rules.max_payments, rules.max_terms)}"
        )

    # 5.2 -- exact sum
    if sum(payments) != total:
        problems.append(f"(5.2) payments sum to {sum(payments)}, offer total is {total}")

    # 5.3 -- non-decreasing
    if any(a > b for a, b in zip(payments, payments[1:])):
        problems.append("(5.3) creditor payments decrease at some point")

    # 5.4 -- floors, including the token-pay cap and any tier step-ups
    for position, (amount, floor) in enumerate(zip(payments, payment_floors(k, rules)), 1):
        if amount < floor:
            problems.append(f"(5.4) payment {position} is {amount}, below its floor of {floor}")
    tokens = sum(1 for p in payments if p == rules.min_payment_cents)
    if tokens > rules.max_token_pays:
        problems.append(
            f"(5.4) {tokens} payments sit at the base minimum, "
            f"max_token_pays is {rules.max_token_pays}"
        )

    # 5.5 -- bank fee on payment dates only
    for row in rows:
        expected = rules.bank_fee_cents if row.creditor_payment_cents > 0 else 0
        if row.bank_fee_cents != expected:
            problems.append(
                f"(5.5) bank fee on {row.date} is {row.bank_fee_cents}, expected {expected}"
            )

    # 5.6 -- program fee timing
    collected = sum(r.program_fee_cents for r in rows)
    if collected != fee_total:
        problems.append(f"(5.6) program fee collected {collected}, expected {fee_total}")
    if any(r.program_fee_cents < 0 for r in rows):
        problems.append("(5.6) a negative program fee was collected")
    if paid:
        first_payment = paid[0].date
        early = [r.date for r in rows if r.program_fee_cents > 0 and r.date < first_payment]
        if early:
            problems.append(f"(5.6) program fee collected before the first payment on {early}")

    # 5.7 / 5.8 / 5.9 -- shape rules
    levels = sorted(set(payments))
    if rules.even_pays:
        if len(levels) > 2 or (len(levels) == 2 and levels[1] - levels[0] != 1):
            problems.append("(5.7) even_pays is set but the payments are not as equal as possible")
    elif shape == "balloon":
        if not rules.is_ballooning_allowed:
            problems.append("(5.8) a balloon was used but is_ballooning_allowed is false")
    elif len(levels) > max(rules.max_segments, 1):
        problems.append(
            f"(5.9) {len(levels)} distinct payment levels exceeds max_segments "
            f"{rules.max_segments}"
        )

    # 5.10 -- replay the whole ledger independently and compare
    events = future_events(client)
    for row in rows:
        events.setdefault(row.date, [0, 0])
        events[row.date][1] += (
            row.creditor_payment_cents + row.program_fee_cents + row.bank_fee_cents
        )
    balance = client.current_balance_cents
    seen = {}
    for day in sorted(events):
        credits, debits = events[day]
        balance += credits - debits
        if balance < 0:
            problems.append(f"(5.10) balance goes negative on {day}: {balance}")
        seen[day] = balance
    for row in rows:
        if seen.get(row.date) != row.balance_cents:
            problems.append(
                f"(5.10) reported balance on {row.date} is {row.balance_cents}, "
                f"replay says {seen.get(row.date)}"
            )
    return problems
