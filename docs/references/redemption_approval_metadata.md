# Redemption approval metadata

When a learner redeems an assignment that came from an approved Browse and Request learner credit request,
`AssignedLearnerCreditAccessPolicy.redeem()` adds two keys to the `metadata` it sends enterprise-subsidy, which stores
them on the transaction. Browse and Request budgets are spend cap policies: their `redeem()` goes through
`assignment_request_redeem()`, which hands off to the assigned policy while the request is still `approved` and marks
it `accepted` afterwards.

| Key | Value |
| --- | --- |
| `approved_by` | The reviewer's email (`LearnerCreditRequest.reviewer.email`). |
| `approved_on` | `LearnerCreditRequest.reviewed_at`, as an ISO 8601 string. |

enterprise-subsidy returns them as `approved_by` and `approved_on` on its admin transaction list, when asked with
`?include_approval_details=true` (see `docs/references/transaction_approval_details.md` in that repo).

## Gotchas

- **The keys are set on the server only.** Learners call the redeem endpoint, which forwards the request's
  `metadata`. `SubsidyAccessPolicyRedeemRequestSerializer.validate_metadata()` drops `approved_by` and `approved_on`
  for every policy type (`APPROVAL_METADATA_KEYS`), and `_metadata_with_approval()` drops them again before adding the
  real ones, which covers the admin redemption tools too.
- **Only requests in `approved` or `accepted` state count, and only with a reviewer.** A cancelled request's assignment
  can be re-allocated, but its `reviewer` is whoever cancelled it. A deleted reviewer (`SET_NULL`) leaves nothing to
  record. In both cases the transaction simply has no approval details.
- **Not backfilled.** Transactions redeemed before this shipped have `null` for both fields.
- **Metadata that isn't a JSON object is passed through untouched.** enterprise-subsidy rejects it.
- **One extra query per assigned-policy redemption** (the request and its reviewer, joined).
- **The approver's email is stored in the ledger, and nothing retires it yet.** It stays on the transaction, and on
  the warehouse copy, after the admin's account is retired. enterprise-subsidy has no retirement path today. The
  planned ledger scrub (ENT-12467, fix F5) must add `metadata.approved_by`. That email belongs to the reviewer, not to
  the transaction's learner, so a scrub keyed on the learner's `lms_user_id` won't find it. enterprise-subsidy only
  returns it to callers that opt in.
- **Split-funded redemptions never carry it in V1.** A budget can be a split leg only if it is a spend cap policy with
  Browse and Request off (multi-plan tech spec KD-10, planner ENT-12430), so a redemption of an approved request is
  never split. The redeem serializer drops learner-sent keys before any split call. If a later version lets these
  budgets split, pass `_metadata_with_approval()`'s output to `create_split_redemption()` (ENT-12440): enterprise-subsidy
  copies `metadata` onto every leg, and its split response hides the two keys like every other transaction response.
- **Learners must not see it, and they read transaction `metadata`.** The redeem response and can-redeem's
  `redemptions` pass enterprise-subsidy's transactions to the learner as they are. enterprise-subsidy removes these two
  keys from `metadata` in every response, and only returns them as fields on its admin list when asked.
- **Deploy enterprise-subsidy first.** Until its `metadata` fix is live, learners would see the approver's email in
  the redeem and can-redeem responses.
