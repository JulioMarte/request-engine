# Request Engine — agent map

These instructions apply repository-wide. A nearer `AGENTS.md` may add path-specific rules but must not contradict current repository policy.

# nota :
1-tenemos una instancia local de postgresql corriendo en el puerto 5432 en un contenedor de docker asegurate de que esta este actualizada porque si no te fijas bien todo puede funcionar localmente pero cuando hagas el ci en github el resultado se desbiara.
2-tambien has el uso correcto de sub agentes para dividir tu trabajo de manera logica.
## Reporting discipline — mandatory

Every substantive report or answer about work (progress, completion, status,
changes, decisions, review findings, failures) MUST contain **two clearly
labelled sections, always both**:

```text
## Reporte simple (para humanos)   /   ## Plain-language report
## Reporte técnico (detallado)     /   ## Technical report
```

Rules that are not optional:

- write both versions in the language the user is using;
- present the plain-language version first by default; the user may ask to change
  the order;
- the two versions must carry the **same truth**. The plain version is not a
  marketing summary: it must still say what was done, what was NOT done, what is
  risky or uncertain, what is pending, and the current verified state. If the
  plain version hides something the technical version says, the report is wrong;
- do not force two versions for a trivial one-line factual answer (for example
  "4", "yes", "the file is `src/x.py`"). This rule applies to reports about work.

### Technical report must include

1. what changed in production/system terms, with exact files, functions and
   migration revisions;
2. what was NOT changed, and any pre-existing problems discovered;
3. decisions made and decisions still pending;
4. the exact evidence: commands run, environment, and results — never report a
   check as passed unless it actually ran against the intended environment;
5. remaining limitations and what is still unfinished.

### Plain-language report must

- use everyday words and short sentences; avoid jargon, acronyms, file paths,
  function names and migration numbers unless they are explained;
- explain why each thing matters, not only what was done;
- use a simple analogy when it helps;
- be honest: only call something "done" when it is actually done and verified,
  and say plainly what is unfinished, uncertain or broken;
- let a non-technical reader make decisions without reading the technical part.

Template to follow:

```markdown
## Reporte simple (para humanos)

<qué se hizo, para qué sirve, qué falta, en palabras simples y honestas>

## Reporte técnico (detallado)

<cambios exactos, archivos/funciones/migraciones, evidencia, decisiones, límites>
```

The pre-existing technical facts below still apply to the technical section:

## Current repository mode

Request Engine is pre-production and currently operating under the explicit cohesion policy in:

`docs/architecture/system-optimization-mode.md`

The current objective is to converge the repository on one coherent present-day architecture before production compatibility obligations harden additional surfaces.

During this phase, repository/module/test shape is CONTROLLED but mutable when an explicit change improves the current system. Semantic guarantees are not casually mutable. `docs/testing/current-guarantees.toml` is the canonical guarantee inventory.

Do not preserve V2/V3/F1-F7 release archaeology merely because it once existed. Do not remove it merely because it looks old either: classify it by current guarantee, compatibility and provenance value first.

## Branch workflow — mandatory

`development` is the canonical integration branch. `main` is release-only. Request Engine uses one serialized ordinary development integration lane.

For ordinary feature, fix, refactor, test, documentation, release-proof or agent work:

1. resolve current `origin/development`;
2. do not maintain a second merge-ready sibling ordinary workstream;
3. create/rebuild the work branch from current `development`;
4. set `.github/development-integration-lane` to exactly the work branch name;
5. open the PR against `development`;
6. finish the coherent change on that branch;
7. if `development` changes, reconcile the branch and reclaim the lane;
8. require exact-head CI/evidence before merge;
9. merge into `development` and delete the branch;
10. then start the next ordinary branch from the new integrated head.

`tmp/*` branches are scratch/reconciliation space only and must not become ordinary PR heads.

The only normal PR targeting `main` is `development -> main` release promotion.

`tests/architecture/test_branch_workflow_contract.py` enforces this topology. Do not weaken it to bypass a lane mismatch.

## Local publish certification — mandatory for local agents

Local commits are checkpoints and MAY be incomplete or red. Do not install a mandatory pre-commit quality gate.

Before local `git push`, use the managed pre-push certification described in `docs/engineering-quality/local-publish-certification.md`.

