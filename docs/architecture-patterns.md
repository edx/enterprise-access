## Reusable Patterns
A running list of architectural patterns we like, in terms of both code design
and system design.

### 1. Role-Based Access Control (edx-rbac)
Uses `edx-rbac` for fine-grained permissions with:
- **System roles** (e.g., `SYSTEM_ENTERPRISE_ADMIN_ROLE`, `SYSTEM_ENTERPRISE_OPERATOR_ROLE`)
- **Feature roles** (e.g., `CONTENT_ASSIGNMENTS_ADMIN_ROLE`, `SUBSIDY_ACCESS_POLICY_LEARNER_ROLE`)
- **Implicit access** via JWT claims and **explicit access** via database-assigned roles
- `@rules.predicate` decorators to define access rules
- Viewsets inherit `PermissionRequiredMixin` to enforce permissions

### 2. DRF Spectacular for API Documentation
- REST APIs use DRF Spectacular (`drf_spectacular`) for OpenAPI schema generation
- Separate **request** and **response** serializers for clear contracts
- `@extend_schema` decorators on viewset methods define explicit request/response types
- `inline_serializer` for error responses (401, 403, 404, 429)

### 3. Django REST Framework Patterns
- **ViewSet inheritance hierarchy**: `ModelViewSet` → `PermissionRequiredMixin` + `UserDetailsFromJwtMixin` → Domain-specific viewsets
- **Dynamic serializer selection** via `get_serializer_class()` method (different serializers for create vs. update vs. read)
- **Custom `@action` decorators** for domain-specific endpoints (e.g., `redeem`, `allocate`, `acknowledge_assignments`)
- **Pagination** with custom `PaginationWithPageCount` class
- **Filtering** using `django-filters` and custom filter backends

### 4. Celery for Asynchronous Tasks
- Celery tasks for background processing (emails, provisioning, data sync)
- Custom `LoggedTaskWithRetry` base class with automatic retry logic for common exceptions
- Task-specific error handling with state tracking via `django-celery-results`
- Idempotent task design with task result throttling to prevent duplicate execution

### 5. Single-Table Inheritance for Policies
- Custom implementation using a discriminator field (`access_method` or `policy_type`)
- Proxy models for different policy types (e.g., `PerLearnerEnrollmentCreditAccessPolicy`)
- Custom manager (`PolicyManager`) to automatically "cast" records to correct proxy model
- Encapsulates business logic specific to each policy type

### 6. Abstract Workflow Pattern (attrs + Django Models)
- Generic, reusable framework for multi-step processes (e.g., provisioning)
- Uses **`attrs`/`cattrs`** for structured data classes (workflow inputs/outputs)
- Django models (`AbstractWorkflow`, `AbstractWorkflowStep`) for persistence
- Steps execute sequentially, each producing output consumed by next step
- Idempotent core functions allow safe re-execution

### 7. BFF (Backend for Frontend) Pattern
- Aggregates multiple service calls into single endpoint
- **Context** → **Handler** → **ResponseBuilder** architecture
- Context stores request data, Handler implements business logic, ResponseBuilder formats output
- Reduces frontend complexity and API round-trips

### 8. Service Client Pattern
- Dedicated client classes for external services (`LmsApiClient`, `EnterpriseCatalogApiClient`, `LicenseManagerApiClient`, `BrazeApiClient`)
- Base classes: `BaseOAuthClient` (service-to-service) and `BaseUserApiClient` (user-context forwarding)
- Centralized error handling and logging
- `@backoff` decorators for automatic retry on transient failures

### 9. Model Patterns
- **`TimeStampedModel`** (from `django-extensions`) for automatic `created`/`modified` timestamps
- **`simple_history`** for model change tracking (audit trail)
- **`SoftDeletableModel`** for soft deletion (sets `is_removed` flag instead of deleting)
- **PII annotations** required on all models (`# no_pii` comment)

### 10. Factory Pattern for Testing
- **Factory Boy** (`factory.django.DjangoModelFactory`) for test data generation
- Faker library for realistic test data
- Factories support `LazyAttribute`, `SubFactory`, `LazyFunction` for dynamic values
- `manufacture_data` management command to generate test data via CLI

### 11. attrs/cattrs vs DRF Serializers
- **DRF Serializers**: API request/response validation and JSON transformation
- **attrs/cattrs**: Internal workflow data structures and business logic layer
- Clear separation: DRF at API boundary, attrs for internal typed data

