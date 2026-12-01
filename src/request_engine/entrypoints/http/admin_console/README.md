# Admin console

Private operator panel that projects platform control-plane and tenant runtime HTTP APIs. It is a
separate entrypoint and process; it owns no business logic, holds no database or
OpenBao connection, and introduces no second execution path. Every action is an
HTTP call to the owning API, which keeps capability and step-up authority as
the single source of truth. The panel neither creates authority nor accesses
business persistence directly.

Tenant staff administration uses the configured `runtime_api_base_url` and the
same stored HUMAN bearer. **My organizations** (`/my-organizations`) consumes
`GET /v1/me/organizations` without a tenant header; it does not use the platform
directory as proof of access. Opening a listed workspace still requires the
tenant API's staff permissions. The console has no independent tenant grants.

## Design

```text
browser  --(same-origin, HttpOnly console cookie)-->  admin console
admin console  --(server-to-server Authorization: Bearer)-->  control plane
admin console  --(same subject bearer + tenant selector)-->  tenant runtime API
control plane  -->  PostgreSQL / OpenBao / providers
tenant runtime API  -->  PostgreSQL / OpenBao / providers
```

- Browser cookies contain only random opaque handles. Login and setup bearers
  live in encrypted immutable records in a private persistent directory. Logout
  deletes the server record even when upstream revocation fails. All workers and
  replicas must share that directory and encryption secret. Unix permissions
  must be 0700; on Windows restrict the directory ACL to the service identity.
  There is no ephemeral or credential-in-cookie fallback. Rotating the secret
  invalidates existing sessions. This store grants no business-database access.
- The browser talks only to the console origin, so no CORS and no ambient
  cross-site credential are introduced.
- Mutating forms get an intent-scoped `Idempotency-Key` automatically. The key
  survives current-session confirmation and resubmission of the same browser intent.
- `recent_authentication_required` offers password confirmation of the existing
  owner session or an enrolled passkey, then retries the unchanged intent and
  loaded revision. Password confirmation forwards `/auth/native/sessions:reauth`;
  it neither replaces the session nor invents stronger assurance. A remaining
  `phishing_resistant_auth_required` response offers only the required passkey proof.
- Recovery completion projects `/auth/native/sessions/current/recovery:complete`.
  After password completion the user must sign out and sign in with the password
  to start a normal session; the recovery session never becomes an admin session.
- Security headers: `Cache-Control: no-store`, `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` (pages carrying one-time invitation
  material keep `no-referrer`) and a
  restrictive `Content-Security-Policy` (`script-src 'self'` only).
- FastAPI's `/docs`, `/redoc` and `/openapi.json` are disabled on the console.
- Every unsafe browser request (`POST`, `PUT`, `PATCH`, `DELETE`), including
  anonymous login and setup, requires exactly one valid same-origin `Origin`
  header. Missing, `null`, malformed and foreign origins fail before forwarding
  or changing cookies. Existing per-form CSRF tokens remain required too.
  This browser-only BFF boundary does not restrict the canonical bearer APIs.

Behind HTTPS ingress, preserve the public Host and configure the ASGI server's
trusted proxy addresses so its request scheme reflects the public HTTPS origin.
Do not trust forwarded headers from arbitrary clients or expose an unrestricted
proxy-header listener. The console compares the ASGI request origin and does not
read `Forwarded` or `X-Forwarded-*` itself; incorrect ingress scheme/host fails
closed with 403, rather than disabling this guard. Default HTTP/HTTPS ports are
normalized, but a different explicit port is a different origin.

## Configuration

Environment variables use the `REQUEST_ENGINE_ADMIN_CONSOLE_` prefix:

```text
control_api_base_url   # e.g. http://127.0.0.1:8001
runtime_api_base_url   # e.g. http://127.0.0.1:8000; required for tenant workspaces
session_secret         # >= 32 bytes
session_store_directory # REQUIRED persistent private volume shared by console replicas
session_cookie_name    # default re_admin_console
setup_cookie_name      # default re_admin_setup
session_ttl_seconds    # default 1800
setup_ttl_seconds      # default 1800
cookie_secure          # default true (set false only for local http)
cookie_samesite        # lax | strict | none (default lax)
request_timeout_seconds
openapi_cache_seconds
```

WebAuthn passkeys are bound to the browser origin. The console must be served on
an origin that the control plane lists in `REQUEST_ENGINE_WEBAUTHN_ALLOWED_ORIGINS`,
with a matching `REQUEST_ENGINE_WEBAUTHN_RP_ID`.

## Run locally (real control plane)

One command starts the **real** control plane — `platform_server:create_app`
against local PostgreSQL 18 with three least-privilege runtime logins — the tenant
runtime API (`server:create_app`), and the console, all detached:

```powershell
pwsh -ExecutionPolicy Bypass -File scripts/dev/run_local_panel.ps1
```

Open `http://localhost:8002` (use `localhost`, not `127.0.0.1`, so the WebAuthn
RP id `localhost` is a valid secure context) and complete `/setup` -> `/login`.
Use PowerShell 7.4 or later (`pwsh`). While the instance is unclaimed, `/setup`
collects the owner password, offers optional passkey registration, issues required
offline recovery codes, and finalizes the first claim through the same owner APIs;
afterwards `/login` and `/operations` expose the real platform surface.

Prerequisites: the local PostgreSQL container is up and the selected database is migrated
to the current repository head (`alembic upgrade head`), and `uv sync` has run.
Defaults: container `request-engine-postgres-1`, port `5432`, database
`request_engine_current`. Override with `-Container` / `-Database` when needed.
The launcher rejects a migration mismatch before stopping existing panel processes
or provisioning roles. The launcher provisions
the dev runtime logins from `scripts/dev/init_local_runtime_roles.sql` (throwaway
passwords, dev only), reads `built_in_native_authority_id` from
`request_engine.platform_instance`, starts the control plane on `:8001` and the
tenant runtime on `:8000`, console on `:8002`, and prints readiness. Ports are
configurable through `-ControlPort`, `-RuntimePort`, and `-ConsolePort`.

Ordering matters: the baseline role-topology guard rejects a cluster that already
contains the runtime logins, so migrate **first**, then create the logins. To
rebuild the database from the baseline, drop the `re_dev_*` logins, recreate the
database, migrate, then re-run the launcher (which re-creates the logins).

Manual equivalent:

```powershell
$env:REQUEST_ENGINE_DATABASE_URL                  = "postgresql+asyncpg://re_dev_app:dev-app-only@127.0.0.1:5432/request_engine_current"
$env:REQUEST_ENGINE_PLATFORM_READ_DATABASE_URL    = "postgresql+asyncpg://re_dev_read:dev-read-only@127.0.0.1:5432/request_engine_current"
$env:REQUEST_ENGINE_PLATFORM_CONTROL_DATABASE_URL = "postgresql+asyncpg://re_dev_control:dev-control-only@127.0.0.1:5432/request_engine_current"
$env:REQUEST_ENGINE_NATIVE_IDENTITY_AUTHORITY_ID  = "<built_in_native_authority_id>"
$env:REQUEST_ENGINE_WEBAUTHN_DECOY_KEY            = "<32+ byte secret>"
$env:REQUEST_ENGINE_WEBAUTHN_RP_ID                = "localhost"
$env:REQUEST_ENGINE_WEBAUTHN_ALLOWED_ORIGINS      = "http://localhost:8002"
uv run uvicorn request_engine.bootstrap.platform_server:create_app --factory --port 8001
```

The control plane must list the console origin in
`REQUEST_ENGINE_WEBAUTHN_ALLOWED_ORIGINS` (here `http://localhost:8002`) and use
a matching `REQUEST_ENGINE_WEBAUTHN_RP_ID` (`localhost`), otherwise passkey
registration/login fail the origin check.

