# Suppressing Learner Credit assignment emails

An admin assigning content can tick "don't email the learner" (`suppress_email` on the allocate endpoint,
`POST /api/v1/policy-allocation/<policy_uuid>/allocate/`). Revenue ops use it for late Exec Ed enrollments, where the
learner is sent a different link by hand and the automated assignment email would confuse them (ENT-11085).

## What it covers

- **The new-assignment email** is not queued for any assignment the call creates or updates
  (`_do_async_tasks_after_assignment_writes`).
- **Admin reminders** (`remind` and `remind-all`) skip the assignment (ENT-11520). The choice is stored on the
  assignment as `LearnerContentAssignment.suppress_email`, and `remind_assignments()` leaves those assignments out:
  no email, no state write, no audit action. It returns them under `email_suppressed`, not `non_remindable`,
  because skipping a suppressed learner is expected, not an error. Nothing reads `email_suppressed` yet. See
  [the remind views read the wrong key](#gotcha-the-remind-views-read-the-wrong-key) for why the split doesn't
  change their status codes today.

Forced redemption (`ForcedPolicyRedemption.force_redeem(suppress_assignment_email=...)`) passes the choice through
the same path.

## When the stored value changes

`suppress_email` records the choice made the last time the learner was (or wasn't) emailed about the assignment:

| Allocation call | `suppress_email` afterwards |
| --- | --- |
| Creates the assignment | the call's value |
| Re-allocates a cancelled, errored, expired or reversed assignment | the call's value |
| Updates an allocated assignment (new preferred run, `lms_user_id` found), which re-sends the email | the call's value |
| Finds an allocated or accepted assignment with nothing to change (`no_change`) | unchanged, since no email is sent |
| Approving a learner credit request re-allocates it (`allocate_assignment_for_requests`) | `False` |

## What it doesn't cover

These emails still go out for an assignment allocated with `suppress_email`:

- cancellation (`send_cancel_email_for_pending_assignment`),
- automatic expiration,
- the Exec Ed "course starting soon" nudge (`automatically_nudge_assignments`, accepted assignments only),
- browse-and-request reminders (`remind_learner_credit_requests`), which use their own task.

The admin portal's learner status is also unaware of it: an allocated assignment with no `NOTIFIED` action shows
as "notifying" (`AssignmentLearnerStates.NOTIFYING`), and a suppressed one never gets that action.

## Gotcha: the remind views read the wrong key

`remind` and `remind-all` (`api/v1/views/content_assignments/assignments_admin.py`) check
`response.get('non_remindable_assignments')`, but `remind_assignments()` returns `non_remindable`. So both views
answer 200 / 202 whatever the lists hold, and `remind` never returns the 422 its docstring promises for
non-remindable (for example accepted) assignments. This predates ENT-11520.

As a result, the view tests' 200 / 202 assertions don't show that suppressed assignments stay out of
`non_remindable`. `test_remind_assignments_skips_email_suppressed_assignments` in
`content_assignments/tests/test_api.py` checks that. The split will matter once the views read `non_remindable`:
if suppressed assignments were in it, `remind-all` would answer 422 for any configuration that has one.

## Assignments allocated before the field existed

From ENT-11085 until ENT-11520, `suppress_email` only skipped the first email and wasn't stored, so those
assignments default to `False` and can still be reminded. Allocated assignments expire at most 90 days after
allocation, so this gap closes by itself within 90 days of the deploy.