### 12. Configuration Pattern
- Settings split by environment (`base.py`, `local.py`, `devstack.py`, `test.py`)
- Environment variables for sensitive config
- `SYSTEM_TO_FEATURE_ROLE_MAPPING` for role hierarchy

### 13. Caching Strategy
- Tiered caching (`edx-django-utils.cache.TieredCache`)
- Different timeouts for different data types (5 min default, 30 min for content metadata)
- Explicit cache invalidation on writes

### 14. Validation Pattern
- **Field-level** validation (format, length, regex)
- **Cross-field** validation (business rules across multiple fields)
- **Pre-write** validation in serializers before database operations
- Validation responses with structured error codes and developer messages

### 15. Use ddt to parameterize unit tests
- Improve test DRYness by using the `ddt` packages `@data` and `@unpack` decorators.

### 16. Evaluation harnesses own no domain logic
- An eval app (`apps/pathway_eval`) loads fixtures, calls production code, scores results, reports
- Pipeline logic — retrieval, translation, ranking — stays production code elsewhere; if the
  harness reimplements any of it, the harness is what gets measured
- Fixtures validate against the **real** request serializer, not a copy of its rules, so a
  contract change fails at load time rather than mid-run
- Ground-truth fixtures declare their own provenance in a machine-readable field
  (`ground_truth_status: placeholder | expert_authored`). Authoring ground truth outlasts
  building the harness, so "is this a real expectation?" must be queryable — a comment in a
  fixture cannot keep a placeholder out of a headline metric
- Incomplete ground truth **loads** and reports itself as unscoreable. It is neither a
  validation error (it must be visible and chaseable) nor a scored failure
- Diagnostics name their epistemic limits in the result. Where a credential can only probe
  rather than enumerate, the outcome is `NOT_FOUND_IN_INDEX`, not "absent" — an over-claimed
  negative drives the most expensive decisions

### 17. Search clients bind a credential to an index, not to a service
- Where two indexes need different credentials, make the wrong pairing unconstructable rather
  than validated: separate methods per index, and no parameter for the credential that must
  not be used there
- Guard against a *misconfigured* credential too, not just a miscalled one
- A degraded mode (unscoped search) requires both a settings flag and an explicit call-site
  argument, and is never reached by fallback — missing or expired scoping raises

### 18. Isolate per-subsidy failures when fanning out to enterprise-subsidy
A customer can own several subsidies, and one can become unreachable on its own while the others stay healthy.
Any loop that calls enterprise-subsidy once per subsidy should drop just the failing subsidy rather than abort,
so the learner still gets an answer for the healthy ones.

- **Know which status codes mean "this one subsidy".** A soft-deleted (or unknown) subsidy answers **403**, not
  404: enterprise-subsidy resolves the RBAC context through `Subsidy.objects`, which hides soft-deleted rows, so
  the permission check fails before the view runs. 404 only covers a subsidy that disappears after that check.
- **A 403 from every subsidy is not per-subsidy.** It looks the same as our own service credentials losing their
  role, so when *every* subsidy is unreachable, re-raise instead of degrading. Otherwise learners are quietly
  told nothing is available during what is really an outage. A 5xx always affects every subsidy and is always
  re-raised. See `UNREACHABLE_SUBSIDY_STATUS_CODES` in `subsidy_access_policy/subsidy_api.py`.
- **`can-redeem` fans out at two independent points.**
  `get_redemptions_by_content_and_policy_for_learner()` fetches the learner's transactions per subsidy, and
  `evaluate_policies()` separately calls `policy.can_redeem()` per policy, which calls the subsidy's `can_redeem`
  endpoint and doesn't catch `HTTPError`. `evaluate_policies()` re-reads `get_queryset()`, so the failing
  subsidy's policies must be excluded there too, or the second fan-out fails the request anyway.
- **`subsidy_record()` swallows `HTTPError` and returns `{}`,** so a dead subsidy's policy reports a null
  expiration and a zero balance rather than raising. Code that compares those fields across policies (for
  example `sort_subsidy_access_policies_for_redemption()`) must tolerate nulls.

### 19. Multi-write state transitions that also queue a Celery task: atomic writes, task on commit