### Passkey login

`login_handle` is optional on the WebAuthn login operations. When it is omitted
the control plane runs a discoverable, usernameless ceremony (empty allow-list,
unbound challenge, identity resolved from the presented credential), so the
console signs in with a passkey and no username or password. When a handle is
supplied the original handle-first flow with the anti-enumeration decoy is
preserved. The console offers this usernameless passkey flow as an optional
alternative to the visible password form.

## Resource workspaces

`/resources` groups the control plane into task-oriented workspaces. This is
deliberately **not generic CRUD**: Request Engine state changes are semantic
commands, so each workspace exposes the real read surface (list/get when the
control plane mounts one) and the real commands, running through the same owner
operation, capability, idempotency and step-up rules as the API.

- **Native identities, provisioners, identity recovery cases** — list → detail →
  actions, with the current revision pre-filled into each command's
  `expected_revision` so operators never copy concurrency preconditions by hand.
- **Platform configuration** — revisions by kind, with stage → validate →
  activate → disable and provider test.
- **Secrets and signing keyrings** — lookup by binding id (no enumeration
  operation exists), create, rotate and revoke; secret values are never echoed.
- **Deployment recovery** — inspect the active binding, configure and reconcile.
- **Organizations** — list and detail views from the platform control plane,
  plus the canonical organization-provisioning command.
- **Platform owners** — owners and invitations list, detail and revision-bound
  lifecycle actions. An invited recipient enrolls at `/owner-invitations/enroll`,
  then prepares recovery codes and may add a passkey at `/account/security`;
  enrollment does not activate ownership.
- **Recovery operators** — no read/list operation is mounted, so this page states
  that explicitly and exposes only the available commands.
- **Controller policy adoption** — list, review and apply a governed adoption
  using the exact reviewed consent revision and intent.

**People & permissions** uses `/my-organizations` for self-authorized organization
selection, then `/tenants/{organization_id}/staff` for members, counts, permission
preview/apply and membership lifecycle. `/tenants/{organization_id}/staff-invitations`
projects email creation, delivery status, acceptance, resend and revocation.
The same authenticated HUMAN subject may have platform and tenant bindings;
the runtime API must materialize and revalidate the tenant actor independently.
Selecting a tenant or holding platform-owner authority never grants tenant access.
Permission assignment remains separate from invitation acceptance.

**Clinic setup** (`/tenants/{organization_id}/setup`) is the plain-language
guided path for owners: clinic profile, location and hours, services and prices,
doctors and rooms, an optional walk-in line, then readiness and a preview of the
first free times. It projects only the owner operations in
`CLINIC_SETUP_OPERATION_IDS` (`routes_clinic_setup.py`), resolves the business
Party from `authority_read_self`, and converges on resubmission instead of
duplicating. See `docs/architecture/admin-dashboard-completion.md`.

**Business configuration** (`/tenants/{organization_id}/configuration`) projects
99 current organization, catalog, booking supply, queue, communications, Requests,
Discovery, agent, integration, authority, identity and operational-policy owner operations through the runtime API. Inventory reads and current revisions
come from owner Queries. Explicit Party authority remains required and checked
upstream. Complex configuration uses typed JSON fields where the owner schema
requires them; the console does not invent configuration defaults.

Both the workspaces and the generic `/operations` browser execute through a
single `execution.execute_operation` path, so there is no second execution path.
A `recent_authentication_required` response offers current-session password or
passkey confirmation; a remaining `phishing_resistant_auth_required` response
requires the passkey proof. Confirmation retries the same form without changing
its intent or loaded revision. Mutating actions with a
`data-confirm` prompt are confirmed before the request is issued.

## Coverage

Every operation is loaded from the control-plane OpenAPI document, so the console
projects the complete admin surface by construction; `/operations` remains the
complete, searchable escape hatch when a workspace does not exist for a given
operation. Operations under `/v1/setup` and `/auth/native` additionally have
curated first-run and login journeys.

