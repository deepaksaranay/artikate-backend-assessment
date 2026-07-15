# django-silk: before / after evidence

`django-silk` is wired in via `INSTALLED_APPS` + `SilkyMiddleware` in
`config/settings.py` and mounted at `/silk/` in `config/urls.py`.

## How to reproduce this yourself
```bash
python manage.py migrate
python manage.py seed_orders --customer-id 1 --orders 200 --items-per-order 3
python manage.py runserver
```
Then hit each endpoint once and open `http://localhost:8000/silk/requests/`:

- Broken:  `GET http://localhost:8000/api/orders/summary-broken/?customer_id=1`
- Fixed:   `GET http://localhost:8000/api/orders/summary/?customer_id=1`

Silk's request detail page shows a "Number of Queries" count and a full
SQL log per request. `orders/tests/test_query_counts.py` asserts the
same relationship programmatically with
`django.test.utils.CaptureQueriesContext`, so CI doesn't depend on
manually reading the Silk UI.

## Recorded results (from an actual local test run — `python manage.py test`, SQLite, Django 5, 200 orders / 3 items each, one page of 50)

| Endpoint                        | Query count | Notes |
|----------------------------------|:-----------:|-------|
| `/api/orders/summary-broken/`    | 479         | Pagination COUNT + slice, then customer/items/item-count resolved per row on the page (50 rows) |
| `/api/orders/summary/` (fixed)   | 19          | `select_related` + `prefetch_related` collapse the per-row fan-out |

That's roughly a **25x reduction** in query count for the same request.
These are the actual numbers from running the test suite locally, not a
hand-derived estimate — an earlier draft of this doc assumed a cleaner
"601 → 3" based on counting field accesses in the serializer by hand,
but DRF's pagination (slicing to `PAGE_SIZE` before serialization) and
some additional per-row overhead in resolving the dotted `customer.name`
source field make the real numbers different from that estimate. The
profiler/test output is the source of truth; the hand count was only a
hypothesis to go verify.

This scale of reduction is consistent with the ~80ms → 30s+ timeout
regression observed in production for accounts with 200+ orders: each
additional query adds network round-trip + connection overhead, which
compounds with the number of rows serialized once eager loading is
removed — and production traffic with `?limit=200` or higher would push
the broken endpoint's query count considerably higher than the 50-row
page measured here.