When a job changes state, writes an audit row and then queues a Celery task (e.g. `expire_assignment()`), do the
writes inside `transaction.atomic()` and register the `.delay()` with `transaction.on_commit()`. Queuing inside the
block lets a fast worker run before the state is visible, and still sends the task if the commit then fails. The
trade-off is that a broker failure after the commit leaves the record in its final state with no task queued; the
exception surfaces to the caller (the nightly command reports it as a failure), but nothing retries it
automatically. The rollback only restores the database, so don't reuse a mutated in-memory model after the block
fails: load it again before retrying (the nightly job does this by reading fresh rows on its next run). In tests,
`TestCase` never runs `on_commit` callbacks on its own: wrap the call in `self.captureOnCommitCallbacks(execute=True)`.

### 20. Irreversible behavior ships behind a WaffleSwitch

PII clearing cannot be undone, so behavior that extends it (e.g. `COURSE_RUN_ENDED` expiration) is gated by a
switch in `enterprise_access/toggles.py`, off by default, and the switch must also stop PII clearing for rows
already recorded under that behavior. Use `override_waffle_switch` on the test class to turn it on.

`override_waffle_switch` used as a context manager or method decorator also writes its value into the switch's
request cache and never removes it, so it leaks into later tests in the same process. Add
`self.addCleanup(RequestCache.clear_all_namespaces)` (`edx_django_utils.cache`) in any test or class that uses it
that way. As a decorator on a `TestCase` class it only changes the database row, so it doesn't leak.

### 21. Catalog lookups on scheduled jobs: only a 404 is "no metadata"

A transient catalog failure must not be treated as "no metadata", or the job acts on incomplete data and records a
reason that is never recomputed. Let non-404 `HTTPError`s propagate so the per-item error handling skips the item
and the next run retries it, and never cache a failure as a miss.

### 22. Don't offset-paginate a queryset the loop shrinks

Expiring a record removes it from the filter that selected it, so `Paginator` over the live queryset skips records.
Freeze the primary keys first (`list(qs.values_list('pk', flat=True))`) and page over that.

### 23. `bnr_enabled` means "has requests to manage", not "can take new requests"

A policy's `bnr_enabled` (its `LearnerCreditRequestConfiguration` is active) stays True after the budget is
retired or its subsidy expires, so admins can still open the budget's Requests tab and decline what is pending.
Anything that decides whether a learner may *submit* a request must also require an enabled policy with a live
subsidy: use `get_policies_accepting_requests()` in `subsidy_access_policy/subsidy_api.py`, which `can-request`
and request creation share. Approval enforces the same rule separately in `can_allocate_all`. The BFF's
`has_bnr_enabled_policy` still gates on `bnr_enabled` alone.

### 24. Money-path state machines check the stored state under a row lock

A state-change method that checks `self.state` lets a copy loaded before another request or task moved the record
undo or repeat that move: `save(update_fields=...)` overwrites the row blindly, and simple-history records the stale
copy's other fields. For records where that can cost money (`LearnerCreditTopUp.transition_to()`), the method should:

- inside `transaction.atomic()`, reload with `self.refresh_from_db(from_queryset=Model.objects.select_for_update())`
  (Django 5.1+), check the change against the stored state, and save in the same block, so a failure in a `post_save`
  receiver rolls the change back too;
- return whether it changed the state, so callers act once per change (a replay or the losing side of a race gets
  `False`);
- refuse every other way of writing the state: make `save()` on an existing row require `update_fields` that don't
  name it, which also stops a full save of a stale copy writing its old state back;
- reload the row the same way before a partial save too, and re-apply only the `update_fields` values. simple-history
  snapshots the whole instance, so a stale or locally edited copy would otherwise add a history record that doesn't
  match the row.

The test database is SQLite, where `select_for_update()` does nothing: test with two copies of one row loaded
before either writes, which proves the stored-state check but not the lock.

### 25. Subsidy API connections: reuse, retry at the transport level, 503 when unreachable

Production reaches enterprise-subsidy through its public hostname, out through the NAT gateway and back in through
Cloudflare, and a TLS handshake is occasionally dropped (`SSLError ... UNEXPECTED_EOF_WHILE_READING`). By default
`requests` makes one attempt: "Max retries exceeded" in that message means none were made.

- **Always get a client from `get_versioned_subsidy_client()`.** It reuses one client per thread, so calls share
  open connections, and mounts an `HTTPAdapter` that retries with `SUBSIDY_CLIENT_RETRY`. It sets no timeout:
  calls that need one pass it themselves, as the transactions export does. A client is replaced after 60s because
  the NAT gateway silently drops connections idle for 350s, and a POST sent on one can't safely be retried. It's
  per thread rather than per request because nothing clears `RequestCache` between Celery tasks.
