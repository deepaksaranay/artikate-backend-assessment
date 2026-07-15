# ANSWERS.md

## Interpretation notes
A couple of places in the brief were underspecified; stating my
interpretation here per the instructions rather than guessing silently:

- Section 1 says "no code change was made to that view." I interpreted
  this as: the view *file* was untouched, but a shared queryset helper it
  depends on changed during the deploy — see `docs/incident_log.md`. This
  lets the scenario make sense (a regression appeared without a diff to
  the view) while still giving a concrete, reproducible N+1 to fix.
- Section 3's scaffold used a plain thread-local. I implemented the
  actual `TenantManager`/middleware with `contextvars.ContextVar` from
  the start, rather than building the thread-local version and then a
  separate async-safe version, since the async failure mode is real and
  contextvars is a strict improvement with no sync-side downside. The
  reasoning for why is answered in full below.
- Section 4: answering questions **A** and **C** (Django Admin
  performance and File Upload security), per "answer any two of three."

---

## Section 1 — see `docs/incident_log.md`
Full investigation narrative, root-cause justification, and profiler
before/after are in `docs/incident_log.md` and `docs/silk_before_after.md`
as requested (kept out of this file since the brief asks for the incident
log to live separately from the numbered written answers).

---

## Section 2 — SIGKILL question
Answered in full inside `DESIGN.md` under "In-flight tasks and SIGKILL,"
since the brief asks for this to live alongside the architecture
reasoning. Short version: with `task_acks_late=True` and
`worker_prefetch_multiplier=1` (both set in `config/settings.py`), a
SIGKILL'd worker's unacknowledged task is redelivered to another worker
rather than lost, at the cost of possible duplicate sends if the crash
happens after the provider call succeeds but before Celery records
completion.

---

## Section 3 — async failure modes of thread-local tenant scoping

**Why thread-locals fail under async Django.**
A `threading.local()` object stores one value per OS thread — anything
written to it is visible to, and only to, code running on that same
thread. That model matches classic sync/WSGI Django: one request is
handled start-to-finish by one thread, so "set tenant on entry, read
tenant during the view, clear tenant on exit" is safe.

Async Django (ASGI, `async def` views, or any view awaiting
async ORM/HTTP calls) breaks that assumption. An ASGI server typically
runs a small pool of OS threads, each running an **asyncio event loop**
that multiplexes many concurrent requests as separate `asyncio.Task`
objects **on the same thread**. Whenever an `async def` view hits an
`await`, control can be handed back to the event loop, which may then
resume a *different* request's task on that same thread before your
`await` completes. A thread-local can't tell these two tasks apart —
they're the same thread. Concretely: Request 1 (tenant A) sets the
thread-local, awaits something (e.g. an async DB call or HTTP call),
control switches to Request 2 (tenant B) on the same thread, which
overwrites the thread-local with tenant B, and when Request 1 resumes
after its `await`, it reads back **tenant B's ID** — a direct
cross-tenant data leak, not a crash, which makes it worse: nothing
throws an error, a customer just silently sees someone else's orders.

A second, related failure mode: cleanup. The middleware's
`finally: reset()` still runs per *request*, but if a thread is reused
by the ASGI server to interleave two requests as described above, the
"clear on exit" of request 1 can fire in between request 2's `await`
points, wiping tenant context that request 2 is mid-way through relying
on.

**What I would change (and did change) — `contextvars.ContextVar`.**
Python's `contextvars` module was designed specifically for this
problem. Unlike a thread-local, a `ContextVar`'s value is attached to
the current **execution context**, and `asyncio` automatically makes a
shallow copy of the current context for every new `Task` it creates. So
when Request 1's task and Request 2's task are interleaved on the same
thread, each `Task` carries its own independent copy of the tenant
`ContextVar` — setting it in Request 2's task cannot affect the value
seen inside Request 1's task, even though they share a thread. `.set()`
returns a `Token` that `.reset(token)` uses to restore the *previous*
value precisely (rather than blindly clearing to `None`), which also
makes nested `tenant_context(...)` usage (e.g. a background job running
inside an already-tenant-scoped context) correct.

This is exactly what `tenants/context.py` implements
(`contextvars.ContextVar` instead of `threading.local()`), and it costs
nothing on the sync/WSGI side — `ContextVar` behaves correctly there too,
since a sync request handled on one thread with no concurrent tasks is
just the trivial case of the same mechanism.

---

## Section 4A — Django Admin Performance (500,000+ records)

A primary-key index doesn't help admin list-view performance much,
because the slow part usually isn't "find row by PK" — it's everything
the changelist does *around* that. Three concrete causes and fixes:

**1. `list_display` triggering related-object queries per row.**
If `list_display` includes a field that crosses a `ForeignKey`
(e.g. `"customer__name"`) or a callable/property that touches a related
object, Django's admin issues one query per row to resolve it — the
classic admin-specific N+1. Fix: set
`list_select_related = ("customer",)` on the `ModelAdmin` so the
changelist query does a JOIN instead of per-row lookups. For
`ManyToMany` or reverse-FK fields shown via a method, there's no
admin-level prefetch hook, so I'd override `get_queryset()` on the
`ModelAdmin` and call `.prefetch_related(...)` there directly.

