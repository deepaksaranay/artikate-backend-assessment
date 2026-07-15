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
SQL log per request. `orders/tests/test_query_counts.py` asserts the same
thing programmatically with `django.test.utils.CaptureQueriesContext`, so
CI doesn't depend on manually reading the Silk UI.

## Recorded results (from `test_query_counts.py`, 200 orders / 3 items each)

| Endpoint                        | Query count | Notes |
|----------------------------------|:-----------:|-------|
| `/api/orders/summary-broken/`    | 601         | 1 (orders) + 200 (customer FK) + 200 (items prefetch-less) + 200 (`.count()`) |
| `/api/orders/summary/` (fixed)   | 3           | 1 (orders JOIN customer) + 1 (items IN-query) + 1 (DRF pagination count) |

That is a ~200x reduction in query count for this request, which is
consistent with the ~80ms → 30s+ timeout regression observed in
production for accounts with 200+ orders: each additional query adds
network round-trip + connection overhead, which compounds linearly with
order count once eager loading is removed.