- **Retries happen in urllib3, not in `@backoff` around a client method**, because only urllib3 knows whether the
  request was sent. A failure to connect (refused, DNS, connect timeout) is retried for any method. A dropped
  handshake is retried only for a GET: urllib3 raises the same `SSLError` for it as for a response cut off after the
  request was sent, so a POST (a redeem, say) is never resent after one. A connection that broke after a GET was
  sent is retried once. `SubsidyClientRetry` stops two resends urllib3 would otherwise make: a request that timed
  out waiting for a response (urllib3 counts that as a read error, so it would rerun a slow transactions export),
  and a POST after any `SSLError` (urllib3 retries those for every method). HTTP responses are never retried:
  `respect_retry_after_header=False` matters, because otherwise a 503 with `Retry-After` comes back as a
  `RetryError` instead of an `HTTPError`, and skips every `except HTTPError` handler.
- **Connection errors aren't `HTTPError`s.** `SSLError`, `ConnectionError` and `Timeout` get past the
  `except HTTPError` handlers in `subsidy_record()`, `credit_available()` and `LmsApiClient.get_enterprise_user()`.
  A view that calls the Subsidy API should turn them into `SubsidyAPIUnavailableException` (503), as
  `credits_available` does. It should catch `HTTPError` there too: a 5xx (a Cloudflare 525, a 502) isn't retried,
  and `aggregates_for_policy()` doesn't catch it. Inner handlers that mean to handle an `HTTPError` (a soft-deleted
  subsidy's 404) run first. Such a handler also catches LMS and catalog failures, so don't name the Subsidy API in
  its log message.
- **To test retries end to end**, patch `urllib3.connectionpool.HTTPConnectionPool._make_request` with one outcome
  per attempt (see `GetVersionedSubsidyClientTests`). Patching higher, e.g. `HTTPAdapter.send`, skips the retry
  logic. The root `conftest.py` clears cached clients between tests.
### 26. Portable features: a pure core behind ports, one composition root

When a feature should be reusable outside this service (another backend, a notebook, an offline harness), keep its
logic in a `core/` package that imports only the standard library, and reach Django, HTTP clients and model SDKs
through `typing.Protocol` ports implemented in `adapters/` (one outside dependency each). One `wiring.py` reads
settings and builds the adapters; views and management commands call it. Pass request-bound things in as callables
(the `pathways/catalog_access.py` pattern) rather than reaching for `crum`. Guard the boundary with a test that parses
the core's imports (`personalized_search/tests/test_core.py`). Example: `apps/personalized_search`.

### 27. Stripe webhook handlers: let a broker error fail the webhook, and queue once-per-event tasks last

The Stripe webhook view re-raises handler errors on purpose, and Stripe redelivers a failed webhook for up to three
days, so a handler needs no outbox of its own to survive a broker outage: let `.delay()` raise.

Every redelivery runs the handler again, so for a task that must run once per Stripe event:

- skip queuing it when the event's `StripeEventData.handled_at` is set: check `_event_already_handled(event)`, as
  `_queue_checkout_segment_event` and `_queue_email_once_per_event` do, rather than repeating the query;
- queue it as the handler's **last** step, after any work that can raise (license-manager calls, a missing renewal
  raised on purpose to make Stripe retry). A handler that keeps failing is never marked handled, so a task queued
  before that work would be queued on every redelivery, for longer than e.g. Segment de-duplicates a `messageId`.
  The trade-off: the handler's other `.delay()` calls (e.g. emails) come before it, so a broker error that hits only
  the last `.delay()` fails a webhook whose emails were already queued, and the redelivery queues them again. A
  sustained outage fails the earlier calls first, so only a brief broker failure can send those emails twice;
- make the task tolerate the rare second run (a broker error after the earlier work), e.g. with a fixed Segment
  `messageId`;
- if the task sends to Segment, use `track_event_or_raise` so the Celery retry covers delivery. `track_event` only
  queues the event for analytics-python's background thread and swallows errors.

### 28. View-only admins with history: subclass `ViewOnlyHistoryAdmin`

Returning `False` from `has_add_permission`, `has_change_permission` and `has_delete_permission` makes a Django admin
view-only, but not under `SimpleHistoryAdmin` (django-simple-history 3.13). Its version page
(`<pk>/history/<history_id>/`, `history_form_view`) builds the form without Django's view-only exclusion, so it:

- renders every field as an editable input, and every foreign key as a `<select>` listing every related row (for
  example every `User`);
