"""Feature toggles for enterprise-access."""

from edx_toggles.toggles import WaffleFlag, WaffleSwitch

ENTERPRISE_ACCESS_NAMESPACE = 'enterprise_access'
ENTERPRISE_ACCESS_LOG_PREFIX = '[enterprise_access] '


# .. toggle_name: enterprise_access.enable_multi_license_entitlements_bff
# .. toggle_implementation: WaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables multi-license entitlements behavior in the BFF.
#     When enabled, learner dashboard responses include the v2 multi-license
#     schema and license-to-catalog indexing, and legacy subscription selection
#     follows the ENT-11672 first-activated rule.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-04-03
ENABLE_MULTI_LICENSE_ENTITLEMENTS_BFF = WaffleFlag(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.enable_multi_license_entitlements_bff',
    __name__,
    ENTERPRISE_ACCESS_LOG_PREFIX,
)


def enable_multi_license_entitlements_bff():
    """Return whether multi-license BFF behavior is enabled."""
    return ENABLE_MULTI_LICENSE_ENTITLEMENTS_BFF.is_enabled()


# .. toggle_name: enterprise_access.personalized_search_enabled
# .. toggle_implementation: WaffleFlag
# .. toggle_default: False
# .. toggle_description: Turns on the Personalized Search (chat) endpoints under
#     /api/v1/personalized-search/ for the users it is enabled for; everyone else gets 404.
#     A WaffleFlag, so it rolls out per user, group or percentage. The learner portal shows the
#     tab from the LMS flag enterprise.personalized_search_enabled; enable this one first, for the
#     same users, so a visible tab never meets a 404.
# .. toggle_warning: Do not enable this outside stage until learner-data retirement ships: the chat tables
#     keep learner-written text and the PII retirement path is deferred (see apps/personalized_search/models.py).
#     Unlike the pathway switches, this is a flag so it can roll out per user. It is
#     safe from URL overrides only while WAFFLE_OVERRIDE is off (the django-waffle default; asserted
#     in tests) and the flag's own "Testing" mode is never turned on in Django admin.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-03
PERSONALIZED_SEARCH_ENABLED = WaffleFlag(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.personalized_search_enabled',
    __name__,
    ENTERPRISE_ACCESS_LOG_PREFIX,
)


def personalized_search_enabled():
    """Return whether the Personalized Search endpoints are on for the current request's user."""
    return PERSONALIZED_SEARCH_ENABLED.is_enabled()


# .. toggle_name: enterprise_access.personalized_search_debug
# .. toggle_implementation: WaffleFlag
# .. toggle_default: False
# .. toggle_description: Lets the users it is enabled for use Personalized Search debug mode (the portal's
#     ?debug=true): per-turn model overrides, the debug catalog, the debug read-out and the debug menu.
#     enterprise-access superusers have debug mode without it. Debug mode also needs the environment switch
#     PERSONALIZED_SEARCH_DEBUG_OVERRIDES_ENABLED; with that off, nobody has it.
# .. toggle_warning: Add specific users only. Don't set Everyone, a percentage or Staff: debug overrides pick
#     costlier models and the read-out shows token and cost detail. Safe from URL overrides only while
#     WAFFLE_OVERRIDE is off and the flag's "Testing" mode is never turned on in Django admin.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-12
PERSONALIZED_SEARCH_DEBUG = WaffleFlag(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.personalized_search_debug',
    __name__,
    ENTERPRISE_ACCESS_LOG_PREFIX,
)


def personalized_search_debug_enabled():
    """Return whether the current request's user is on the Personalized Search debug flag."""
    return PERSONALIZED_SEARCH_DEBUG.is_enabled()


# .. toggle_name: enterprise_access.personalized_search_suggested_order
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Shows the Personalized Search "suggested order" (the plan block) in the results. When off,
#     the compose prompt doesn't ask for a plan, any plan the model writes is dropped, and the server doesn't add
#     one when the learner asks what to take first. A switch, not a flag, so the turn view and the offline harness
#     (which has no request) read the same value.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-13
PERSONALIZED_SEARCH_SUGGESTED_ORDER = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.personalized_search_suggested_order',
    __name__,
)


def personalized_search_suggested_order_enabled():
    """Return whether Personalized Search results include the suggested order (plan block)."""
    return PERSONALIZED_SEARCH_SUGGESTED_ORDER.is_enabled()