- install/refresh with `uv run python scripts/dev/install_git_hooks.py`;
- the certificate applies to the exact commit SHA, base SHA and toolchain it records;
- never use `git push --no-verify` to bypass publication certification;
- local certification is publication permission, not merge evidence;
- local certification MUST NOT cause remote CI lanes to be skipped;
- GitHub exact-head CI remains authoritative.

Agents working directly through GitHub do not have a local certificate and must rely on full PR CI/evidence.

## Start here

Read only the canonical material needed for the change, in this order where relevant:

1. `docs/architecture/system-optimization-mode.md` — current cohesion mode;
2. `docs/README.md` — documentation map and current contracts;
3. `docs/testing/current-guarantees.toml` — current semantic guarantees;
4. `docs/10-module-ownership-map.md` — business ownership;
5. owning `src/request_engine/modules/<module>/README.md`;
6. current capability/domain contract affected by the change;
7. `docs/07-database-access-contract.md` — Python/PostgreSQL ownership;
8. `docs/09-python-module-architecture.md` — Python layout/layers;
9. `docs/13-connection-surfaces.md` — layer/module/DB/provider boundaries;
10. `docs/14-architecture-fitness-functions.md`;
11. `docs/testing/repository-governance-contract.md`;
12. `docs/testing/evidence-authoring-guide.md` when changing tests;
13. `migrations/README.md` and `migrations/AGENTS.md` when touching schema;
14. `docs/adr/README.md` for hard-to-reverse design decisions;
15. `docs/15-api-design-and-usability-standards.md` for HTTP/OpenAPI changes;
16. `docs/16-canonical-operation-and-tool-projection-pattern.md` for any machine-facing operation, agent-tool, admin UX or MCP work.

Historical V2/V3/F1-F7 plans, release evidence and transition documents are sources of provenance and proven patterns, not automatic current authority. A current accepted capability contract may explicitly retain one of their guarantees.

`docs/legacy/**` is historical and non-authoritative.

## Non-negotiable architecture

- Modular monolith: module-first, capability-local, layer-conscious, explicit connection surfaces.
- Cross-module imports use the target module's supported `contracts` surface; never another module's `domain`, `application`, `adapters` or `api` internals.
- Business HTTP routers/models/error mappings belong to the owning module's `api` package. `entrypoints/http` is composition/trust-boundary code, not a parallel business taxonomy.
- HTTP/provider DTOs, application Command/Query types, domain values, cross-module contracts and persistence mappings remain distinct type boundaries.
- Business `domain`, `application` and `contracts` remain Pydantic-free.
- Entrypoints/bootstrap compose modules through published surfaces; business code must not use bootstrap as a service locator.
- `platform` contains technical cross-cutting mechanics only, never displaced business policy.
- Domain code does not import FastAPI, SQLAlchemy, provider SDKs or runtime/bootstrap configuration.
- Public operations are explicit Query, semantic Command, durable business Request or ScheduledAction; do not collapse them behind a generic workflow/service abstraction.
- Authoritative state changes are semantic commands, not generic CRUD.
- Canonical machine-facing HTTP is resource-oriented: standard resource methods when truthful, semantic custom methods when business intent does not fit CRUD.
- Business owner, capability key, OpenAPI `operationId` and optional agent-tool name are distinct concepts; do not collapse them into one namespace/registry.
- Agent/MCP surfaces project owner operations. They do not own business truth, copy capability policy or introduce a second execution path.
- Public/operator/admin tool visibility is not authorization. Every invocation still passes trusted ActorContext, capability/relationship checks and owner validation.
- PostgreSQL owns structural truth, locks, atomic consistency backstops and durable facts. Python owns command semantics, policy orchestration and transaction framing.
- One authoritative command normally uses one Session/AsyncSession and one explicit DB transaction.
- Never perform external network I/O while holding authoritative DB locks.
- n8n/providers are adapters/extensions, not owners of business authority.
- `request_read.*` is a read contract. `request_cmd.*` contains narrow consistency/worker/idempotency primitives, not workflow-sized stored procedures.

`payments` and `dispatch` remain future product areas until a concrete accepted capability gives them real ownership.

## API / operation / tool design gate