- checks only the **view** permission, then saves a valid POST through `save_model()`. The Revert button is hidden,
  but a hand-made POST still writes the row.

`customer_billing.admin.ViewOnlyHistoryAdmin` makes every field read-only and refuses that POST. Use it for any
view-only admin that keeps history, and test the POST to the version URL.

### 29. Scheduled jobs that select by time window: anchor "now" to the schedule

A cron job that picks records in `[now + lead, now + lead + interval)` covers each record exactly once only if
consecutive runs start exactly one interval apart, and pods start late by a different few seconds or minutes each
time. A later start leaves a gap between two runs' windows (nothing sent); an earlier one, an overlap (sent twice).
Round `now` down to the scheduled unit, e.g. `timezone.now().replace(minute=0, second=0, microsecond=0)` for a job
scheduled on the hour, and test two consecutive runs with different start delays (see `send_renewal_reminder_emails`).
When the job selects from a local copy such as `StripeEventSummary` and queues a task, pass the task the value the
record was selected by (e.g. the period end), and have the task skip when the source of truth no longer matches: the
copy can be stale, and the task runs later.

### 30. `stripe_api` getters are cached: call Stripe directly when a decision depends on current state

The `@stripe_cache()` getters (`get_stripe_subscription`, `get_upcoming_invoice`, ...) return a copy up to 60s
(`DEFAULT_STRIPE_CACHE_TIMEOUT`) old, so for a check like "is this still active?" call `stripe.<Resource>.retrieve`
directly (see the cancel endpoint, and `_get_renewing_subscription` in `customer_billing/tasks.py`). The key holds
every argument (`stripe_<function>_<first>:<rest>`), so each of a customer's subscriptions gets its own upcoming
invoice; a one-argument key stays `stripe_<function>_<id>`, which the billing views rebuild to drop a cached customer.
In tests, patch the getter, or patch the `stripe.<Resource>` call to return a real object built with
`stripe.<Resource>.construct_from(data, stripe.api_key)`, not a plain dict. A dict has `.get` where a `StripeObject`
doesn't, so it hides that bug, and it has no `.to_dict()`. Clear `TieredCache` before and after.

### 31. Match a self-service renewal to a Stripe period with one helper

A checkout intent can have more than one Stripe subscription, so a renewal belongs to a Stripe period only when it
has the same `stripe_subscription_id` and its `effective_date` is on the period start's UTC date (ADR 0035). Use
`SelfServiceSubscriptionRenewal.for_stripe_period()` for every such lookup instead of filtering
`checkout_intent.renewals` by date, so all handlers agree on which renewal pays for which period. Read the period
from a Stripe subscription payload with `customer_billing.utils.get_subscription_period()`: Stripe puts it on the
subscription item, not the subscription.

### 32. Read remote data before taking row locks; validation inside the lock reads the cache