# Off by default, like other irreversible behavior (architecture pattern 20): the cron job runs nightly but deletes
# nothing until someone turns this on.
#
# .. toggle_name: enterprise_access.personalized_search_retention_purge
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Lets the Personalized Search 30-day retention purge (``purge_personalized_search_sessions``,
#     run daily by a cron job) delete. When on, each run deletes every conversation 30 days after its last message,
#     keeping learners' saved items. When off (the default), the run logs how many it would delete and deletes
#     nothing; ``--dry-run`` reports the same either way. A learner's own delete from History is not affected.
# .. toggle_warning: Deletes are permanent. The first run after turning it on deletes everything already past 30
#     days, so check a ``--dry-run`` first. Turning it off again only stops later runs.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-16
PERSONALIZED_SEARCH_RETENTION_PURGE = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.personalized_search_retention_purge',
    __name__,
)


def personalized_search_retention_purge_enabled():
    """Return whether the Personalized Search retention purge may delete (its switch is on)."""
    return PERSONALIZED_SEARCH_RETENTION_PURGE.is_enabled()


# A ``WaffleSwitch`` rather than a ``WaffleFlag``, deliberately. A switch is a single
# global boolean an administrator sets in Django admin; it takes no request, so it cannot
# be turned on per-user, by percentage, or by a ``?flag=1`` query string. Two consequences
# we want:
#
# * Nobody can enable an unreleased, paid pipeline for themselves by crafting a URL. Waffle
#   only ever honours query-string overrides for *flags*, and never for switches.
# * It is readable where there is no request at all -- the evaluation harness and the
#   management commands -- so one toggle governs the request path and offline runs alike.
#   ``WaffleFlag.is_enabled()`` off-request cannot express that.

# .. toggle_name: enterprise_access.learner_pathways_server_pipeline
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Enables the server-side learner pathways pipeline
#     (apps/pathways). When disabled, the careers and pathway endpoints return
#     HTTP 404, indistinguishable from endpoints that do not exist. No other code
#     path is affected, so rollback is turning this off rather than reverting
#     behaviour. Off by default because the pipeline issues paid model calls.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-09-10
LEARNER_PATHWAYS_SERVER_PIPELINE = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.learner_pathways_server_pipeline',
    __name__,
)

# A kill switch, and named as one: ``False`` leaves re-ranking **on**. The polarity is
# deliberate and is the opposite of the switch above.
#
# An enable-style switch defaulting to off would mean that turning the pipeline on gives
# you pathways assembled with no model input at all -- courses in retrieval order, no
# error, and a perfectly well-formed five-course response. That is precisely the silent
# degradation this pipeline has already been bitten by once (see ADR 0037 and the
# ``ordered_keys`` defect), and it should not be reachable by forgetting to set a second
# switch.
#
# There is no cost exposure in defaulting it on: with the pipeline switch off, no endpoint
# runs, and the only other caller is the evaluation harness, which bounds its own spend
# with ``max_calls`` and ``--dry-run``.
#
# This switch and ``CANDIDATE_HITS_PER_PAGE`` in ``course_retrieval.py`` are a matched
# pair: the wider candidate window is only worth its latency while re-ranking runs, so
# throwing this switch for cost reasons leaves that window's benefit unrealized. See the
# comment on ``CANDIDATE_HITS_PER_PAGE`` for the measured data behind that tradeoff.
#
# .. toggle_name: enterprise_access.learner_pathways_disable_candidate_rerank
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Kill switch for the model-backed candidate re-ranking step of
#     the learner pathways pipeline. Default False, meaning re-ranking runs. Turn it ON
#     to stop the pipeline issuing paid model calls while leaving pathways working:
#     re-ranking is the only step that calls an external model, and skipping it is a
#     supported degradation rather than a failure, because deterministic assembly still
#     produces a valid five-course pathway from the unordered candidate set. Use it as a
#     cost or latency control, or if a model provider is failing.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-09-10
LEARNER_PATHWAYS_DISABLE_CANDIDATE_RERANK = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.learner_pathways_disable_candidate_rerank',
    __name__,
)


def learner_pathways_server_pipeline_enabled():
    """Return whether the server-side learner pathways pipeline is enabled."""
    return LEARNER_PATHWAYS_SERVER_PIPELINE.is_enabled()


def learner_pathways_candidate_rerank_enabled():
    """
    Return whether model-backed candidate re-ranking is enabled.

    Reads the kill switch and inverts it, so callers ask the positive question and only
    this module has to know about the polarity.
    """
    return not LEARNER_PATHWAYS_DISABLE_CANDIDATE_RERANK.is_enabled()


