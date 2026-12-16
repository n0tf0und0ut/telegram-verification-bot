# Callback behavior matrix

All callback payloads are untrusted input. The router derives applicant identity from Telegram's callback sender and administrator identity from the configured `ADMIN_ID`; IDs embedded in callback data are targets, never proof of authority.

## Applicant callbacks

| Payload | Preconditions | Result |
|---|---|---|
| `user:start` | Account is `new` or `expired`; terminal and pending states are blocked. | Opens the consent screen and starts a session. |
| `user:resume` | Account is `new` or `expired`. | Rebuilds the current consent, DOB, license, or selfie prompt from persisted session data. |
| `user:consent` | Session stage is `consent`. | Advances to the button-only birth-year selector. |
| `user:dobyears:{page}` | Page is 0–12 and session is in a DOB stage. | Changes the visible year page. |
| `user:dobyear:{year}:{page}` | Year is within the supported 120-year range and session is in a DOB stage. | Saves the selected year and opens month selection. |
| `user:dobmonth:{month}` | Session stage is `dob_month`; month is 1–12. | Saves the month and opens day selection. |
| `user:dobbackmonth` | Session stage is `dob_day` or `dob_month`. | Returns to month selection. |
| `user:dobday:{day}` | Session stage is `dob_day`; date must be a real calendar date. | Rejects applicants under 21; otherwise advances to license upload. |
| `user:cancel` | Active prompt exists. | Clears the in-progress session; does not change a completed decision. |
| `user:status` | Any applicant state. | Displays the persisted application state. |
| `user:delete` | Pending or submitting application may be withdrawn. | Claims withdrawal by compare-and-set before cleanup. Completed decisions are locked. |

## Administrator callbacks

Every administrator callback requires the Telegram sender ID to equal `ADMIN_ID`.

| Payload | Preconditions | Result |
|---|---|---|
| `admin:home` | Configured administrator. | Opens the control dashboard. |
| `admin:pending:{page}` | Configured administrator; valid page number. | Lists pending applications. |
| `admin:applicant:{id}` | Target exists and is pending. | Displays review metadata and decision controls. |
| `admin:approve:{id}` | Target is pending. | Atomically claims `pending -> approved`, then creates/delivers an expiring join-request link. |
| `admin:reject:{id}` | Target is pending. | Atomically claims `pending -> rejected`, then notifies the applicant. |
| `admin:allow` | Configured administrator. | Opens the trusted-account numeric-ID input flow. |
| `admin:revoke` | Configured administrator. | Opens the numeric-ID input flow; revocation claims the denied state before Telegram cleanup. |
| `admin:lookup` | Configured administrator. | Opens numeric-ID lookup for any account. |
| `admin:member:{id}` | Configured administrator. | Displays persisted member status and available account actions. |
| `admin:ban_confirm:{id}` | Configured administrator. | Displays a confirmation before permanent ban. |
| `admin:ban:{id}` | Configured administrator. | Persists `banned`, revokes any invitation, and permanently bans the Telegram account; durable retries never unban it. |
| `admin:unban:{id}` | Target is `banned`. | Removes Telegram's ban but changes account state to `revoked`; authorization must be granted separately. |
| `admin:revoke_member:{id}` | Target is approved. | Removes the member without retaining a Telegram ban; future join requests remain denied. |
| `admin:approved:0` | Configured administrator. | Lists approved accounts. |
| `admin:resend:{id}` | Target remains approved. | Explicitly retries delivery of its current unexpired invitation. |
| `admin:cleanup` | Configured administrator. | Retries queued Telegram message deletions and reports the remaining queue. |
| `admin:audit` | Configured administrator. | Displays recent audit events. |
| `admin:stats` | Configured administrator. | Displays counts by persisted state. |

## Invalid, stale, and repeated callbacks

- Unknown actions receive a visible unavailable-action response.
- Malformed payloads are caught at the callback boundary, logged by exception type, and receive a visible failure response. They do not authorize an operation.
- State-sensitive callbacks validate the current persisted stage/status before changing it.
- Approval, rejection, upload reservation, withdrawal, expiration, revocation, permanent ban, and unban use persisted state checks and serialized account actions. A stale or repeated state-changing callback cannot win a second transition.
- Duplicate invitation delivery is serialized within the single polling process. An already-sent invitation is not delivered again by an ordinary approval callback; the explicit resend action is the intentional exception.
- Telegram delivery and cleanup are external side effects. Database state is claimed first where the operation changes authorization. Failed deletion operations remain in the durable deletion queue.

## Test coverage

The callback router is exercised through fake Telegram updates in `test_persistence.py`. Tests cover the applicant navigation paths, administrator actions, non-administrator rejection, malformed/unknown/stale callbacks, duplicate submissions, decision races, withdrawal races, expiration races, revocation ordering, invitation delivery idempotency, and invitation/revocation interleavings. These are simulated Bot API interactions, not live Telegram tests.
