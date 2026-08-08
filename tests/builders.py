"""Small builders so a test can state its scenario in a couple of lines."""

from __future__ import annotations

from datetime import date, timedelta

from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, add_months


def drafts(amount: int, start: date, count: int) -> list[LedgerEntry]:
    return [LedgerEntry(add_months(start, i), amount, "credit") for i in range(count)]


def make_client(
    draft_amount: int = 10000,
    first_draft: date = date(2026, 1, 1),
    months: int = 6,
    balance: int = 0,
    as_of: date | None = None,
    extra: tuple[LedgerEntry, ...] = (),
) -> Client:
    """A client drafting `draft_amount` monthly, with `extra` committed entries."""
    entries = drafts(draft_amount, first_draft, months)
    last_draft = entries[-1].date
    return Client(
        draft_amount_cents=draft_amount,
        draft_day=first_draft.day,
        first_draft_date=first_draft,
        last_draft_date=last_draft,
        as_of_date=as_of or first_draft - timedelta(days=1),
        current_balance_cents=balance,
        ledger=entries + list(extra),
    )


def make_offer(
    balance: int = 100000,
    pct: float = 0.5,
    original: int | None = None,
    first_payment: date | None = None,
) -> Offer:
    return Offer(
        creditor="TestCo",
        creditor_balance_cents=balance,
        original_balance_cents=balance if original is None else original,
        settlement_pct=pct,
        first_payment_date=first_payment,
    )


def make_rules(
    max_payments: int = 6,
    min_payment: int = 2500,
    max_token_pays: int = 6,
    tiers: tuple[tuple[int, int], ...] = (),
    even: bool = False,
    balloon: bool = False,
    max_segments: int = 2,
    bank_fee: int = 0,
    program_fee_pct: float = 0.0,
    max_terms: int | None = None,
) -> CreditorRules:
    return CreditorRules(
        max_terms=max_payments if max_terms is None else max_terms,
        max_payments=max_payments,
        min_payment_cents=min_payment,
        max_token_pays=max_token_pays,
        min_payment_tiers=list(tiers),
        even_pays=even,
        is_ballooning_allowed=balloon,
        max_segments=max_segments,
        bank_fee_cents=bank_fee,
        program_fee_pct=program_fee_pct,
    )