# .. toggle_name: enterprise_access.assignment_course_run_ended_expiration
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Enables expiring assignments (and clearing their PII) once all known runs of
#     the assigned course have ended (COURSE_RUN_ENDED). When disabled, the nightly expiration job
#     ignores course run end dates, and PII is not cleared for assignments already recorded as
#     COURSE_RUN_ENDED. PII clearing is irreversible, so this stays off until product signs off, and
#     turning it off again is the rollback.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-10-13
ASSIGNMENT_COURSE_RUN_ENDED_EXPIRATION = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.assignment_course_run_ended_expiration',
    __name__,
)


def assignment_course_run_ended_expiration_enabled():
    """Return whether assignments expire (and have PII cleared) when their course runs have ended."""
    return ASSIGNMENT_COURSE_RUN_ENDED_EXPIRATION.is_enabled()


# .. toggle_name: enterprise_access.expire_requests_for_ended_budgets
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Lets the nightly ``expire_requests_for_ended_budgets`` command move Browse & Request
#     learner credit requests that are still awaiting review to ``expired`` once their budget is retired or
#     its subsidy has expired. When disabled, a run across every budget only logs what it
#     would expire. A run scoped with ``--enterprise-customer-uuid`` or ``--policy-uuid`` is a deliberate
#     operator action and expires requests whatever this switch says, so the behaviour can be checked one
#     customer at a time. The transition can't be undone in bulk, so this stays off until that check is done,
#     and turning it off again stops the nightly run.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-17
EXPIRE_REQUESTS_FOR_ENDED_BUDGETS = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.expire_requests_for_ended_budgets',
    __name__,
)


def expire_requests_for_ended_budgets_enabled():
    """Return whether the nightly job may expire requests awaiting review on budgets that have ended."""
    return EXPIRE_REQUESTS_FOR_ENDED_BUDGETS.is_enabled()


# .. toggle_name: enterprise_access.expire_assignments_on_retired_budgets
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Enables the nightly expiration job to expire allocated assignments (and the approved
#     Browse & Request requests behind them) once their budget is retired (BUDGET_RETIRED), without emailing
#     the learner. When disabled, a budget's retirement is ignored by expiration. An expired assignment is not
#     reopened, so this stays off until product signs off; turning it off again stops further expirations.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-24
EXPIRE_ASSIGNMENTS_ON_RETIRED_BUDGETS = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.expire_assignments_on_retired_budgets',
    __name__,
)


def expire_assignments_on_retired_budgets_enabled():
    """Return whether assignments expire (silently) once their budget is retired."""
    return EXPIRE_ASSIGNMENTS_ON_RETIRED_BUDGETS.is_enabled()


# A switch because it is read off-request, in Stripe webhook handlers and Celery tasks.
#
# .. toggle_name: enterprise_access.ssp_paid_renewal
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Enables the new paid-to-paid renewal flow for self-service (Teams /
#     Essentials) subscriptions. When on, a renewal provisions the next year's plan, a cancelled plan
#     stays active until its paid period ends, a failed renewal payment gets a grace period, and the
#     renewal receipt is sent only after the next year's plan is provisioned. When off, the current
#     renewal flow runs. Turning it off affects only events handled from then on and does not undo
#     work done while it was on.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2026-11-11
# .. toggle_target_removal_date: 2027-06-30
SSP_PAID_RENEWAL = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.ssp_paid_renewal',
    __name__,
)


def ssp_paid_renewal_enabled():
    """Return whether self-service paid-to-paid renewal handling is enabled."""
    return SSP_PAID_RENEWAL.is_enabled()


# A switch because it is a global kill switch, not a per-user rollout.
#
# .. toggle_name: enterprise_access.multi_plan_funding
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: Global kill switch for multi-plan learner credit funding. Multi-plan funding is on for a
#     customer only when this switch is on and Enterprise Customer Success has turned on
#     ``enable_multi_plan_funding`` in that customer's SubsidyRequestCustomerConfiguration (Django admin). Use
#     ``subsidy_request.api.is_multi_plan_enabled`` to check both. Turning the switch off stops multi-plan
#     funding for every customer without changing their settings.
# .. toggle_warning: This switch does not control the admin portal UI. The admin portal shows the multi-plan
#     funding UI from the LMS waffle flag ``enterprise.multi_plan_funding_enabled`` (edx-enterprise), so turn both
#     on together.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-11-24
MULTI_PLAN_FUNDING = WaffleSwitch(
    f'{ENTERPRISE_ACCESS_NAMESPACE}.multi_plan_funding',
    __name__,
)


def multi_plan_funding_enabled():
    """
    Return whether the global multi-plan funding switch is on.

    This is only the global half of the check. To ask whether a customer has multi-plan funding, use
    ``subsidy_request.api.is_multi_plan_enabled``.
    """
    return MULTI_PLAN_FUNDING.is_enabled()