Before adding or changing a machine-facing operation, answer:

```text
Business owner
Resource or semantic custom method
HTTP path/method
Stable operationId
Capability
Query or command
Idempotency policy
Revision/concurrency policy
Party/resource authority rule
Tool projection needed? why?
Tool audiences
Input/output schemas
Failure semantics
Current guarantees affected
```

For tool projection specifically:

- use `add_capability_route`/current operation metadata rather than a hand-maintained second policy registry;
- a tool-exposed operation requires explicit stable `operationId` and owner;
- tool discovery may be filtered by public/operator/admin/system audience but execution authority remains independent;
- MCP `tools/call` must resolve to the same typed owner operation, never a generic business payload handler;
- model arguments never manufacture organization, principal, authority Party, capability or trusted revision identity.

If an agent tool cannot name the owner operation/capability it delegates to, the design is incomplete.

## Repository governance classification

When a rule blocks a legitimate change, classify what it protects before editing it:

```text
HARD        semantic/invariant boundary; fail closed by default
CONTROLLED  accepted architecture/product shape; explicit evolution required
FLEXIBLE    private implementation detail; do not freeze gratuitously
HISTORICAL  release/design provenance; evaluate against historical context
```

System optimization expands what may be changed under CONTROLLED/FLEXIBLE. It does not convert HARD guarantees into optional behavior.

## Connection-surface design gate

Before adding or changing a capability/module/provider connection, identify:

```text
Business owner
Capability
Inbound caller/contract
Authentication/authorization boundary
Application Command/Query
Transaction/idempotency boundary
Domain invariants
Database surface
Cross-module contract surface
Provider/event/scheduled surface
Failure/retry/reconciliation semantics
```

For PostgreSQL writes additionally identify `READ / PLAN / LOCK / VALIDATE / WRITE / EMIT`, lock roots/order, tenant context, constraints relied upon and concurrent-loser semantics.

For provider surfaces identify timeout, idempotency, retryability, ambiguous outcomes and reconciliation. Never blind-retry an externally ambiguous operation.

## Architecture fitness failures

Architecture tests are executable design constraints, not style suggestions.

If one fails:

1. identify the boundary/dependency edge;
2. verify ownership and whether the connection must be synchronous;
3. use an existing supported contract/port when available;
4. design a new explicit surface only when genuinely required;
5. update current architecture docs/policy coherently when accepting a new edge.

Do not make CI green by automatically widening allowlists, moving business code into platform/common/shared, re-exporting internals through contracts, suppressing the test, or replacing required atomicity with events for aesthetics.

## Maintainability review candidates

File LOC, Ruff C901, file count, navigation observations, fan-in and fan-out are heuristic sensors, not architecture verdicts.

```text
effective file LOC > 120  -> QR-FSIZE-001 REVIEW_CANDIDATE
McCabe > 10                -> QR-CPLX-001 REVIEW_CANDIDATE
new outbound module edge   -> QR-COUPLING-001 REVIEW_CANDIDATE
```

These signals are non-blocking. There is no hard 120-line architecture ceiling.

Every `REVIEW_CANDIDATE` must be reviewed through `docs/engineering-quality/agent-semantic-review-playbook.md` and `docs/engineering-quality/semantic-review-protocol.md`. `HEALTHY_AS_IS` is a valid semantic disposition.

Do not split/extract solely to lower a metric. Review responsibility, real reasoning complexity, side effects, locality, ownership, abstraction value and testability.

Do not game sensors with forwarding wrappers, one-function modules, service locators, runtime imports, re-export facades, duplicate logic or generic utility buckets.

A deterministic `INVARIANT_FAILURE` cannot be waived by semantic review. If code changes after a review candidate, rerun deterministic architecture, lint/type and relevant behavior proofs.

## Test evidence discipline

A green test is not automatically evidence. Before adding/changing durable proof, identify:

```text
protected guarantee/risk
plausible defect that must make the test fail
real execution boundary
valid business-plausible preconditions
independent oracle
important authoritative state/absence of side effects
canonical CI lane
```

Do not seed the result the operation is supposed to create or compute the expected answer using the same production helper.

When PostgreSQL semantics are part of the claim, use real PostgreSQL 18. Concurrency evidence uses independent transactions/connections and deterministic synchronization, not one transaction or timing-only sleeps.

