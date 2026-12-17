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
- **The approver's email is stored in the ledger.** It stays on the transaction after the admin's account is retired.
  enterprise-subsidy only returns it to callers that opt in.
- **Split-funded redemptions don't carry it yet.** enterprise-subsidy's split redemption endpoint copies the
  request's `metadata` onto every leg. When enterprise-access starts calling it (ENT-12440), pass the output of
  `_metadata_with_approval()` so each leg shows the approval.
- **Learners must not see it, and they read transaction `metadata`.** The redeem response and can-redeem's
  `redemptions` pass enterprise-subsidy's transactions to the learner as they are. enterprise-subsidy removes these two
  keys from `metadata` in every response, and only returns them as fields on its admin list when asked.
- **Deploy enterprise-subsidy first.** Until its `metadata` fix is live, learners would see the approver's email in
  the redeem and can-redeem responses.
