# Managed operator identities

Local development and isolated preview retain the existing configured demo login. Production now requires PostgreSQL and MANAGED_IDENTITY=true; the old shared operator login cannot be used in production. Apply migrations before starting. Account creation is performed by a trusted deployment administrator using an interactive terminal (no public account registration).

    docker compose exec api python -m scripts.manage_operators create alice --role admin
    docker compose exec api python -m scripts.manage_operators create bob --role support
    docker compose exec api python -m scripts.manage_operators create carol --role reviewer
    docker compose exec api python -m scripts.manage_operators create dana --role auditor

Use unique strong passwords. Names are stable audit identifiers and cannot be reused. The CLI supports password, role, disable, enable and revoke; all account changes revoke existing sessions. Logout revokes the server-side session. Sessions expire after eight hours; at most five active sessions are retained per account; tokens are random and only SHA-256 digests are stored. Passwords are stored using salted PBKDF2-HMAC-SHA256 (600,000 iterations). Login failure budgets are persisted and serialized across PostgreSQL processes; the local preview uses its existing behavior. A legitimate user may be temporarily blocked after repeated failures; investigate abuse before changing limits. Deploy a gateway with request timeouts, global and per-client traffic limits and trusted proxy configuration; these database-backed budgets are not a complete edge protection solution.

Roles: admin can perform every existing operation; support can create inquiries and retry support triage; reviewer can approve/reject, refresh, reconcile and retry approved actions; auditor is read-only. All four can view single-store operational data. No tenant isolation or field-level privacy segmentation is claimed. Role changes take effect on subsequent requests; already-running requests are not cancelled. The deployment CLI is privileged and its events identify deployment_admin, not a verified OS account. Use separately controlled deployment access and audit logs. MFA/SSO, independent review and managed identity-provider integration remain production gates if required by the merchant.

For production use COOKIE_SECURE=true, MANAGED_IDENTITY=true, PostgreSQL, unique secrets and protected HTTPS ingress. A configured Shopify secret also requires a store domain allowlist. External AI in production requires ALLOW_EXTERNAL_AI=true after the data-processing review; mock remains the default. Never expose the n8n editor or internal API publicly.

The existing approval actors and historical records are preserved. New human support intake records the verified operator username; integration intake identifies the shared integration principal, not an individual. Tests cover unauthorized role mutations, logout cookie replay, role revocation, expiry and persistent login budgets. CI exercises PostgreSQL concurrent login budgets and cross-session revocation. Manual role-based browser evaluation, MFA/SSO as applicable, and deployed edge controls remain separate verification requirements.

Managed administrators can open `/operators` to inspect account roles, enable/disable access, change roles and revoke sessions. The controls are CSRF-protected and audit the authenticated administrator username. Administrators cannot modify their own account through this page, and the last active administrator cannot be disabled or demoted through the console. Account creation and password resets remain in the privileged CLI, with deployment-admin attribution. The CLI is also the break-glass recovery path.

The production-configuration CI verifier exercises the actual HTTP routes using PostgreSQL, including support-agent intake, reviewer-only approval, mock execution and session replay rejection. It uses synthetic credentials and an in-process HTTPS client; a real deployment still requires a trusted private HTTPS ingress and appropriate identity assurance.

Successful reauthentication replaces the presented server-side session, including account switches. The administrator mutation checks the current session again under the account-management lock, preventing a revoked administrator from changing accounts after waiting for that lock. Other already-running business requests retain the documented in-flight semantics.

Managed identity now resolves account/session validity in one database statement. Ordinary PostgreSQL operator mutations lock the account then the session for the transaction, so account revocation or role changes serialize against an already authorized mutation; subsequent requests using the old session fail. This does not cancel a mutation already committed or an independently authorized queued action. Account administration retains its existing advisory-lock/revalidation path. CSRF tokens remain mandatory; managed cross-site form requests with Sec-Fetch-Site: cross-site are additionally rejected. Older clients without that header still require the session-bound token.

Account administration acquires the acting administrator account and session locks after the PostgreSQL account-management advisory lock. A concurrent explicit logout therefore either completes first and denies the account change, or waits until an already authorized mutation commits. This ordering is covered by the disposable PostgreSQL verification suite.