Current test paths/names such as `v3_*`, `f1_*`, `f2_*` are historical naming, not a requirement that current architecture keep those shapes.

## Product-language discipline

Preserve current distinctions unless an explicit newer contract replaces them:

- Request = durable new business demand requiring later processing; ordinary mutations are Commands by default.
- Reservation = planned commitment; QueueEntry = waiting/calling; ServiceSession = actual execution.
- Resource remains the current capacity serialization root and CapacityClaim the Hold/Reservation consumption truth unless a stronger explicitly designed authority model replaces them.
- ServiceQueue is current service flow; Waitlist is future-capacity interest.
- Reservation confirmation and attendance confirmation remain distinct.
- Communications owns transactional communication intent/delivery semantics; providers are adapters.
- Discovery, Live Capacity, Operational Recovery, Onboarding and agent tooling may compose owner capabilities but do not gain shadow authority over owner facts.
- Onboarding owns readiness/blocker composition, not provisioning facts.
- The historical `operational_copilot` surface is migration input toward a generic authorized operation/tool gateway, not a conversational-runtime bounded context.
- Prefer stable capabilities such as `appointments.book`, `queue.join`, `waitlist.accept_offer`, `requests.submit` over table-shaped endpoints/tools.

Historical V3 language is evidence, not a permanent naming constraint.

## File/abstraction discipline

Prefer the smallest structure that keeps ownership and reasoning locality obvious. Do not create ceremonial empty Clean Architecture trees.

Avoid generic dumping grounds such as `utils.py`, `helpers.py`, `common.py`, `services.py`, `managers.py`, global generic repositories or shared business models.

Do not infer `table -> entity -> repository -> endpoint`. Database structures may be serialization identities, append-only facts, links or integrity mechanisms rather than public product objects.

## Correctness-sensitive changes

For capacity, queue selection, scheduling, communications, authority, idempotency, outbox, delivery or contested mutations:

- identify applicable current guarantees and current capability contract;
- preserve accepted READ/PLAN/LOCK/VALIDATE/WRITE/EMIT semantics unless an explicit replacement is designed;
- follow current serialization roots/lock order or explicitly redesign them with concurrency proof;
- use real PostgreSQL evidence for constraints, ranges, locks, isolation, RLS/privileges, leases/fencing and races;
- add regression proof for fixed invariant/race bugs.

The accepted `migrations/versions/0001_initial.py` plus `migrations/baseline/` payload is immutable migration history for ordinary work. Current schema evolution appends `0002+` migrations under `docs/architecture/continuous-evolution-policy.md`; do not rewrite the baseline during unrelated product work.

## Validation before completion

Run the narrowest relevant checks first, then the canonical lane that owns the changed proof.

For Python/architecture/unit/module work:

```bash
python scripts/ci/ci_jobs.py python-quality
```

PostgreSQL/current-product changes additionally run the current PostgreSQL 18 runner described by `docs/testing/README.md` and migration/module instructions.

The Python maintainability signals are non-blocking; deterministic architecture/correctness invariant failures remain blocking.

Exact-head GitHub CI remains merge evidence. Never claim a check passed unless it actually ran against the intended environment.

## Documentation rule

Repository documentation is the system of record. AGENTS files are operational maps, not duplicated architecture manuals.

Historical transition/release documents may retain the tense/status of the checkpoint they document. Current maps, READMEs, CI contracts and AGENTS files must describe the present system and must not treat V3 as an active candidate freeze.

## UI design rule

Any change to a graphical interface in this repo (the admin console under `src/request_engine/entrypoints/http/admin_console/`) is designed with the `frontend-design` skill (`.claude/skills/frontend-design/SKILL.md`, Anthropic's official skill vendored unmodified; see its `PROVENANCE.md`) and verified at phone and desktop sizes (owner order, 2026-11-11). Since 2026-11-20 this means a pass in rounds: invoke the skill, build, capture phone (375×812) and desktop (1280×900) with console/network/overflow checks, critique the captures against the skill, fix, and repeat until a round finds nothing; the report says how many rounds and what changed (workspace `../AGENTS.md` §«Interfaz gráfica»).
