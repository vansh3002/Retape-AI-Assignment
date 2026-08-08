"""Settlement feasibility and fee engine.

The work is split three ways:

    shapes.py    which payment vectors the creditor would accept
    simulate.py  whether the account survives one, and where the fee lands
    engine.py    (here) pick the best one, or price the shortfall

See README.md for the modelling decisions, in particular the interpretation of
the three payment shapes and why "keep creditor payments low early" is not a
heuristic but the optimum.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta

from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    offer_total_cents,
    program_fee_cents,
)
from feasibility.money import pct_of
from feasibility.shapes import balloon_vectors, even_vectors, staircase_vectors
from feasibility.simulate import cadence_dates, run_plan, validate

# Upper bound for the Part 2 searches. Ten billion cents is far past any
# plausible settlement; hitting it means no amount of money would help.
FUNDING_CEILING = 10**12


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    # None when no amount of funding could make the offer work -- the creditor's
    # own rules cannot be satisfied, so this is not a cash problem.
    amount_cents: int | None
    within_guardrail: bool
    reason: str
    # lump-sum only:
    date: date | None = None
    # monthly-increment only:
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    # One of "even", "staircase", or "balloon" — the shape your solution produced
    # (driven by the creditor flags). None when infeasible.
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


@dataclass(frozen=True)
class Plan:
    shape: str
    cadence: list[date]
    payments: list[int]
    fees: dict[date, int]
    balances: dict[date, int]


# ---------------------------------------------------------------------------
# Part 1 -- find the best schedule
# ---------------------------------------------------------------------------

def _families(rules: CreditorRules):
    """Candidate generators in preference order.

    even_pays is a hard constraint, so it is the only family available when set.
    Ballooning is *permitted*, not required, and it is always at least as good
    for the objective as any other shape at the same k -- so it is tried first
    and the staircase is kept only as a fallback for when no k admits a valid
    balloon (e.g. the remainder lands below the final payment's floor).
    """
    if rules.even_pays:
        return [("even", even_vectors)]
    if rules.is_ballooning_allowed:
        return [("balloon", balloon_vectors), ("staircase", staircase_vectors)]
    return [("staircase", staircase_vectors)]


def best_plan(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    extra_credits: tuple[tuple[date, int], ...] = (),
    stop_at_first: bool = False,
) -> Plan | None:
    """The valid schedule that collects the program fee earliest, or None.

    Candidates are ranked on the cumulative fee collected by each cadence date,
    compared lexicographically -- a plan that has more of the fee banked by the
    first date wins outright, ties are broken on the second date, and so on.
    That is a direct reading of "collect our program fee as early as possible".

    The final tiebreak prefers *fewer* payments: when two plans collect the fee
    identically (most obviously when program_fee_pct is 0 and every plan ties at
    zero) the shorter one pays fewer bank fees and clears the debt sooner.

    ``stop_at_first`` returns as soon as anything valid is found. Part 2 only
    ever asks "is this fundable?", so it does not pay for the full ranking.
    """
    cadence = cadence_dates(client, offer)
    if not cadence:
        return None
    total = offer_total_cents(offer)
    fee_total = program_fee_cents(offer, rules)
    k_max = min(rules.max_payments, rules.max_terms, len(cadence))

    def simulate(payments):
        # The full cadence goes in, not just the k payment dates: the cadence
        # dates after the last payment are still legal fee-only dates, and the
        # fee is often finished off on one of them.
        return run_plan(client, cadence, payments, rules, fee_total, extra_credits)

    for shape, generate in _families(rules):
        best: Plan | None = None
        best_key = None
        for k in range(1, k_max + 1):
            # Every payment at its floor with the last absorbing the remainder
            # has pointwise-minimal prefix sums among everything the creditor
            # would accept at this k, so it bounds the whole k in two ways:
            # if it cannot be paid then nothing at this k can be, and no layout
            # at this k can bank the fee faster than it does. Neither is a
            # heuristic -- see README, "Why the shape falls out of the objective".
            ceiling = None
            for reference in balloon_vectors(k, total, rules):
                run = simulate(reference)
                ceiling = _fee_profile(cadence, run.fees) if run else None
            if ceiling is None:
                continue
            if best_key is not None and ceiling <= best_key[0]:
                continue

            for payments in generate(k, total, rules):
                run = simulate(payments)
                if run is None:
                    continue
                plan = Plan(shape, cadence, list(payments), run.fees, run.balances)
                if stop_at_first:
                    return plan
                key = (_fee_profile(cadence, run.fees), -k)
                if best_key is None or key > best_key:
                    best_key, best = key, plan
        if best is not None:
            return best
    return None


def _fee_profile(cadence: list[date], fees: dict[date, int]) -> tuple[int, ...]:
    """Cumulative program fee banked as of each cadence date."""
    profile = []
    running = 0
    for day in cadence:
        running += fees.get(day, 0)
        profile.append(running)
    return tuple(profile)


def _rows(plan: Plan, rules: CreditorRules) -> list[ScheduleRow]:
    """One row per cadence date that actually carries money."""
    rows = []
    for index, day in enumerate(plan.cadence):
        payment = plan.payments[index] if index < len(plan.payments) else 0
        fee = plan.fees.get(day, 0)
        if payment == 0 and fee == 0:
            continue
        rows.append(
            ScheduleRow(
                date=day,
                creditor_payment_cents=payment,
                program_fee_cents=fee,
                bank_fee_cents=rules.bank_fee_cents if payment else 0,
                balance_cents=plan.balances[day],
            )
        )
    return rows


# ---------------------------------------------------------------------------
# Part 2 -- price the shortfall
# ---------------------------------------------------------------------------

def _with_lump(client: Client, amount: int, when: date) -> Client:
    return replace(client, ledger=list(client.ledger) + [LedgerEntry(when, amount, "credit")])


def _with_increment(client: Client, amount: int) -> Client:
    ledger = [
        replace(entry, amount_cents=entry.amount_cents + amount)
        if entry.type == "credit" and entry.date > client.as_of_date
        else entry
        for entry in client.ledger
    ]
    return replace(client, ledger=ledger)


def _future_drafts(client: Client) -> int:
    return sum(1 for e in client.ledger if e.type == "credit" and e.date > client.as_of_date)


def _smallest_that_works(works) -> int | None:
    """Least non-negative amount satisfying ``works``, or None if unreachable.

    Extra money can never make a feasible plan infeasible -- every balance in
    the simulation moves up or stays put -- so ``works`` is monotone and can be
    bisected. The ceiling doubles first to find a bracket, because a useful
    upper bound depends on the timing of the cash, not just its size.
    """
    if works(0):
        return 0
    high = 1
    while not works(high):
        high *= 2
        if high > FUNDING_CEILING:
            return None
    low = high // 2  # known to fail
    while low + 1 < high:
        mid = (low + high) // 2
        if works(mid):
            high = mid
        else:
            low = mid
    return high


def _additional_funds(client: Client, offer: Offer, rules: CreditorRules) -> AdditionalFunds:
    total = offer_total_cents(offer)

    # An earlier lump is weakly more useful, so the minimum is achieved by
    # placing it on the earliest date we are allowed to touch: the day after
    # as_of_date (anything on or before it is already inside current_balance).
    when = min(client.as_of_date + timedelta(days=1), client.last_draft_date)
    lump = _smallest_that_works(
        lambda amount: best_plan(_with_lump(client, amount, when), offer, rules,
                                 stop_at_first=True) is not None
    )
    lump_cap = pct_of(0.65, total)
    if lump is None:
        lump_option = FundsOption(
            amount_cents=None,
            within_guardrail=False,
            reason="no schedule satisfies the creditor's rules at any funding level",
            date=when,
        )
    elif lump > lump_cap:
        lump_option = FundsOption(
            amount_cents=lump,
            within_guardrail=False,
            reason=f"lump sum {lump} exceeds the cap of {lump_cap} (65% of the offer total)",
            date=when,
        )
    else:
        lump_option = FundsOption(lump, within_guardrail=True, reason="", date=when)

    drafts = _future_drafts(client)
    increment = (
        _smallest_that_works(
            lambda amount: best_plan(_with_increment(client, amount), offer, rules,
                                     stop_at_first=True) is not None
        )
        if drafts
        else None
    )
    increment_cap = max(10000, pct_of(0.40, client.draft_amount_cents))
    if increment is None:
        reason = (
            "no drafts remain after as_of_date to increase"
            if not drafts
            else "no schedule satisfies the creditor's rules at any funding level"
        )
        increment_option = FundsOption(
            amount_cents=None, within_guardrail=False, reason=reason, num_drafts=drafts
        )
    elif increment > increment_cap:
        increment_option = FundsOption(
            amount_cents=increment,
            within_guardrail=False,
            reason=(
                f"monthly increment {increment} exceeds the cap of {increment_cap} "
                f"(max of 10000 and 40% of the draft)"
            ),
            num_drafts=drafts,
        )
    else:
        increment_option = FundsOption(
            increment, within_guardrail=True, reason="", num_drafts=drafts
        )

    return AdditionalFunds(lump_sum=lump_option, monthly_increment=increment_option)


# ---------------------------------------------------------------------------

def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the full specification.

    Return a Result with feasible=True and a schedule when the offer fits, or
    feasible=False with additional_funds (minimum lump sum AND minimum monthly
    increment) when it does not.
    """
    plan = best_plan(client, offer, rules)
    if plan is None:
        return Result(
            feasible=False,
            pay_shape_used=None,
            schedule=None,
            additional_funds=_additional_funds(client, offer, rules),
        )

    rows = _rows(plan, rules)
    problems = validate(client, offer, rules, rows, plan.shape)
    assert not problems, "produced an invalid schedule: " + "; ".join(problems)
    return Result(feasible=True, pay_shape_used=plan.shape, schedule=rows)
