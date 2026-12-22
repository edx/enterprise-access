# Admin "Deposit Funds" tool

The **Deposit Funds** action on a policy's Django admin page ([ADR 0022](../decisions/0022-deposit-creation-ux.rst))
takes an amount in USD and a Salesforce Opportunity Line Item ID. `SubsidyAccessPolicy.create_deposit()` then creates a
deposit in the policy's subsidy through enterprise-subsidy's v2 deposit endpoint and raises the policy's `spend_limit`
by the same amount. The view is `SubsidyAccessPolicyDepositFundsView` in `subsidy_access_policy/admin/views.py`.

## Every deposit sends a new idempotency key

`create_deposit()` sends `idempotency_key=policy-<policy uuid>-deposit-<random uuid4>` on every call.

- **Without a key, equal deposits collide.** openedx-ledger then keys the deposit as
  `<ledger uuid>-deposit-<quantity>-sales-contract-<reference id>`. A customer's budgets share one subsidy, and so one
  ledger, so a line item split into equal amounts across budgets made every deposit after the first a duplicate: a 422
  from enterprise-subsidy and a 500 on the admin page (ENT-12609).
- **The key must not repeat for new money.** A repeated key gets the original deposit back with a 200 and adds no
  funds (ENT-12508). `create_deposit()` can't tell that from a new deposit, so the key is random.
- **Trade-off:** a form submitted twice makes two deposits. Before this change, the second was rejected as a duplicate.

Deposits made before this change keep their ledger-generated keys; nothing needs migrating.

## Raising `spend_limit`

After the deposit, `create_deposit()` reads the subsidy again, then in one `transaction.atomic()` block reloads the
policy with `select_for_update()`, adds the amount to the stored `spend_limit` and saves (pattern 32 in
`docs/architecture-patterns.md`). A policy with no `spend_limit` has no cap to raise and is left unchanged.

- **Why reload under a lock:** overlapping deposits to one budget (a form submitted twice, two operators) both add
  funds, and saving each request's own copy plus the amount would keep only one raise.
- **Why the raise is retried:** another budget's raise, saved between this request's read and its lock, fails the
  `spend_limit` check although the money is there. If a fresh read shows `total_deposits` grew, only the locked raise
  is tried again (`SPEND_LIMIT_RAISE_ATTEMPTS` tries in all), never the deposit. A read that got an HTTP error counts
  as 0, so it is retried the same way; a read that got no response reaches the view.
- The admin URL opts out of `ATOMIC_REQUESTS`, so the block is a transaction of its own rather than a savepoint whose
  row lock would outlive a rollback.

## When the deposit fails

| What happens | What the operator sees | `spend_limit` |
| --- | --- | --- |
| enterprise-subsidy refuses the deposit: a 4xx (`SubsidyAPIHTTPError`) | The form again, with what they entered and a message naming the HTTP status | Unchanged |
| A 5xx, no response (timeout, TLS, refused), or the raised `spend_limit` fails validation (`ValidationError`) | An empty form, after a redirect, with a message that the deposit (its amount and reference ID) may have been made; the view logs it at error level | Unchanged |

Both messages send the operator to the subsidy's ledger rather than to the submit button, since every submit is a new
deposit. The second case redirects, as a deposit that worked does: a filled-in form invites a second click, and a
refresh would repost it. A 5xx or a lost response can come after enterprise-subsidy made the deposit, since a POST is
never resent (pattern 25), and a failed validation always follows one. If the deposit is in the ledger, raise the
policy's `spend_limit` by hand instead of depositing again.
