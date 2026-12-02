# Request Engine — current documentation

This directory is the system of record for current Request Engine product/domain/architecture design. It is an **index of present authority**, not a chronological feature diary.

Historical release, roadmap and implementation documents may retain the language/status of the checkpoint they recorded. Their age, filename (`v3`, `f1`, `f7`, etc.) or former branch name does not by itself make them current authority.

## 1. Evolution authority

Request Engine follows a permanent controlled-evolution model:

1. `architecture/continuous-evolution-policy.md` — **permanent evolution contract**: immutable history, evolvable future; migrations, compatibility, deprecation, rollout and production transition;
2. `architecture/system-optimization-mode.md` — temporary current pre-production cohesion/optimization mode;
3. `architecture/pre-production-evolution-policy.md` — additional breaking-change freedom while no customer-owned production data or external compatibility promise exists;
4. `testing/current-guarantees.toml` — canonical semantic guarantee inventory.

The two governing phrases are:

```text
immutable history, evolvable future
freeze guarantees, not accidental repository shape
```

There is no planned blanket architecture freeze. A production release may make particular history, data obligations and published compatibility commitments immutable; current architecture continues to evolve through controlled, migration-safe changes.

## 2. Current architecture map

PR #137 API-only readiness review, reproduced adversarial failures,
candidate-specific CI evidence and executable remediation gates:
[`testing/pr137-api-production-readiness-2026-10-06.md`](testing/pr137-api-production-readiness-2026-10-06.md).
The next operational implementation checkpoint is
[`testing/operational-implementation-2026-10-10.md`](testing/operational-implementation-2026-10-10.md),
covering shared admission, scheduled retention, mail/restore acceptance tooling,
monitoring and deployment network probes with explicit installation evidence gaps.
Its [current candidate reconciliation](testing/pr137-api-production-readiness-2026-10-06.md#actualizacion-del-candidato-2026-10-08)
distinguishes implemented security corrections from pending owner-specific proofs,
final candidate certification and operational acceptance. The dated audit remains
historical evidence; the current candidate is not production-certified.

API-only adversarial findings, remediation boundaries, production closure gates
and executed evidence: [API closure plan](testing/api-production-closure-plan-2026-10-04.md).
Client composition, authority discovery, reconstruction and safe retries:
[API client journeys](architecture/api-client-journeys.md).
Scoped transaction-time standing-grant validation:
[administrative transaction authority](architecture/administrative-transaction-authority.md).

Current broad API audit, prioritized defects, administrative reconstruction gaps
and explicit adversarial evidence limits:
[`testing/api-adversarial-coherence-audit-2026-10-03.md`](testing/api-adversarial-coherence-audit-2026-10-03.md).
This is a diagnostic checkpoint, not complete endpoint certification or production acceptance.

Follow-up implementation and executed proof status:
[`testing/api-audit-remediation-2026-10-03.md`](testing/api-audit-remediation-2026-10-03.md).
Current tenant configuration Query contracts:
[`architecture/administrative-configuration-readback.md`](architecture/administrative-configuration-readback.md).

Admin organization/staff journey review and prioritized remediation are tracked in
[`testing/admin-api-adversarial-handoff-2026-09-29.md`](testing/admin-api-adversarial-handoff-2026-09-29.md).

Current dashboard task coverage, interface acceptance and evidence boundaries:
[`architecture/admin-dashboard-completion.md`](architecture/admin-dashboard-completion.md).
- [Admin dashboard validation checkpoint](testing/admin-dashboard-completion-2026-10-11.md) — executed local proof and its boundaries.

Earlier verification checkpoint and explicitly unfinished admin journeys:
[`testing/admin-api-verification-2026-09-30.md`](testing/admin-api-verification-2026-09-30.md).
Latest additive implementation checkpoint:
[`testing/admin-completion-checkpoint-2026-10-02.md`](testing/admin-completion-checkpoint-2026-10-02.md).
These are non-normative checkpoints with open findings, not production acceptance.

Manual admin acceptance checklist, prerequisites and explicit blockers:
[`testing/admin-manual-acceptance-2026-10-03.md`](testing/admin-manual-acceptance-2026-10-03.md).

Native initial provisioning authority is specified in `architecture/initial-controller-policy.md`; executed validation and remaining production gaps are tracked in `architecture/auth-implementation-status.md`.

Current agent lifecycle/revision inspection and its explicit read authority are specified in `architecture/agent-governance-inspection.md`.

Self-only current Party relationship inspection and its explicit policy evolution are specified in `architecture/self-authority-inspection.md`.

Pre-tenant discovery of the signed-in person's own organization memberships is specified in `architecture/self-organization-discovery.md`.

Customer contact possession, client-to-client Representations, Party relationships, the inbound-contact (S4) holder authority and the third-party consent envelope — and what the agent and the app call — are specified in `architecture/third-party-identity.md`. Closure offers after a closed day (held alternative times, paced notices, staff call list) are specified in `architecture/closure-offers.md`. Staff acting through the business agent with their own delegated authority (`X-RE-Delegation-ID`) is specified in `architecture/staff-delegation-via-agent.md`. Receivables and payment reminders (billing-integration ingestion, resolution to existing Parties, reminder plan and stop) are specified in `architecture/receivables.md`. The notification purpose catalog (`docs/contracts/notification-purposes.json`) and the one scheduler of relative notification ladders (programs, occurrences, steps, domain stop and «still due?» re-check) are specified in `architecture/notification-programs.md`. Queue turns (readable number, remote presence, service day, the honest range and turn notices) are specified in `architecture/queue-turns.md`; the desk's order facts (placement, urgent/preferential/visitor kinds, visitor spacing) and the patient's own step-out from WhatsApp in `v3/44-queue-order-facts.md`.

Staff email invitation ownership, authenticated acceptance and governed delivery
are specified in `architecture/staff-email-invitations.md`.

Tenant-local staff display labels, their independent revision, restricted update
operation and literal name search are specified in `architecture/staff-member-profiles.md`.
Current-authority validation of staff command receipts is specified in
`architecture/staff-command-replay-authority.md`.
Redacted tenant staff administrative history is specified in
`architecture/staff-membership-history.md`. Temporary proof expiry and the separate
physical-destruction gap are documented in `architecture/temporary-proof-retention.md`.

Native recovery consumption is specified in `architecture/http-runtime-deployment.md`; executed validation is tracked in `architecture/auth-implementation-status.md` and the proof matrix in `testing/native-recovery-http-validation-handoff.md`.

The remaining identity/product/operational acceptance content is defined in `architecture/auth-production-completion-plan.md`. **For the initial platform trust root, ADR 0014 and `architecture/instance-claim-platform-owner-plan.md` supersede the older CLI-first bootstrap assumptions:** a fresh self-hosted Instance is claimed over the private control-plane HTTP surface, the first effective Platform Owner is a normal capability-governed HUMAN Principal with phishing-resistant authentication, and setup never reopens after claim. The serialized implementation method for the older completion plan remains `architecture/sequential-completion-plan.md`; the new trust-root work follows the slices in the instance-claim plan.

### External competitive/reference systems

`architecture/external-reference-systems.md` records the open-source systems that materially overlap Request Engine — currently LibreBooking, Cal.diy, Easy!Appointments, Medplum and Marley Health — and the required build-vs-reuse comparison discipline. Treat it as a non-normative design reference: upstream implementations may expose missed edge cases and mature patterns, but they do not override Request Engine's owning contracts, guarantees, authority model or transactional semantics.

### Canonical system/E2E CI platform

`architecture/docker-e2e-ci-plan.md` is now the **normative architecture for the reusable Docker system/E2E CI platform**, not a one-off F-01 plan.

Its governing shape is:

```text
stable deployment definition
        ×
swappable black-box suite
        ↓
reproducible system/E2E evidence
```

The platform installs Request Engine from a clean world using one Request Engine image plus separate PostgreSQL/runtime dependencies, then runs an isolated generic `e2e-runner` against public/runtime surfaces. Suites such as `smoke`, `booking`, `authority`, `recovery`, `worker`, `f01`, `oidc` and `all` are selected declaratively. A suite gets a fresh authoritative world by default; Docker images/caches may be reused, business/database state may not be shared implicitly between suites.

F-01 is the first broad acceptance suite consuming this platform. It does **not** define the platform. New ordinary system/E2E suites should be added through the suite registry rather than by copying Compose files or GitHub workflows.

The platform is the default for expensive cross-module black-box journeys. Explicit exceptions are permitted when the risk requires a genuinely different boundary, such as external TLS/ingress, production-shaped backup/restore, specialized load/browser hardware/tooling, or real third-party delivery certification.

For present-day ownership and boundaries, start here:

1. `10-module-ownership-map.md` — current business-module ownership;
2. `07-database-access-contract.md` — Python/PostgreSQL ownership and transaction boundary;
3. `09-python-module-architecture.md` — physical Python/module organization;
4. `13-connection-surfaces.md` — mandatory layer/module/DB/provider connection surfaces;
5. `14-architecture-fitness-functions.md` — executable dependency/surface fitness rules;
6. `testing/repository-governance-contract.md` — HARD / CONTROLLED / FLEXIBLE / HISTORICAL classification;
7. `15-api-design-and-usability-standards.md` — current HTTP/OpenAPI house standard;
8. `16-canonical-operation-and-tool-projection-pattern.md` — normative owner/capability/operation/tool projection pattern for UX, integrations and agents.

Historical feature labels such as F1–F7 describe when capabilities entered the system; they do not define current package topology or create permanent compatibility obligations.

## 3. Current API / agent-tool authority

For any new machine-facing operation, read docs 15 and 16 together.

The governing shape is:

```text
business owner
    -> capability policy
    -> typed semantic operation
    -> canonical HTTP/OpenAPI
    -> optional authorized tool/MCP projection
```

Do not create a second business implementation for agents. `CapabilityDefinition` remains authorization-policy authority; OpenAPI `operationId` identifies one HTTP operation; an optional tool name identifies an agent-facing projection. These identities are related but not interchangeable.

The historical `operational_copilot` package is not a separate source of business truth. Its structured tools are migration input toward the generic authorized operation/tool gateway described by doc 16.

The product user interface is the external `request-engine-app` client (browser app plus a BFF that holds bearer tokens server-side; the API exposes no browser CORS). The Jinja admin console remains until that client reaches parity and receives no new product surface. `GET /v1/changes/stream` is the invalidation-only change feed those clients use to know when to re-read owner reads; it carries no personal or business payload. Decision and rationale: `adr/0020-external-ui-client-and-change-feed.md`; connection surface: doc 13 §10.

Identity/authentication and deployment references:

- `architecture/instance-claim-platform-owner-plan.md` — **current accepted first-run trust-root implementation plan**: Instance state, SetupSession, Platform Owner policy, WebAuthn/assurance, recovery separation and HTTP/TCP acceptance;
- `adr/0014-instance-claim-platform-owner-trust-root.md` — accepted hard-to-reverse decision replacing the CLI-first initial-owner ceremony;
- `architecture/identity-provider-and-staff-provisioning-plan.md` — providerless identity/staff lifecycle and earlier bootstrap design; interpret its initial-root ceremony through ADR 0014;
- `architecture/principal-agent-and-provisioning-authority-model.md` — Principal planes, workload authority and the amended implementation slice order;
- `architecture/http-runtime-deployment.md` — native-first and separate private provisioning ASGI factories, explicit configuration, least-privilege startup and readiness limits;
- `architecture/auth-implementation-status.md` — dated validation evidence and remaining identity-plan acceptance gaps;
- `operations/http-authentication-limits.md` — shared PostgreSQL authentication admission, explicit local mode and deployment abuse controls;
- `operations/native-challenge-retention.md` — bounded WebAuthn maintenance with dedicated privileges and a hardened systemd timer;
- `operations/http-load-probe.md` — allowlisted count or sustained load measurement with full-response deadlines and finite budgets;
- `operations/operator-alert-acceptance.md` — required signal/export preparation, fault trials and independent operator receipt evidence;
- `operations/http-deployment-renderer.md` — immutable-image split HTTP Compose with explicit bindings, credentials and proxy trust;
- `operations/network-isolation-acceptance.md` — public/private probe matrix, trusted proxy/TLS and effective runtime privilege acceptance;
- `architecture/docker-e2e-ci-plan.md` — reusable clean-install black-box system/E2E execution platform.
- `architecture/p7-platform-configuration-secrets-implementation-handoff.md` — executable P7 handoff for governed platform configuration, secret lifecycle, provider validation/hot reload and operational disaster-recovery acceptance.

## 4. Current capability/domain contracts

Historical paths may contain current semantic contracts. Authority comes from the owning module, current guarantee inventory and accepted contract status — not from the path name.

Important current contract families include:

- operational profile / contextual supply — `v3/15-operational-profile-contextual-supply-contract.md`;
- discovery — `v3/24-geospatial-cross-tenant-discovery-contract.md`;
- live service operations — `v3/26-live-service-operations-contract.md` and its accepted amendments;
- live capacity — `v3/29-live-capacity-projection-contract.md`;
- operational recovery — `v3/32-operational-recovery-communications-contract.md`;
- historical operational agent tooling contract — `v3/35-operational-copilot-contract.md`, interpreted through current docs 15/16 and the ownership map;
- front desk / communications / identity / onboarding — later accepted contracts under `v3/` where their current owner/guarantee semantics remain adopted.

Durable business distinctions such as Reservation versus QueueEntry versus ServiceSession remain current where adopted by the guarantee/owner contracts. Historical structural descriptions do not freeze implementation shape.

## 5. Testing and guarantee governance

Canonical evidence entry points:

- `testing/current-guarantees.toml` — current semantic guarantees;
- `testing/README.md` — current test architecture and CI evidence model;
- `architecture/docker-e2e-ci-plan.md` — reusable system/E2E installation + suite execution architecture;
- `testing/repository-governance-contract.md` — repository/test rigidity classification;
- `testing/evidence-authoring-guide.md` — falsifiable proof workflow;
- `testing/current-proof-map.toml` — representative proof mapping;
- `testing/test-architecture-migration.md` — test-taxonomy/disposition provenance.

Architecture tests should strongly enforce HARD properties, detect CONTROLLED drift and avoid freezing FLEXIBLE implementation details. Historical exact snapshots/fingerprints belong to historical evidence, not current-head ceilings.

For system/E2E, a green result is meaningful only when the runner is constrained to the intended external boundary. A black-box suite must not gain PostgreSQL access or internal application imports simply to become easier to write.

A useful rule for every new durable gate is:

```text
If a legitimate future feature fails this assertion, what semantic/compatibility risk must that feature prove before the assertion may evolve?
```

If there is no meaningful answer beyond “the list/file/count changed”, the gate is probably freezing implementation shape and should not be HARD.

## 6. Engineering quality

Engineering-quality entry points:

- `engineering-quality/README.md`;
- `engineering-quality/executable-fitness-function-specification.md`;
- `engineering-quality/semantic-review-protocol.md`;
- `engineering-quality/agent-semantic-review-playbook.md`;
- `engineering-quality/local-publish-certification.md`;
- `engineering-quality/guardrail-decision-record.md`.

LOC, C901, file counts and fan-in/fan-out are heuristic review signals. They are not permanent merge-blocking architecture laws without an explicit HARD-gate proof obligation and normative approval.

## 7. PostgreSQL executable truth

Executable schema evolution lives under `migrations/`.

Current layout:

```text
migrations/versions/          active Alembic lineage
migrations/baseline/          immutable accepted 0001_initial payload
migrations/sql/design_chain/  retained historical V2 evidence still exercised by CI
```

`0001_initial` is immutable migration history, **not the maximum schema Request Engine is allowed to have**. Ordinary product evolution appends `0002+` from the single current Alembic head.

The explicit 2026-10-23 pre-production replacement collapses the former
`0001 + 0002..0047` chain. See `audits/postgresql-rebaseline-0047.md` and
`testing/rebaseline-0047-validation-2026-10-23.md` for object disposition,
executed evidence and the parallel-install procedure that preserves existing
development volumes. This is not an in-place migration of those databases.

Never copy a current migration number into general documentation as a timeless head. CI discovers the actual graph, requires one current head and proves clean `alembic upgrade head`.

The old V3 Base85 payload, V3 candidate SQL, feature-step migration helpers and pre-rebaseline revision chain have been removed from current executable authority. Their provenance remains in Git/history. Do not reintroduce them merely because an old handoff or release document mentions them.

For database work read:

1. `architecture/continuous-evolution-policy.md`;
2. `migrations/README.md`;
3. `migrations/AGENTS.md`;
4. `07-database-access-contract.md`;
5. the affected capability contract and guarantees.

## 8. Compatibility and production transition

Compatibility burden attaches to real consumers and data, not to every old repository shape.

Before production/customer commitments, controlled breaking changes may be accepted with explicit contract/test disposition.

When customer-owned production data or an independently deployed/external supported consumer exists, the compatibility trigger has fired. From then on:

- accepted/applied migration history remains immutable;
- schema still evolves through appended migrations;
- use expand → migrate → contract when old/new representations must coexist;
- destructive changes require explicit data/consumer migration and recovery analysis;
- published surfaces require observable deprecation/removal criteria;
- high-risk production changes require appropriate rollout/mitigation evidence;
- rebaseline is no longer a repository-cleanup technique.

See `architecture/continuous-evolution-policy.md` for normative details.

## 9. Historical provenance

Historical release and transition material answers:

```text
what did we prove then?
what decision existed at that checkpoint?
```

It does not automatically answer:

```text
what must current Request Engine look like now?
```

`legacy/**`, former V2/V3 release evidence, old handoffs and removed migration machinery are non-authoritative unless a current contract explicitly adopts a specific guarantee or pattern.

## 10. Documentation precedence

For a current change use this precedence model:

```text
continuous-evolution policy + current guarantee inventory
        ↓
current phase policy
        ↓
owning current capability/domain contract
        ↓
current ownership + connection/database/API-operation contracts
        ↓
repository/test governance + executable fitness functions
        ↓
implementation plans / inventories / handoffs
        ↓
historical release / transition / V2 material
```

No phase policy may silently weaken a HARD guarantee. No historical structural statement may silently become a permanent freeze.

When two current normative documents disagree, treat that as a repository defect: identify the semantic owner, reconcile the contradiction and update current indexes/tests in the same coherent change.

## 11. Documentation policy

Repository documentation is the source of truth. Agent instruction files are operational routers/guardrails.

- durable domain/capability rules belong in the owning current contract;
- durable evolutionary rules belong under `architecture/`;
- durable API/operation/tool projection rules belong in docs 15/16;
- durable system/E2E execution rules belong in `architecture/docker-e2e-ci-plan.md`;
- durable rationale belongs in `adr/`;
- testing/repository governance belongs in `testing/`;
- engineering-quality policy belongs in `engineering-quality/`;
- executable SQL/schema evolution belongs in `migrations/`;
- historical release evidence may preserve historical wording;
- current indexes, READMEs and instructions must describe the present system.

A compatibility shim, deprecated contract, feature flag or historical proof retained for current operation must have a real reason to exist. Where applicable it should have an owner and retirement criterion so temporary protection does not become the next accidental freeze.
