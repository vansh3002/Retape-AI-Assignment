# Settlement Feasibility & Fee Engine

Implementation of the take-home in [`ASSIGNMENT.md`](./ASSIGNMENT.md).

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

python run.py cases/case1_feasible_even   # prints the Result as JSON
pytest -q                                 # 68 tests
```

Standard library only.

## Layout

```
feasibility/
├── money.py      round-half-up, and percentages that survive binary floats
├── models.py     provided scaffolding (see "Changes to the scaffold" below)
├── shapes.py     which payment vectors the creditor would accept
├── simulate.py   whether the account survives one; plus an independent validator
└── engine.py     pick the best vector, or price the shortfall
```

The split is the main design decision. `shapes.py` knows the creditor's rules and
nothing about the client's cash; `simulate.py` knows the cash and nothing about
the rules. That keeps each piece small enough to test directly, and it means the
Part 2 bisection can re-simulate the same pre-generated vectors against different
funding scenarios instead of re-deriving them.

## Approach

### Fee placement is a closed form, not a search

The thing that makes this tractable is noticing that once you fix the creditor
payments, **where the program fee goes is not a decision**.

Simulate the account with the fee set to zero and record the balance `base(d)`
on every date. Taking `F` cents of fee on date `t` lowers the balance on `t` and
on every date after it, so the most that can have been collected by `t` is

```
collected_by(t) <= suffix_min(t) = min{ base(d) : d >= t }
```

`suffix_min` is non-decreasing in `t` — later dates are a smaller set to
minimise over. So taking the maximum allowed at the earliest date can never cost
anything later: **collecting the fee as early as possible and collecting as much
of it as possible are the same forward pass**, not competing objectives. One
backward scan for the suffix minima, one forward scan to place the money.

If that pass cannot finish the fee by the horizon, the plan is infeasible. This
is precisely what sinks case 2, and it is not obvious from the totals — the
client deposits $500 against a $400 settlement plus a $100 fee, which looks
exactly affordable until you notice the May 1 draft lands the day *after* the
last usable cadence date.

### Why the shape falls out of the objective

The assignment says the shape should be an outcome rather than something
hard-coded. It is, and the argument is short enough to be worth stating:

Fix `k`. Every valid vector pays the same `offer_total` and incurs the same `k`
bank fees, so on the final payment date the balance is **identical whatever
shape you chose**. But a vector that pays less early leaves strictly more in the
account on every earlier date, so it has a weakly higher `base(d)` everywhere, a
weakly higher `suffix_min(t)` everywhere, and therefore banks weakly more fee by
every date.

Deferring is never worse. The optimal shape at a given `k` is "every payment at
its floor, last payment absorbs the remainder" — which is exactly a balloon.

That reference vector does real work in the code rather than just justifying it:
`engine.best_plan` simulates it once per `k` and uses it two ways.

- If it cannot be paid, **no** vector at that `k` can be, so the whole `k` is
  skipped.
- Its fee profile is an upper bound on what any layout at that `k` could bank,
  so if it cannot beat the incumbent, the whole `k` is skipped.

Both are exact consequences of the pointwise-dominance argument, not heuristics.
On a stress case (`k` up to 24, `max_segments` 4, infeasible so Part 2 bisects
~80 times) this took the runtime from **24.3s to 0.04s with identical output**.
`tests/test_engine.py::test_the_pruned_search_finds_the_same_optimum_as_brute_force`
pins that down against exhaustive enumeration on a deliberately tiny case.

### Ranking

Candidates are scored on the cumulative fee banked as of each cadence date and
compared lexicographically: more banked by the first date wins outright, ties
break on the second date, and so on. That is a literal reading of "as early as
possible", and it avoids inventing weights.

The final tiebreak prefers **fewer** payments. Some case pairs are genuinely
indistinguishable on fee (most obviously case 3, where `program_fee_pct` is 0 and
every plan ties at zero), and a shorter plan pays fewer bank fees and clears the
debt sooner. This is a business judgement, not a mathematical one — the opposite
choice (longer plan, smaller monthly burden on the client) would be equally
defensible and is a one-line change.

It matters in practice. Case 4 could pay 12 instalments, but 10 banks the fee on
exactly the same schedule while saving $10 of bank fees, so 10 is what it returns.

## Payment shapes — my interpretation

This is the part the assignment left open, so here is exactly what I decided.

**A balloon and a two-level staircase are not distinguishable by looking at the
numbers.** `[2500, 2500, 2500, 2500, 20000]` satisfies "at most 2 distinct
levels" and also "the last payment absorbs the remainder". So I define the shapes
by **which generator produced them**, not by their appearance:

| Shape | When | Construction |
|---|---|---|
| `even` | `even_pays` is set | All payments equal, remainder cents onto the latest ones. `max_segments` is ignored, as the spec requires — case 1 has `max_segments: 1` but 50000/6 forces two levels. |
| `balloon` | `is_ballooning_allowed` is set | Every payment at its positional floor, final payment absorbs the remainder. |
| `staircase` | neither | At most `max_segments` distinct levels, chosen by the objective. |

`pay_shape_used` reports the family, so a `max_segments: 1` staircase that comes
out flat still reports `"staircase"` — `"even"` means the creditor's `even_pays`
flag drove it, not that the numbers happen to be equal.

**Token pays and tiers inside a balloon** (the assignment asks about this
specifically): they still bite, in full. The early run of a balloon sits at the
*positional floor*, not at `min_payment_cents`. With `max_token_pays: 2` a
five-payment balloon is `[2500, 2500, 2501, 2501, 19998]` — payments 3 and 4 have
to clear the base minimum by a cent even though they exist only to defer money to
the end. A balloon changes where the leftover goes; it does not exempt anything.
Same for tiers: a tier step-up raises the floor of the early run, and the final
payment must still clear its own floor and be `>=` its predecessor. When the
remainder would land *below* the final floor, that `k` simply has no valid
balloon and the search moves on.

Because payments are non-decreasing, the token rule collapses neatly into a
per-position floor: any payment sitting exactly at the base minimum is
necessarily part of a prefix, so "at most `max_token_pays` of them" is the same
statement as "from position `max_token_pays + 1` onward, clear the base minimum
by a cent". That is `shapes.payment_floors`, and it is what makes the rest of the
machinery simple.

**Where the steps go under `max_segments`.** I don't prescribe it. Because the
payments are non-decreasing, equal payments are always contiguous, so "at most N
distinct levels" is exactly "split the `k` positions into at most N consecutive
blocks". I enumerate every block layout, take the lexicographically smallest
legal levels for each (which is that layout's cheapest prefix), and let the
objective choose between them. What falls out is "hold the lowest legal level for
as long as the floors and the exact-sum arithmetic permit, then jump". Case 4
returns five payments at the $25 token floor followed by five at $95 — the tier
at payment 7 is what stops the low level running any further, and among the
layouts that keep the first payment at exactly $25, that is the one the objective
picks. (At `k = 12` the same logic gives six at $25 then six at $75; it banks the
fee identically, so the shorter plan wins the tiebreak.)

One honest consequence of exact-sum plus a tight `max_segments`: the first
payment sometimes cannot sit exactly on its floor. With `k=4`, two segments and a
total of 450000, the levels must satisfy `v1 + 3*v2 = 450000`, and the smallest
`v1 >= 2500` that leaves an integer `v2` is 2502. The engine returns
`[2502, 149166, 149166, 149166]`. That is not a rounding bug; it is the exact-sum
constraint biting, and it is why the level solver has to hunt for divisibility
rather than just dividing.

## Part 2 — minimum additional funds

Extra money can never make a feasible plan infeasible (every balance in the
simulation moves up or stays put), so feasibility is monotone in both the lump
sum and the increment, and both are found by **exponential bracketing then
bisection** — about 40 probes each, using the fast "is anything feasible?" mode
of the search rather than the full ranking.

- **Lump sum** goes on `as_of_date + 1 day` (clamped to the horizon). An earlier
  lump is weakly more useful, so the earliest date we're allowed to touch attains
  the minimum; anything on or before `as_of_date` is already inside
  `current_balance_cents`.
- **Increment** is added to every credit dated after `as_of_date`, and
  `num_drafts` counts all of them — including any that land too late to help. In
  case 2 that means `X = 2500` across `N = 5` drafts even though only 4 of them
  arrive before the last usable cadence date. The two options therefore imply
  different totals ($12,500 vs $10,000), which is the behaviour the spec calls
  out.

When the creditor's own rules admit no valid vector at **any** funding level —
say the minimum payment exceeds the whole settlement — this is not a cash problem
and quoting a number would be misleading. `amount_cents` is `null`, with the
reason spelled out. (This widens the declared type from `int` to `int | None`;
serialisation is unchanged otherwise.)

## Alternatives I considered

- **An ILP / CP-SAT model** (`ortools`) would express exact-sum, the segment cap
  and non-negativity directly. I dropped it for two reasons: the objective is
  lexicographic over ~12 dates, which needs either fragile weighted
  scalarisation at cent scale or a dozen sequential solves; and once you notice
  the fee greedy is closed-form and the reference vector prunes `k`, the
  remaining search is small enough that a dependency buys nothing.
- **A DP over (date, balance)** is the textbook framing, but balance is in cents,
  so the state space is enormous and discretising it would forfeit the exact-cent
  correctness the spec cares about.
- **Searching over the fee split as well as the payments** — unnecessary, per the
  suffix-minimum argument. Ruling this out early is what kept the problem small.
- **Fixing `k = max_payments`** and only choosing the shape. Tempting and wrong:
  case 3's shortest feasible plan is 5 of a possible 6, and case 4's best is 10
  of 12.
- **Detecting a balloon from the numbers** (e.g. "last payment is more than 3x
  its predecessor") instead of from the generator. Arbitrary, and it would make
  `pay_shape_used` unstable under small input changes.

## Assumptions

1. **The offer's balance field is spelled both ways.** `ASSIGNMENT.md` §3 says it
   was renamed to `creditor_balance_cents`, but the scaffold and all four
   `cases/*/offer.json` still use `current_balance_cents`. The loader accepts
   either; the dataclass exposes the new name with the old one as a read-only
   alias, so code written against either spelling works.
2. **The credits in the ledger are the drafts** (§3), so the monthly increment
   applies to every credit dated after `as_of_date`.
3. **Balances are checked at end of day.** Credits are applied before debits, so
   the intraday minimum *is* the end-of-day figure; a balance of exactly zero is
   fine, and cases 1, 3 and 4 all produce zero-balance rows.
4. **The program fee must be fully collected on or before the horizon.** If the
   greedy cannot finish it, the offer is infeasible rather than partially served.
5. **Fee-only dates** are the cadence dates after the last creditor payment, up
   to and including the horizon. They carry no bank fee.
6. Ledger entries dated on or before `as_of_date` are already inside
   `current_balance_cents` and are not replayed.
7. `max_terms` and `max_payments` both bind, so `k <= min(...)` — matching the
   author's note that they are currently redundant.
8. Rounding is half-up via `Decimal(str(pct))`, never `round()`. Both traps are
   live: `round(6172.5)` is 6172 under banker's rounding, and `0.4 * 150000` is
   `60000.00000000001` as a float.
9. When ballooning is allowed but no `k` admits a valid balloon, the search falls
   back to the staircase family and still enforces `max_segments`, even though
   the spec says the cap is ignored in that case. Stricter than required, so
   every schedule it emits is legal either way.

## Known edge cases and limitations

- **The level solver places slack only on the last three blocks** of a layout.
  For `max_segments <= 3` that is complete. At 4+ a layout that could only be
  solved by lifting an *early* block is skipped — in practice another layout
  covers the same ground, and the reference vector used for pruning is unaffected,
  so the bound stays exact. A full Diophantine solve would remove the caveat.
- `MAX_LAYOUTS_PER_K` (20,000) caps layout enumeration so that a pathological
  rule set (very large `max_payments` *and* `max_segments`) cannot hang. Real
  rule sets sit far below it.
- The lump sum is placed on a single fixed date rather than optimised over dates.
  Justified above, but it does mean the reported date is "earliest possible"
  rather than "latest date that still achieves the minimum", which is arguably
  the more useful number to give an operations team.
- One debt at a time. Existing debits from other settled debts are respected as
  fixed, but the engine does not co-schedule several offers.
- Guardrail failures report a human-readable string; a real service would want a
  structured code alongside it.
- `evaluate_offer` asserts its own output against `simulate.validate` before
  returning. That is deliberate — a wrong schedule should be a crash, not a
  plausible-looking JSON payload — but it does mean a latent bug surfaces as an
  `AssertionError` rather than a graceful failure.

## Tests

68 tests, split by layer: `test_shapes.py` (creditor rules, no cash),
`test_simulate.py` (the ledger walk and the validator), `test_engine.py`
(end-to-end and Part 2). The provided `test_cases.py` and `test_smoke.py` pass
unmodified.

`simulate.validate` re-derives every hard constraint in §5 from the output rows,
including replaying the whole ledger independently — so the tests check the
answer rather than re-running the code that produced it. Several tests feed it
deliberately broken schedules to confirm it actually catches things.

Mapping to the coverage the assignment asks for:

| Required | Test |
|---|---|
| even / staircase / balloon | `test_case1_pays_evenly_and_banks_the_fee_immediately`, `test_case4_holds_the_token_floor_until_the_tier_bites`, `test_case3_defers_into_a_balloon` |
| token-pay and tier floors | `test_token_cap_lifts_the_floor_by_one_cent_once_exhausted`, `test_zero_token_pays_forbids_the_base_minimum_outright`, `test_tiers_are_applied_as_a_running_maximum`, `test_balloon_still_obeys_the_token_cap_inside_the_early_run` |
| `max_segments` cap | `test_staircase_never_exceeds_max_segments_distinct_levels`, `test_single_segment_requires_the_total_to_divide_evenly` |
| exact sum | `test_exact_sum_holds_on_every_feasible_case`, `test_every_staircase_hits_the_total_exactly_and_never_decreases`, `test_staircase_solves_awkward_divisibility` |
| same-day ordering, balance hits exactly 0 | `test_credits_land_before_debits_on_the_same_day` |
| horizon limit | `test_cadence_stops_at_the_horizon`, `test_the_horizon_date_itself_is_allowed`, `test_a_mid_month_cadence_clamps_without_drifting` |
| no fee before the first payment | `test_no_fee_is_collected_before_the_first_payment_date`, `test_a_fee_only_date_carries_no_bank_fee` |
| both Part 2 minima | `test_case2_reports_both_minima_within_guardrails`, `test_case2_lump_sum_is_genuinely_the_smallest_that_works`, `test_case2_increment_is_genuinely_the_smallest_that_works`, both guardrail tests, `test_money_cannot_fix_a_schedule_the_creditor_would_never_accept` |

The two "genuinely the smallest" tests assert minimality from both sides — one
cent less must be infeasible — rather than just checking the reported number.

## Changes to the scaffold

`feasibility/models.py` was provided and is otherwise untouched. Three edits:

1. `Offer.current_balance_cents` renamed to `creditor_balance_cents` per §3, with
   a read-only property keeping the old name working, and a loader that accepts
   either JSON key.
2. `offer_total_cents` / `program_fee_cents` now round half-up via `money.py`
   instead of using `round()`.
3. Nothing else — the date helpers are used as given.

`cases/*.json` are unmodified.