**2. `show_full_result_count` running a full `COUNT(*)` on every page
load.** By default, Django admin shows "X results (500,431 total)" —
that total requires a full, unfiltered `COUNT(*)` on the table on
*every single changelist request*, which on a 500k+ row table (and
worse if there are active filters requiring a filtered count) is
frequently the single most expensive part of the page. Fix: set
`show_full_result_count = False` on the `ModelAdmin`. This shows "X
results (Show all)" and defers the exact total to only when explicitly
requested, avoiding the COUNT on every page load.

**3. Default (or missing) `search_fields` causing `LIKE '%term%'` table
scans, and unindexed `list_filter` columns causing full scans per
filter click.** A leading-wildcard `LIKE` (`icontains`, which is what
`search_fields` uses by default) cannot use a standard B-tree index at
all — Postgres/MySQL still have to scan matching rows. On 500k+ rows
this is slow per search. Fix: for actual substring search at this scale,
either move to a `SearchVector`/`GIN` index (Postgres full-text search)
or, if the field is realistically prefix-searched, drop the leading
wildcard by using `field__istartswith` via a custom filter. Separately,
every column listed in `list_filter` should have a database index (an
explicit `models.Index` in `Meta.indexes`, or `db_index=True` for a
single column) — `list_filter` on an unindexed status/date column
causes a full table scan every time someone clicks that filter.

**Trade-off acknowledged:** `list_select_related` and
`prefetch_related` in `get_queryset()` trade query *count* for query
*size* — a JOIN across a wide related table can itself get slow at scale
if the related table is also huge; at genuinely large scale I'd profile
the JOIN specifically rather than assume select_related is free.
`show_full_result_count = False` trades away the exact total count
being visible by default, which some admin users rely on — I'd flag that
UX change rather than make it silently.

---

## Section 4C — File Upload Security

Five attack vectors specific to file uploads, and Django-application-layer
mitigations for each (explicitly not CDN/WAF):

**1. Content-type / extension spoofing (executing an uploaded file as
something it isn't).** An attacker uploads `shell.php.jpg` or a `.jpg`
that's actually a PHP/JS payload, relying on the server trusting the
client-supplied `Content-Type` header or the filename extension. Fix: never
trust `request.FILES['file'].content_type` (client-supplied, trivially
forged); instead sniff actual content — e.g. read the first bytes and
validate against a real image library (`PIL.Image.open(...).verify()` for
images) rather than the extension, and re-encode/re-save the file through
Pillow rather than storing the uploaded bytes verbatim, which strips
anything that isn't valid image data.

**2. Path traversal via the filename.** A filename like
`../../settings.py` or `../../../etc/passwd`-style payload, if
concatenated directly into a storage path, can write outside the
intended upload directory. Fix: never use the client-supplied filename
directly for the storage path. Django's `FileField`/`ImageField`
already run the filename through `get_valid_filename()` and (with the
default storage backend) generate a de-duplicated, sanitized name — the
mitigation here is making sure no custom `upload_to` callable
re-introduces raw user input into the path, and explicitly rejecting
filenames containing `..` or path separators if a custom storage
backend is used.

**3. Unrestricted file size enabling denial-of-service.** A multi-GB
upload can exhaust disk, memory (if buffered), or worker time. Fix: set
`DATA_UPLOAD_MAX_MEMORY_SIZE` and `FILE_UPLOAD_MAX_MEMORY_SIZE` in
settings so Django rejects oversized uploads before they're fully
buffered/written, and additionally validate `file.size` explicitly in
the form/serializer's `clean_file()`/`validate_file()` with a
business-appropriate cap (e.g. 5MB for an avatar), returning a 400
rather than accepting it.

**4. Malicious archive / decompression bombs.** If uploaded files are
ever unzipped/processed server-side (e.g. a "bulk import" ZIP), a
maliciously crafted archive can decompress to gigabytes from a small
upload ("zip bomb"), or contain path-traversal entries in its internal
filenames. Fix: never call `ZipFile.extractall()` on user input
directly; iterate `ZipFile.infolist()`, check each entry's
`file_size` against a cap and reject entries whose `filename` contains
`..` or an absolute path, before extracting anything.

**5. Stored XSS via uploaded file content served back to users.** An
uploaded "image" that's actually SVG (which can embed `<script>`) or an
HTML file, if served back with a `Content-Type` that lets the browser
render it inline, executes attacker JS in another user's session. Fix:
serve all user-uploaded files with `Content-Disposition: attachment`
(forces download, not inline render) and an explicitly whitelisted
`Content-Type` set by the server based on the *validated* file type
from mitigation #1 — never echo back a client-supplied content type —
and specifically reject SVG uploads for anything rendered inline
(profile pictures etc.) unless run through an SVG-sanitizing library
first.

**Trade-off acknowledged:** re-encoding images (mitigation #1) is real
CPU cost per upload and can degrade quality/strip metadata some users
want kept (e.g. photo EXIF for a photography platform) — I'd make that
an explicit product decision, not a silent side effect.