`presentation.py` classifies discoverability only: journey, workspace/overview,
or an explicitly accepted Advanced-only operation. It never copies capability,
authority, idempotency, revision or authentication policy from OpenAPI. The
architecture coverage contract composes the real control-plane OpenAPI and fails
when an operator operation has not received an explicit admin destination, or
when a curated surface references an operation that is no longer mounted. The
runtime still falls back to Advanced so catalog drift cannot make an operation
silently unreachable while diagnostics are being performed.

## Diagnostics and error tracking

- Every request gets a correlation id (`X-Request-ID`), echoed on the response
  and in the `error.html` page.
- One structured JSON log line per request and per control-plane call is written
  to stderr (method, path, status, duration, request id). Request bodies are never
  logged, and structured fields are redacted (`password`, `token`, `secret`,
  `credential`, `cookie`, `csrf`, `recovery`, ...).
- `/diagnostics` (authenticated) shows counters, a redacted configuration summary
  and the bounded recent-error ring; `/diagnostics/errors.json` returns the same as
  JSON. With `debug=true` the error page and diagnostics include the traceback.
- Config: `log_level` (default `INFO`), `debug` (default `false`).

## Business workspace (owners, administrators and employees)

The same console serves platform owners and the people of each business. It
never decides who someone is: navigation hints come only from reads it already
makes. A platform readiness read that returns `403` for both readiness and
observability sends the person to `/my-organizations?home=1`, which opens their
business directly when they belong to exactly one. Hints live in process memory
(digest of the upstream session, bounded, 15 minutes) and only show or hide
navigation; every page and action is still authorized by the owner API.

