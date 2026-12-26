# ProofMerge delivery plan

## Product and scope

ProofMerge helps reviewers of Python APIs reproduce a code change and see which request increased SQL work or inference attempts. A reviewer can start with an offline CLI run and later open the same versioned evidence from a GitHub check. The first useful report shows the failing case, both revisions, the policy threshold, the independent response oracle, and a replay command.

The v1 release supports Python 3.11 and Linux guest runners, FastAPI, pytest, SQLAlchemy with SQLite and PostgreSQL, one verified OpenAI-compatible endpoint, and GitHub. The web interface is optional for running checks. The first installation serves a single organisation with repository-level permissions. Hosted cache and streaming experiments, vLLM metrics, broader SDK support, model judging and proposed patches have separate adoption gates after v1. No automatic merge or repair features are planned.

Authoritative inputs are the [product requirements](ProofMerge-PRD.md), [architecture](ProofMerge-Architecture.md), and [evaluation protocol](ProofMerge-Evaluations.md). This file tracks execution, acceptance, and dependencies. Record changes to approved contracts in an ADR and update the requirement and acceptance mapping in the same PR.

## Delivery status

Built and tested locally means that the code and its automated tests exist. A phase's gate is met only when the evidence in its row does too.

|Phase|State|Still open|
|---|---|---|
|0. Repository and contracts|Done||
|1. Offline lab|Done. [PR #1](https://github.com/KanavjeetS/Proof-Merge/pull/1) holds the first version|Review and merge|
|2. Revision execution and intervention|Built: pinned revisions, disposable Docker guests, PostgreSQL and gateway telemetry, registered interventions with no-op controls, linked replays. All nine guest scenarios pass in CI on Linux within the 15 minute limit|A second clean run on Linux. A virtual machine driver, which fork pull requests need|
|3. Control plane|Built and tested on PostgreSQL 16: API, leases, evidence, retention, deletion. The load and restore drills pass locally|Point-in-time recovery, and the drills on the hosting account|
|4. GitHub integration and UI|Built: webhooks, intake, checks, dashboard. Tested against a simulated GitHub and in Chromium|A test GitHub App installation and a real pull request|
|5. Pilot and hardening|Built: frozen case registry, label-blind external intake/preflight, linked replay validation, scorer and threat model. The synthetic benchmark runs and, as intended, does not pass the release gate|Independent holdout cases, maintainer interviews, the advisory pilot, a penetration test; execute the dedicated owned-fixture hosted workflow before crediting separate-job isolation|
|6. Controlled release|Built: container image, Compose deployment, runner service unit, CI. The deployment test passes locally, from installation to restoring a backup on an empty server|Hosting decisions, Terraform, canary, owner approval|

Enforcement stays off until the phase 5 gate passes. Decisions made on the way are in [docs/decisions](docs/decisions), and the known limits are in the [threat model](docs/threat-model.md).

## Milestones and dependency order

|Phase|Draft PR branches|Depends on|Exit evidence|
|---|---|---|---|
|0. Repository and contracts|`codex/foundation`|Three source specs|Safe Git root, build entry point, ownership, schema decisions, reproducible CI commands|
|1. Offline lab|`codex/lab-core`, `codex/lab-fixtures`, `codex/lab-cli`|Versioned lab inputs and result contracts from 0|Bundled SQLite and model-mock comparisons, exact replay, executable regression case, visible incomplete states|
|2. Revision execution and intervention|`codex/linux-runner`, `codex/revision-compare`, `codex/interventions`|Lab contracts and trust review from 1|Two immutable revisions run in disposable Linux guests, no-op control and revision verification demonstrated|
|3. Control plane|`codex/store-and-leases`, `codex/control-api`, `codex/worker-artifacts`|Run and evidence schema from 1, leasing contracts agreed with 2|PostgreSQL migration, authorization, durable runs and private evidence verified under concurrency|
|4. GitHub integration and UI|`codex/github-app`, `codex/dashboard`, `codex/staging-e2e`|Contract interfaces from 3, guest runner from 2 for end-to-end staging|One current-head check links to an authorized report, and roles and failure states are visible in the browser|
|5. Pilot and hardening|`codex/eval-holdout`, `codex/ops-hardening`, `codex/pilot`|Offline staging checks from 4 and participating maintainers|Reproducible independent cases, advisory pilot, recovery drill, measured coverage and documented blockers|
|6. Controlled release|`codex/release-readiness`|Release and enforcement evidence from 5, environment and owner approvals|Canary, verified rollback, opt-in deterministic enforcement where qualified|

Phases 2 and 3 can overlap after the runner claim, completion, and evidence contracts are pinned. Phase 4 UI work can use an approved OpenAPI snapshot while backend work continues. Keep integrations using fixtures until their real dependency passes its own checks.

## Phase 0 — Repository and contracts

- Establish a ProofMerge-only Git root and confirm it before staging. The initial workspace resolves to an enclosing `D:/` repository. Keep the parent index, branches, remotes, and history untouched. Build a clean base before opening PRs. GitHub publication needs a verified target repository and write access. Production hosting is a separate deployment decision.
- Retain the three source specs and create `AGENTS.md`. Publish a reproducible Python 3.11 development command, test command, and repository layout. Agree on package boundaries before agents create overlapping scaffolding. Add pinned tooling and trusted-branch CI as it becomes executable.
- Freeze the minimal v1 contracts for manifest/schema version, run states, evidence limits, trusted policy source, normalized observations, and exit codes. Record lab coverage explicitly. Check that local artifacts and CI exclude secrets, caches, and customer data.
- Resolve the architecture's missing `schema.sql` with a reviewed PostgreSQL design and Alembic migrations in phase 3. The architecture reference list is shifted starting at entry 3. Correct webhook, row security, OpenTelemetry GenAI, OpenAI caching, and vLLM references when verifying the associated integration against its pinned version.

## Phase 1 — Bundled offline lab

- **Core.** Implement canonical manifests, bounded typed observations, policy evaluation, deterministic rendering, and the decision matrix. Keep `pending` without a verdict. Distinguish violation, incomplete evidence, infrastructure/configuration failure, and cancellation. Show observed versus expected coverage. Compute absolute delta and relative change only when defined. An unrelated missing observation does not erase a reproduced required violation.
- **Fixtures and adapters.** Start with trusted bundled code and disposable SQLite databases. Verify orders with an oracle independent of the baseline and count statement fingerprints after setup. Exercise input sizes 1, 5, 20, and 100, plus empty, duplicate-price, and pagination cases. Reproduce 1 → 21 SELECTs at size 20 using the example budget of head above 3 and delta at least 2. Add deterministic support classification with a duplicated call, a permitted two-sample vote, a retry after 429, unknown-billing timeout, and cache-inclusive input. Any case not yet implemented remains out of measured coverage.
- **CLI and report.** Add `init`, `doctor`, lab execution, replay, and export. Init creates examples without overwriting existing files. Persist fixture/version pins and safe replay arguments. Emit JSON, Markdown and a pytest case from a trusted bounded template. Report unavailable artifacts and explain missing requirements. A fresh run and replay reproduce the lab counts. Separate matching endpoint output from violating resource use. Simulated usage, price assumptions, and actual bills retain distinct provenance.
- **Gate.** Run passing controls, positive cases and missing evidence cases without an account, keys, or a live model. Compare output bytes where the contract promises determinism. Mark this milestone as bundled lab coverage. General Git comparison remains dependent on phase 2.

## Phase 2 — Immutable revisions and Linux guest execution

- Pin both full commits, merge base or synthetic merge mode, source/dependency digests, approved policy and fixture bundle, seed, runner image, resource class, cache class, tool and adapter versions, pricing snapshot, and oracle. Resolve SHA and archives through trusted tooling. Keep the caller's checkout intact. The candidate cannot override trusted tests or budgets.
- Materialize builds and execute application code only in independent disposable Linux guests with separate fixture-backed SQLite or PostgreSQL databases. Keep credentials outside guests. Test external network boundaries, fixture-only endpoints, quotas, deadlines, and cleanup across success, failure, cancellation and host interruption. Retain startup and fixture time separately. Review the threat model and verify containment before enabling candidate revisions. Missing dependencies and unsupported inputs stay explicit.
- Alternate matched execution order and reset fixtures per arm. Run trusted HTTP assertions outside the application for status, schema and invariant outcomes. Collect authoritative SQL and model gateway telemetry where possible. A required trace that is absent, truncated, invalid or interrupted cannot result in pass. Exercise timeout, empty selection, invalid base and budget exhaustion.
- Produce first divergence with case identity, normalized operation, sample size, threshold, confidence and a replay command. Keep a suspected cause as a hypothesis until an approved configuration change restores the budget and preserves oracle quality on fresh inputs. The optional third guest runs one registered intervention, with a separate no-op and held-out controls. Verify a manual patch by comparing a new SHA to the original base and linking both reports without modifying prior evidence.
- **Gate.** Compare pinned revisions twice from a clean environment on Linux. Verify unchanged source checkouts, fresh databases, exact expected outcomes, reproducible metrics, bounded failure handling and zero surviving disposable resources.

## Phase 3 — PostgreSQL, FastAPI and coordinator

- Model organisations, installations, repository membership, immutable policy versions and workloads, runs and attempts, lease generations, bounded findings, artifact pointers, audit events, receipts and outbox. Use Alembic, separate migration and runtime roles, forced row security, transaction-local context, and repository authorization. Exercise forward migrations on empty and previous schemas and verify pooled connection isolation and retained evidence.
- Implement `/v1` run, finding, cancellation, replay, policy, artifact, and runner endpoints. Use UUIDs, UTC, opaque cursors, safe problem responses, idempotency for work creation, ETags for runs, and `If-Match` for policy writes. Establish verified membership and reader, maintainer, owner and finance roles. Reauthorize artifact reads and return an explicit expiry result. Financial aggregates hide traces and source. Session and CSRF protections ship with browser auth.
- Implement durable queue claim and heartbeat fencing by current owner, generation, allowed state and lease deadline. Initial lease expiry is 90 seconds with a 20-second heartbeat. Limit concurrent comparisons to 2 per repository and 10 per organisation. Commit final state, findings and outbox publication intent atomically. Verify idempotent submission, contention, lease expiry, stale completion, cancellation, retries and outbox reconciliation. Retry infrastructure faults within the approved limit and retain application failures.
- Store versioned redacted private evidence outside guest environments. Enforce size and schema limits. Record coverage and missingness. Keep raw prompts, customer payloads, headers, credentials and SQL literals out of defaults. Implement expiry, deletion receipts and orphan cleanup. Draft retention is 14 days for redacted artifacts, 90 for summaries, and 180 for audit, pending the installation's agreement.
- **Gate.** Run API contract, database isolation, load, migration and recovery checks against PostgreSQL. Demonstrate that authorization revocation, stale leases, repeated delivery and missing or expired data are visible and produce their contract outcomes.

## Phase 4 — GitHub checks and dashboard

- Stand up a test GitHub App installation with least privileges. Authenticate webhook bytes using the established GitHub signature verification pattern, deduplicate delivery records and persist receipt and work in one transaction. Resolve repository membership, current refs and approved policy server-side. Correlate the logical check to the comparison and reconcile its remote ID before recreating it. Recheck active head before publication and supersede obsolete jobs. Check delivery retries reuse recorded results. Test fork handling, duplicate deliveries, installation revocation, ambiguous publish responses, stale SHA, and visible incomplete reasons.
- Use the agreed result table. CLI exit codes 0 through 4 correspond to pass, reproduced violation, invalid/missing evidence, config/infrastructure error, and cancelled/superseded. Advisory check results are success, neutral, neutral, neutral, and cancelled respectively. Enforced results are success, failure, failure, failure, and cancelled respectively, with distinct failure reasons. Verify in a test installation before switching on merge protection. Keep initial staging and pilot advisory.
- Build React and TypeScript with Vite under the API origin. Use the generated OpenAPI client. Paginate with server cursors, poll active runs conditionally every five seconds, back off on hidden tabs, and stop on terminal states. The API owns verdicts and cost provenance.

|Screen|Purpose and primary acceptance|
|---|---|
|`/setup`|Connect a repository and runner, validate settings, launch the sample, and see actionable missing prerequisites.|
|`/repos/:id`|Find recent checks by PR and state, filter advisory and enforced runs, and see missing or stale coverage.|
|`/runs/:id`|Review verdict, SHAs, coverage and largest confirmed change. Replay or cancel with the right role and follow superseded links.|
|`/runs/:id/findings/:key`|Read paired timelines and intervention evidence, copy the replay command and see missing or rejected attribution.|
|`/repos/:id/cost`|Read aggregate known usage, rate-card date, cost per successful task and the assumptions behind projections.|
|`/repos/:id/settings`|Review and approve policies, retention and caps as owner. Recover from stale updates.|
|`/audit`|Review owner-only policy and repository actions by actor, resource, time and reason.|

- **Gate.** Stage one synthetic PR regression, inspect the authorized report, replay it, manually fix the revision, and observe the distinct follow-up comparison. Prove a raced older head cannot publish success for the current head. Run Playwright at 375, 768 and 1440 px with keyboard navigation, visible focus, text status, reduced motion, and accessible table alternatives.

## Phase 5 — Evaluation, pilot and operational hardening

- **Evidence.** Freeze benchmark ID, license, revisions, dependencies, seed, runner image, fixture digest, oracle, required telemetry, expected outcome, reference fix and policy before scoring. Keep derivative cases in one split and labels outside the runner. Use an independent reviewer, two maintained projects, and versioned held-out controls. Count unresolved positives as misses and disclose abstentions, exclusions, unsupported strata and denominators. Record deterministic checks over three fresh matched pairs. A mixed required result is inconclusive.
- **Evaluation gate.** Use the proposed 120-case holdout as a starting registry and add explicit failure-mode cases. Target precision ≥95%, recall ≥90%, observed false positives ≤5%, coverage ≥95%, top-three correct cause ≥85%, and reproducible confirmed findings ≥90%. Report Wilson 95% intervals and counts. Enforcement needs at least 100 independent clean controls, zero unresolved required controls and a false-positive Wilson upper bound below 5%. Repeated runs do not increase independent sample counts. For the holdout, controls sharing a revision pair or fault family are not independent; the 100-control minimum extends the initial 120-case proposal to at least 180 fault/clean cases plus executed failure exercises if the original 80-fault mix is retained. The runner preflights frozen licences, commit pairs and workload provenance without labels, and checks actual pinned runtime and licence bytes before guest startup. Strict scoring recomputes the manifest-bound admission receipt from the frozen registry and excludes patch-verification lineage. Changes to a policy get a new benchmark version. Follow the supplied latency sample-size and blinded-rater protocol if those experiments are undertaken.
- **Live inference gate.** Require a trusted revision, approved data, explicit scoped credentials and a capped evaluation account. Defaults permit zero paid usage. Reserve against run and organisation limits before dispatch, reconcile after completion, and retain unknown charges pending reconciliation. Validate the selected adapter against actual provider usage and invoice semantics. Use disjoint billed categories, Decimal accounting, rate-card snapshots, and separate simulated, estimated, observed, and invoiced figures. Cost per success includes all chargeable attempts and is undefined at zero successes. Disclose unknown prices or usage and the coverage and volume behind projections.
- **Operational gate.** Measure first useful local report within 10 minutes on a documented machine, warm added CI p95 below 5 minutes with a 15-minute total comparison deadline, and hosted reads p95 below 500 ms at 20 concurrent users over 10,000 runs. Record queue age, leases, incomplete runs, evidence size, publishing errors, quota use and guest cleanup without PR IDs in metric labels. Drill queue surge, interrupted deploy, vendor outage, backup restore and deletion replay. Verify target RPO 15 minutes and RTO 4 hours. Threat review, dependency license review, recovery evidence and billing reconciliation are required before any paid pilot.
- **Discovery.** Interview five maintainers across at least three projects with consent. Run two independent projects in advisory mode for two weeks before enforcement. Counterbalance ordinary CI, paired evidence and intervention evidence. Record time to independently verified diagnosis, incorrect and unresolved diagnoses, CI minutes, usage and interruptions. The 50% median diagnosis time reduction is a trial target. Publish findings with scope and exclusions after measuring them.

## Phase 6 — Deployment and release controls

- Ratify the target hosting region, account boundaries, retention, cost ceilings and ownership before provisioning. The architecture proposes AWS Mumbai, separate staging and production accounts, an API and private worker on ECS, private PostgreSQL, private evidence storage and isolated disposable EC2 guests or customer-hosted runners. Prepare Terraform plans, environment approvals, runbooks and tested recovery procedures before activation.
- Build once on trusted CI and promote pinned image digests. Deploy additive migrations first. Canary a single repository and verify reports, auth, cleanup, rollback and budget controls. Release notes include measured support, operational limits, unresolved cases and the evidence used for go/no-go. Record deployment and audit references.
- Keep advisory behavior available. The repository owner opts in to deterministic gates only after the evaluation, staging, recovery and observation gates pass. Pause merge enforcement via audited owner action during an incident. Investigate any false block, narrow affected scope and rerun the affected held-out strata before restoring enforcement.

## Agent waves and PR ownership

Use up to three task agents plus the integration lead per wave. The lead publishes the agreed contracts, allocates disjoint paths, runs focused and cross-component checks, and coordinates dependency-ordered integration. If two workstreams need one shared file, assign one writer and route proposed changes through that writer.

|Wave|Agent A|Agent B|Agent C|Lead integration|
|---|---|---|---|---|
|0–1|Core contract, comparator and renderer|Bundled workloads, adapters and oracles|Plan and lab acceptance review|CLI, repo isolation, packaging and CI|
|2–3|Guest lifecycle and replay manifests|Database migrations, tenant context and leasing|API authorization and contracts|Worker, artifact handling and end-to-end concurrency|
|4|Webhook and Checks adapter|Generated client and web screens|Staging, browser and GitHub contract tests|Cross-system acceptance and PR ordering|
|5–6|Benchmark registry and scorer|Infrastructure and operations drills|Advisory pilot evidence and release verification|Deployment sequence, rollback and go/no-go|

Each PR records requirement IDs, scope, exact test commands and outcomes, outstanding checks, deployment or schema impact, and relevant redacted evidence. Use `codex/` branches and draft PRs after verifying the GitHub target. Protected-branch CI runs formatting, typing, unit and integration checks for affected components and checks pinned dependencies. Keep credentials and deployment in trusted workflows. Keep PR candidate execution inside the reviewed runner boundary. Resolve shared contracts first, then open dependent PRs against a known base and verify required checks after rebasing.

## Requirements traceability

|ID|Phase|Required evidence|
|---|---|---|
|R01|1|Init detects a Python project, preserves pre-existing files, and offline lab works without an account.|
|R02|2|Immutable revision manifest includes all runtime, workload, dependency, policy and pricing pins. Unavailable inputs produce explicit failure.|
|R03|1, 2|Paired HTTP responses with independent status, schema and semantics checks. Clean fixtures per arm.|
|R04|1, 2|Orders at size 20 show 1 → 21 SELECTs above budget with unchanged amounts. Group by fingerprint and size after setup. SQLite and PostgreSQL agree on supported cases.|
|R05|1, 5|Fixture attempts, retries and permitted votes classify correctly. Unknown usage stays unknown. Trusted usage mapping and price provenance are validated separately.|
|R06|1, 2|Evidence includes before and after, deltas, unit, threshold, sample size, confidence, divergence and runnable replay.|
|R07|2|An allowlisted change and no-op on fresh fixtures retain quality and show the expected budget outcomes. Untested causes stay hypotheses.|
|R08|4|Duplicate events yield one logical check and stale completions cannot pass the latest head. Evidence requires repository access.|
|R09|1, 2, 3|Run-and-case replay, JSON, Markdown, bounded pytest case and explicit inaccessible or expired artifact result.|
|R10|3, 4|Owner-only versioning, retention, budget and enforcement updates with audit, concurrency control and trusted policy sourcing.|
|R11|2, 4|A new SHA reuses the original base, exercises failed and unseen cases, and links the unchanged failed evidence.|
|R12|1, 2, 3|Timeout, empty case selection, truncated trace, exhausted budget and invalid base all produce visible non-pass states.|

## Evidence hardening acceptance (feature branch)

- A clean fixture's explicit no-findings result is not interchangeable with an absent case.
- New CLI artifacts bind each case's frozen recipe and measurement context; absent provenance is not inferred.
- Enforcement remains blocked without a real frozen holdout, at least 100 independent clean control families,
  and demonstrated handling of missing data, cancellation and failed runs. More synthetic variants do not meet this bar.
- Hosted Docker revision execution is an explicit per-repository trust decision; no VM isolation has been demonstrated.
- Release acceptance and migration are documented in [evaluation](docs/evaluation.md) and
  [the boundary decision](docs/decisions/0002-guest-boundary.md).


- Owned-fixture image follow-up: run 51944785837 rejected six different application image IDs. Keep the failed aggregate as negative evidence. Test the normalized overlay and deterministic local OCI archive on a fresh set of six hosted arms; do not promote until all actual IDs agree and aggregation passes. This is separate from independent holdout and production gates.
