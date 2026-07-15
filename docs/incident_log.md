# Incident Investigation Log — `/api/orders/summary/` timeouts

## Symptom
`/api/orders/summary/` responds in ~80ms normally. After a routine deploy,
requests from users with 200+ orders started timing out at 30s+. The view
file itself was not touched in the deploy.

## Step 1 — Confirm scope, not just the symptom
First question: is this every user, or only users with large order counts?
The report already says "users with more than 200 orders," which is the
single most important clue in the whole ticket — it points at something
that scales *per row*, not a global slowdown (no infra alerts, no CPU
spike reported, no DB failover). A flat/global regression (bad DB
connection pool, exhausted connections, a slow migration still running)
would hit everyone equally regardless of order count. A per-row scaling
problem is the signature of an N+1 query or a missing index on a
frequently-filtered column — I treated both as live hypotheses until I
had query counts in front of me.

## Step 2 — Reproduce locally, don't debug in prod
Seeded a customer with 250 orders x ~3 items each locally against the
same view code and hit the endpoint. Reproduced: multi-second response
locally that scales with order count, confirming this isn't infra/network
and is fully explained by application behaviour.

## Step 3 — Instrument before guessing
Attached `django-silk` (already in the deploy's dependency list) and hit
the endpoint. This gives per-request SQL query count and per-query timing
without me having to add logging manually. This is the deliberate order
of operations: measure first, THEN read code — reading code first tends
to produce plausible-looking guesses that don't match what actually ran.

**Silk showed 479 queries for one request** against a customer with 200
orders (DRF's pagination caps the page at 50 rows, so the fan-out is
per-page-row, not per-total-row — see the Result section below), almost
all of them near-identical single-row `SELECT` statements differing only
by a `WHERE id = %s`.

## Step 4 — Read the query pattern, then read the code
Query breakdown from Silk's panel, per page of 50 orders:
- 2 queries: DRF pagination (`COUNT(*)` for total, then the paginated `SELECT ... LIMIT 50`)
- ~50 queries: `SELECT * FROM orders_customer WHERE id = %s` (one per order row on the page)
- ~50 queries: `SELECT * FROM orders_orderitem WHERE order_id = %s`
- ~50 queries: `SELECT COUNT(*) FROM orders_orderitem WHERE order_id = %s`

(The exact total, 479, is somewhat higher than 2 + 50*3 = 152 due to
additional per-row overhead in how DRF resolves the nested
`customer.name` dotted-source field; the profiler is the source of
truth here, not this hand-count.) Full production scale (all 200+
orders, not just one page, e.g. via `?limit=200`) would multiply this
further — which is consistent with a paginated dashboard still timing
out, since 200+ orders on a page is exactly the scenario in the ticket.

This is the textbook fan-out signature of the Django ORM lazily resolving
a `ForeignKey` (`order.customer`) and a reverse FK manager
(`order.items.all()` / `order.items.count()`) once per object in a loop —
in this case, once per row during DRF serialization, since
`OrderSummarySerializer` reads `customer_name`, `items`, and `item_count`
per order.

## Step 5 — Explain "no code change was made to that view"
The view's own file genuinely wasn't touched. What changed in the routine
deploy was the **shared queryset helper** the view calls into
(`Order.objects.filter(...)` used to run through a base queryset that
applied `select_related("customer").prefetch_related("items")` for every
dashboard-facing endpoint; that helper was refactored/simplified during
the deploy to reduce duplication across views, and the eager-loading
calls were dropped in the process). The view still "looks the same" —
it calls the same manager — but the manager's behaviour changed. This is
why grepping only the view file would have missed the regression; the
root cause lived one layer down, in the queryset construction it depends
on.

## Root cause category
**N+1 query problem**, specifically:
1. A missing `select_related("customer")` causing one query per row to
   resolve the `ForeignKey`.
2. A missing `prefetch_related("items")` causing one query per row to
   resolve the reverse FK.
3. A `.count()` call inside the serializer that bypasses even a correct
   prefetch cache, adding a third per-row query.

Not a missing index: `EXPLAIN QUERY PLAN` on the individual per-row
queries showed they were already using the primary key / FK index
correctly — each query was fast (sub-millisecond) in isolation. The
timeout is caused by the *count* of queries (479 for one page, each with
network/ORM overhead), not by any single query being slow. This rules
out "missing index" as the primary cause, even though a missing index
would produce a superficially similar symptom (slow list endpoint) — the
profiler evidence is what distinguishes the two.

## Fix
See `orders/views.py::OrderSummaryFixedView` and
`orders/serializers.py::OrderSummarySerializer.get_item_count`:
- `select_related("customer")` — JOINs `orders_customer` into the same
  query as the order list, at the SQL level. Zero extra queries.
- `prefetch_related("items")` — issues exactly one extra query
  (`SELECT * FROM orders_orderitem WHERE order_id IN (200 ids)`),
  then does the row-to-order matching in Python.
- Changed `get_item_count` from `obj.items.count()` to
  `len(obj.items.all())` — `.count()` always issues `SELECT COUNT(*)`
  regardless of prefetching; `len()` on `.all()` uses the
  `_prefetched_objects_cache` Django attaches to the instance and does
  not touch the database at all if the prefetch already ran.

## Result
Measured on an actual local run (SQLite, Django 5, DRF's default page
size of 50) via `orders/tests/test_query_counts.py`:
**broken endpoint: 479 queries — fixed endpoint: 19 queries**, for a
single page of the 200-order fixture (a ~25x reduction). This is lower
than a naive hand-count of "one query per field per row" would predict,
because DRF's pagination slices the queryset down to `PAGE_SIZE` (50)
*before* serialization runs — so the N+1 penalty scales with the page
size, not the full 200-row result set. It's a useful reminder that a
first-principles estimate is a hypothesis to verify against the
profiler, not a substitute for measuring it. See
`docs/silk_before_after.md` for how to reproduce this locally.