When a write under `select_for_update()` is validated against data from another service (e.g. `SubsidyAccessPolicy.save()`
runs `clean_spend_limit()`, which reads the subsidy's `total_deposits` through `subsidy_record()`), fetch that data
before `transaction.atomic()` opens, so the lock is never held across a network call:

- **Clear the cache, then read.** `subsidy_record()` is request-cached and returns a cached record even with
  `raise_on_error=True`, so call `policy.clear_cached_subsidy_record()` first. A record cached earlier in the request,
  or by an earlier Celery task in the same worker, may predate the change you are about to rely on.
- **Inside the block, validation reads the warm cache** and makes no network call. A failed read happens before any
  write, so it is safe to retry.
- **A validation failure may be a race, not a real failure.** The rows read under the lock can include a change whose
  remote counterpart landed after your read (e.g. another top-up's spend-limit raise, without its deposit). Let the
  block roll back, read the remote data again, and treat the failure as retryable if it changed. Only the check that
  uses the remote data can fail this way: `full_clean()` keys its errors by field, so when that field (`spend_limit`)
  isn't among them, another validator failed and a retry would fail the same way.
- **Don't rely on the model's validation to refuse an unusable row.** `clean_spend_limit()` skips inactive budgets,
  and nothing refuses a retired one, so check `policy.is_redemption_enabled` under the lock yourself.
- **Lock rows in one fixed order** (e.g. the policy, then the top-up) and re-check the state under the lock, since the
  record may have moved while you were reading.
- **Call it outside any transaction.** Inside one, the block is a savepoint, and InnoDB keeps its row locks after the
  savepoint rolls back, until the outer transaction ends. Wrap a view that calls it in
  `transaction.non_atomic_requests`, in case `ATOMIC_REQUESTS` is on, and test `resolve(url).func._non_atomic_requests`.
- **Testing:** under `TestCase`, `connection.in_atomic_block` is always `True`; use a `TransactionTestCase` and record
  `connection.in_atomic_block` from the mocked client to prove the call happened outside the block. Example:
  `customer_billing/top_up_fulfillment.py`, `docs/references/learner_credit_top_ups.md`.

### 33. Waffle switches in tests: clear the request cache before relying on a class-level override

`WaffleSwitch.is_enabled()` caches each switch's value in the `RequestCache`, and nothing clears it between tests.
`override_waffle_switch` as a **context manager** writes its value into that cache (and leaves it there on exit);
as a **class decorator** it only sets the switch in the database. So a test class decorated to turn a switch on
reads a stale "off" if any earlier test read the switch while it was off, and fails only in some run orders.
A class that relies on the decorator calls `RequestCache.clear_all_namespaces()` at the start of `setUp`, not only
in a cleanup (see `TestAnnualRenewal`); a test that uses the context manager adds
`self.addCleanup(RequestCache.clear_all_namespaces)`. In code, check a cheap pure condition before the switch
(`is_renewed_term(...) and ssp_paid_renewal_enabled()`), so most events never read it.

### 34. A task that waits for another webhook: bounded `self.retry(countdown=...)`, never `max_retries=`

Stripe doesn't order webhook deliveries, so a task queued by one event can run before the handler of another has
recorded what the task relies on (e.g. `invoice.payment_failed` setting `in_renewal_grace_period` after the
`past_due` update queued the failed payment email). Bind the task (`bind=True`), check the stored state, and wait
with `raise self.retry(countdown=...)` while `self.request.retries` is under a small constant; then fall back to
what is true without that state (see `send_renewal_failed_payment_email_task`).

- Don't pass `max_retries` to `self.retry`: Celery stores it on the shared task object as `override_max_retries`,
  which then caps the autoretries (`LoggedTaskWithRetry.retry_kwargs`) of every later run of that task in the
  worker. Keep the constant at most the task's `max_retries` (Celery's default, 3), or `self.retry` raises
  `MaxRetriesExceededError` instead of reaching the fallback.
- `self.request.retries` also counts autoretries of transient errors, so those shorten the wait. That is fine when
  the fallback is safe.
- In tests, `task.apply(args=..., throw=False)` runs the retries eagerly (without the countdown), so one test
  drives the whole wait and fallback; wrap `retry` with `mock.patch.object(task, 'retry', wraps=task.retry)` to
  assert the countdown.

### 35. Trusted keys in caller-supplied metadata: set them on the server and drop the caller's

The policy redeem endpoint forwards the request's free-form `metadata` to enterprise-subsidy, which stores it on the
transaction. A learner can call that endpoint, so any key that downstream readers treat as a fact (like
`approved_by`) must come from our own records, and a same-named key in the request must be removed, not just
overwritten when we have a value. Strip it where the request enters (the request serializer), not in one policy
type's `redeem()`, or the other policy types keep the hole. See `APPROVAL_METADATA_KEYS`.

### 36. Deposits to enterprise-subsidy: always send an idempotency key, and a new one for new money

Send `idempotency_key` with every `create_subsidy_deposit` call. Without one, openedx-ledger keys the deposit by ledger,
quantity and sales contract reference ID, so an equal deposit under the same reference ID to another budget of the same
subsidy fails as a duplicate. Derive the key from the record that stands for the deposit (a top-up's `lc-top-up-<uuid>`),
or make it random (the admin tool's `policy-<policy uuid>-deposit-<uuid4>`), never from the amount and reference ID: a
repeated key returns the original deposit with a 200 and adds no funds. With a fresh key per call, overlapping deposits
all go through, so raise `spend_limit` on the stored row under a lock (pattern 32), and answer a failure that can follow
a deposit (a 5xx, no response, a failed raise) with "the deposit may exist", not a resubmit. See
`docs/references/admin_deposit_funds.md`.

### Key Takeaways for Implementation:
- Check permissions early using `@permission_required` decorator
- Use separate serializers for request/response
- Background tasks should be idempotent and retryable
- Leverage `attrs` for internal data structures, DRF serializers for API contracts
- All database writes should have corresponding history tracking
- Use factory pattern for all test data creation