| Page | Owner operations | Notes |
| --- | --- | --- |
| `/tenants/{org}` Home | `business_get_info`, `onboarding_read`, `staff_overview_get`, `agent_list`, `staff_invitation_proposal_list` | Setup progress, team counts, chief of staff and pending suggestions; failed reads are shown as unavailable, never as ready or empty |
| `/tenants/{org}/today` | `business_get_info`, `queue_list`, `queue_staff_read`, `appointments_day_board`, `queue_call_next`, `queue_operator_select`, `queue_recall_hold`, `queue_release_recall_hold`, `queue_mark_no_show`, `queue_skip`, `service_session_start`, `service_session_complete`, `front_desk_serving_resources` (read only, gated by `service_session.start`, to offer who can start service at the queue's location), `queue_check_in`, `appointments_confirm_attendance`, `appointments_record_arrival_estimate`, `appointments_cancel` | Business clock = default timezone, else first location, else the platform default `America/Santo_Domingo`. Actions are post/redirect/get with the form intent as `Idempotency-Key`; revisions come from the owner reads and a `revision_conflict` is explained, never retried |
| `/tenants/{org}/today/visit`, `/today/appointments/{id}/reschedule` | `parties_lookup`, `parties_register`, `catalog_search_offerings`, `appointments_find_slots`, `appointments_book`, `appointments_reschedule`, `queue_check_in` | Customer search is a POST so names, phones and cédulas stay out of URLs. Booking for a customer relies only on the owner's Party scope or `appointments.subject_override`; public exposure metadata is unchanged |
| `/tenants/{org}/agents` | `agent_list/get/provision/suspend/manage_authority/policy_read/policy_replace/credential_rotate`, `authority_read_self`, `staff_overview_get` | Creation runs provision → activate → authority → policy, each with `{intent}:{step}` keys so a retry replays finished steps. Only operational, risk-classified capabilities in the caller's delegable ceiling are offered. The one-time key is rendered once with `no-referrer`/`no-store` and never stored |
| `/tenants/{org}/approvals` | `staff_invitation_proposal_list/approve/reject` | Agent suggestions decided by a person (ADR 0019); approval carries the exact proposal revision |

The chief of staff is an ordinary AGENT principal in `assisted` mode sponsored by
the person who creates it; its purpose text starts with `Chief of staff`, which
the console uses only to label it. It receives no authority change capability;
adding people goes through proposals.

Settings used by the business workspace:

```text
REQUEST_ENGINE_ADMIN_CONSOLE_PUBLIC_RUNTIME_API_BASE_URL  address shown to agents/MCP clients (defaults to the runtime URL)
REQUEST_ENGINE_ADMIN_CONSOLE_WORKLOAD_AUTHORITY_ID        built-in workload authority from the instance claim receipt
```

Without the workload authority the agent form asks for it explicitly.

## UI-only mode (mock control plane)

`scripts/dev/mock_control_plane.py` is a **development-only** in-memory stand-in
for the control plane: it accepts any password/passkey and stores nothing. Use it
only to iterate on console layout without PostgreSQL/OpenBao. It is not evidence
and must never be deployed.

```powershell
uv run python scripts/dev/mock_control_plane.py   # :8001
# then start the console with
# REQUEST_ENGINE_ADMIN_CONSOLE_CONTROL_API_BASE_URL=http://127.0.0.1:8001
# Optional tenant/runtime API; required for organization staff management.
# REQUEST_ENGINE_ADMIN_CONSOLE_RUNTIME_API_BASE_URL=http://127.0.0.1:8000
```

The console keeps both upstreams separate. Platform organization reads and
creation use the control plane. The organization staff workspace uses the
runtime API and forwards `X-RE-Organization-ID` only as a tenant selector; the
runtime still resolves the bearer binding and rechecks every staff capability.
If the runtime URL is absent, the staff workspace fails closed with `503`.

The advanced `staff_invite` operation binds an already-provisioned native
identity. The ordinary email journey uses the separate canonical
`staff_invitation_create/list/get/resend/revoke/accept` operations. Acceptance
requires native authentication and invitation proof, and creates membership
with zero standing grants. Creation queues delivery; SMTP acceptance does not
prove inbox receipt. See
[`staff-email-invitations.md`](../../../../../docs/architecture/staff-email-invitations.md).

Tenant-local display names, literal name search and membership status filters
are projected through `staff_profile_update`, `staff_list` and `staff_get`;
profile revisions are independent of membership and authority revisions. Invitation
recipients can review the organization and expiry through `staff_invitation_preview`
before submitting acceptance; the preview itself never grants authority.

The current acceptance scope and evidence boundaries are defined in
[`admin-dashboard-completion.md`](../../../../../docs/architecture/admin-dashboard-completion.md).
Overview health requires complete canonical readiness and observability data;
incomplete responses cannot appear healthy. Browser checks exercise navigation,
focus, narrow screens and confirmation against a simulated upstream. They do not
prove real provider delivery, production installation or authenticator enrollment.
Private invitation redemption and recovery-code issuance require JavaScript to
avoid browser POST history retaining secrets. Navigation remains usable without it.

## Tests

The Workspaces page links to `/resources/business-setup`: a named-account
administrator picker and guided first-business creation. Tenant configuration
offers ordered setup tasks and owner-backed resource choices. Known nested
schemas render visual fields and add/remove rows; open documents remain advanced.
Loaded revisions are retained internally and checked by the owner. The interface
does not invent missing Party authority or implicit platform-to-tenant access.

```powershell
uv run pytest tests/unit/admin_console -q
```

They cover opaque server sessions, the OpenAPI catalog and `$ref` resolution,
schema-driven form parsing, cookie/session flow, security headers, disabled
operator docs, request-id propagation, redaction, the bounded error tracker and
the diagnostics surface.

Optional, reproducible Chromium UI proof and its explicit simulated-upstream
boundary are documented in
[`tests/browser/admin_console/README.md`](../../../../../tests/browser/admin_console/README.md).
This proof is not a mandatory CI lane or production installation acceptance.
