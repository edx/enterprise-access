# Redemption approval metadata

When a learner redeems an assignment that came from an approved Browse and Request learner credit request,
`AssignedLearnerCreditAccessPolicy.redeem()` adds two keys to the `metadata` it sends enterprise-subsidy, which stores
them on the transaction:

| Key | Value |
| --- | --- |
| `approved_by` | The reviewer's email (`LearnerCreditRequest.reviewer.email`). |
| `approved_on` | `LearnerCreditRequest.reviewed_at`, as an ISO 8601 string. |

enterprise-subsidy returns them as `approved_by` and `approved_on` on its admin transaction list, when asked with
`?include_approval_details=true` (see `docs/references/transaction_approval_details.md` in that repo).

## Gotchas

- **The keys are set on the server only.** The redeem endpoint passes the caller's `metadata` straight through, and
  learners can call it. `_metadata_with_approval()` drops any `approved_by` or `approved_on` the request sent, even when
  there is no approval to record, so a learner can't fake an approver.
- **Only requests in `approved` or `accepted` state count, and only with a reviewer.** A cancelled request's assignment
  can be re-allocated, but its `reviewer` is whoever cancelled it. A deleted reviewer (`SET_NULL`) leaves nothing to
  record. In both cases the transaction simply has no approval details.
- **Not backfilled.** Transactions redeemed before this shipped have `null` for both fields.
- **Metadata that isn't a JSON object is passed through untouched.** enterprise-subsidy rejects it.
- **One extra query per assigned-policy redemption** (the request and its reviewer, joined).
- **The approver's email is stored in the ledger.** It stays on the transaction after the admin's account is retired.
  enterprise-subsidy only returns it to callers that opt in.
- **Rollout order doesn't matter.** enterprise-subsidy stores metadata keys it doesn't read, and returns `null` for
  the fields until a transaction carries them.