The private staging overlay supplies `OPERATOR_ORIGIN` from `POPIFY_STAGING_OPERATOR_ORIGIN` (default `https://localhost:8444`). Set it to the actual approved HTTPS origin when using a different private hostname. The gateway binds to `POPIFY_STAGING_OPERATOR_BIND` (default `127.0.0.1`); use a protected interface only when that ingress preserves distinct client source addresses. Managed forms deny cross-site and same-site cross-origin browser submissions even if a CSRF token is supplied; when an explicit Origin header is present and the origin is configured, it must match exactly. Clients without these headers still need a valid session-bound CSRF token. The gateway allowlists existing operator routes and rejects newly added unlisted routes by default; changes to the console route surface require ingress review. The gateway also caps aggregate traffic and connections. Public webhook ingress remains separate.

Managed sessions now allow a bounded policy of `OPERATOR_SESSION_MINUTES` (15–480, default 480) and `OPERATOR_MAX_SESSIONS` (1–5, default 5). Reducing either setting does not retroactively shorten previously issued database sessions: revoke existing sessions under approved account administration before applying a stricter policy. New sessions honor the shorter lifetime and cap. PostgreSQL mutation authorization rechecks expiration after the session row lock is acquired, and a concurrent expiry regression exercises this boundary. Ambiguous or unsupported browser fetch-site headers, multiple Origin values and opaque Origin null are denied before CSRF-protected mutations.


Trusted CLI administration now also preserves the last active administrator
by default. Provision a second authorized administrator before disabling or
demoting the last one. In an approved emergency where deliberately locking
out the console is required, the privileged CLI retains its existing
break-glass capability only with explicit `--confirm-last-admin-lockout`
on a disable or demotion operation. This does not bypass browser session
revalidation, transaction serialization, session revocation or audit
attribution. Do not use the override without independent incident approval
and a documented recovery owner. No real account action is performed in CI.

For an approved global session-policy change or incident, the trusted
`python -m scripts.revoke_operator_sessions --reason policy_change` command
previews aggregate affected accounts and sessions. Applying it requires both
`--apply` and `--confirm-approved-session-revocation`. The same PostgreSQL
identity lock serializes the revocation with login/account changes; session
deletions and per-account audit events commit together. Login failure
budgets, operator accounts, passwords and business evidence remain intact.
This is not an account disable or a persistent login freeze; arrange the
approved private maintenance window and stricter configuration before
allowing fresh sign-ins. No tokens or usernames appear in CLI output.
The console now announces committed changes once and identifies each
account action by its visible action plus target name for assistive users.


All HTTP account changes require the observed administration version from
the account list, regardless of the Accept header. Clients omitting the
version receive 409 and must fetch the current account before retrying.
A stale version is rejected under the existing serialized transaction.
HTML clients retain the accessible conflict feedback; other clients receive
a safe conflict response. The trusted deployment CLI retains its separately
authorized maintenance and break-glass procedures.


For a separately approved bounded identity maintenance window, use the
trusted deployment terminal. Preview first, then explicitly authorize:

    python -m scripts.operator_maintenance pause --reason policy_change --minutes 30
    python -m scripts.operator_maintenance pause --reason policy_change --minutes 30 --apply --confirm-approved-maintenance

The pause revokes all sessions and denies new managed logins under the
same PostgreSQL identity lock. It uses an append-only maintenance decision,
does not disable accounts, and preserves login failure budgets. The window
expires automatically at the selected duration (1–480 minutes); an approved
early release is available via `resume --reason policy_change --apply
--confirm-approved-maintenance`. Review the expiry before extending or
releasing; keep private ingress protection and a trusted terminal recovery
owner. A pause does not stop independently authorized queued mock work.
No browser role can apply this operation. Actual operational approval,
MFA/SSO decisions and independent review remain separate.


The private operational snapshot and metrics expose the aggregate
maintenance state (disabled, available, paused, unavailable) and remaining
seconds only when known. The durable alert monitor records a pause and
invalid maintenance evidence; an unavailable or disabled observation does
not resolve an existing pause incident. This permits independent scheduler
observation even while operator login is paused. No identities, reasons or
raw audit data are exported. The independently approved escalation receiver
and recovery owner remain required.
