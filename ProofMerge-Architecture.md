# ProofMerge | System design and operating contract
Architecture decision record 001 • Proposed • 22 December 2026

## 1. System boundary
Use one modular Python codebase, a separately built web client and three process roles. The local CLI owns the comparison engine. A FastAPI control service handles identity, policies, run metadata and reports. A separate worker leases jobs and publishes checks. Untrusted application code runs outside these processes on disposable machines. Use PostgreSQL as the metadata store and initial durable queue. Do not introduce Redis, Kubernetes, a vector database or an agent framework until a measured bottleneck requires them.

```mermaid
flowchart TD
    GH[GitHub App] --> API[Control API]
    UI[Web client] --> API
    API --> DB[(PostgreSQL)]
    W[Coordinator worker] --> DB
    W --> GH
    W --> H[Trusted runner supervisor]
    CLI[Local CLI] --> H
    H --> A[Base guest]
    H --> B[Head guest]
    H --> C[Optional intervention guest]
    H --> V[Verifier]
    V --> S[(Private evidence store)]
    V --> W
```

These arrows represent logical flow. In customer networks an outbound runner polls the API for a scoped lease. No inbound access to the customer's application is needed. Local mode writes a private run directory instead of contacting the service. Same versioned engine and canonical JSON in both modes.

## 2. Components and repository boundaries
|Directory|Responsibilities|Dependency rule|
|---|---|---|
|packages/core|Typed manifest, usage normalization, pricing, comparisons, policies, report rendering|Pure functions. No network, SDK or database dependencies.|
|packages/cli|init, doctor, compare, replay, export|Depends on core and runner interfaces.|
|packages/adapters|HTTP drivers, SQL counters, model gateway, OTLP mapping|Record source, version and completeness with observations.|
|services/runner|Trusted fixture supervisor, sandbox lifecycle, quota watchdog, redaction|Never holds GitHub write token.|
|services/api|Identity, authorization, ingress, reads and policy writes|No execution of repository code.|
|services/worker|Scheduling, expiry, cancellation, outbox delivery and reconciliation|No shell invocation with PR-controlled text.|
|apps/web|Static interface and generated client|Same origin. No provider credentials.|
|infra and evals|IaC, migrations, runbooks, benchmark registry and scoring|Keep held-out labels out of the runner.|

## 3. One change, from event to check
1. GitHub App subscribes to selected pull request events and installation changes. Request metadata, contents and PR read plus Checks write only. Verify the webhook over the original bytes, reject invalid signatures and deduplicate delivery ID. Persist the receipt and pending work atomically. Respond within 2 seconds as an internal target. Perform expensive work later. [1–3]
2. Resolve permitted repository through the installation registry, never a tenant from request JSON. Snapshot the current target tip, merge base, PR head and approved policy. Default comparison is merge base against head to isolate the branch. A separate integration run compares target tip to a synthetic merge for protected branches. Report conflicts explicitly.
3. Create a comparison identity from canonical JSON covering repo, SHAs, comparison mode, workload bundle, policy digest, seed, runtime image, lock digests, pricing snapshot and adapter versions. Duplicate deliveries reuse a run. Explicit reruns get a new attempt with a parent link. Cancel obsolete queued runs and mark active ones superseded.
4. The supervisor obtains immutable source snapshots with ephemeral read credentials outside guests. Validate archive boundaries and size. Materialize dependencies from a preapproved cache using the pinned lockfile. Treat builds and install hooks as untrusted operations. Missing dependencies make a case unsupported. The trusted policy, tests and budgets come from the approved base or an external bundle.
5. Provision two independent ephemeral guest VMs with identical resource classes, separate disposable databases, matching fixture snapshots and no customer credentials. Default 2 vCPU, 4 GiB RAM, 5 GiB scratch and a 15-minute deadline per comparison. Enforce deny-by-default network outside guests, block instance metadata and host mounts. Allow only fixture endpoints on an isolated network. Destroy guests and ephemeral disks on success, timeout, crash and cancellation. A sweeper reaps abandoned resources by deadline.
6. Replay the identical scenario in matched pairs, alternating order. Run trusted HTTP assertions outside the application. Observe calls through a controlled model gateway and database counters where possible. Internal spans are supplemental because application code can omit them. Missing coverage cannot establish a clean result. Record startup and fixture time independently.
7. Redact and validate bounded evidence outside guests. Reject unknown schema versions, duplicate observation keys, implausible token counts and oversized archives. Keep no SQL literals, raw prompts, headers, secrets or customer payloads by default. Store allowed aggregates, normalized operation labels, call-site offsets, synthetic fixture IDs and content digests.
8. Compare evidence, run approved interventions if budget permits, render a deterministic report, store it privately, then commit final status, finding rows and publication intent in one transaction. Check the active SHA again before publication. Retry delivery without rerunning workloads. Reconcile check IDs after ambiguous timeouts.
9. Return a link requiring repository authorization. Expired evidence is reported as expired. Never describe a regenerated run as the original.

## 4. Runtime and decision contract
Execution states are queued → leased → running → analyzing → complete. Failed, cancelled and superseded are terminal alternatives. Only complete runs can yield pass or fail. System errors yield inconclusive. Pending runs have no verdict. A failed required check takes precedence over missing unrelated observations, and missing required observations otherwise yield inconclusive. Show coverage in both cases.

|Result|CLI exit|Advisory GitHub check|Enforced check|
|---|---|---|---|
|Pass|0|success|success|
|Reproduced violation|1|neutral|failure|
|Evidence missing or invalid|2|neutral|failure with explicit incomplete reason|
|Invalid config or infrastructure error|3|neutral|failure with remedy|
|Cancelled or superseded|4|cancelled|cancelled|

Never use a neutral result as a required blocking gate. Verify branch protection behaviour in a test installation. An organization can adopt enforcement per metric after an observation period.

**Reproduction manifest** includes comparison identity, immutable fixture references, test image, toolchain and runner class, source digests, environment allowlist, RNG seeds, time control, cache class, workload parameters, ordered attempt IDs, expected result oracle, policy, missingness and cost units. Never copy environment variables wholesale. An expired fixture or unavailable model prevents exact replay.

## 5. Data and inference semantics
- Link task → request → operation → attempt. Count a retry as another attempt of one operation. Mark a suspected duplicate only if operation purpose, normalized input and parent task match. Legitimate parallel samples and quorum voting require explicit policy allowances. Distinguish timeouts with unknown billing from confirmed billed attempts.
- Use an adapter per provider and endpoint. Track input, cached reads, cache writes, output, reasoning detail, units, model snapshot, region, billing tier and rate-card timestamp. Normalize disjoint billed categories before summing. For inclusive input subtract verified cached reads once. Do not add reasoning already included in output. Never subtract cache writes unless the billing contract requires it. Refuse unsupported mappings. [5–6]
- Use Decimal and store integer nano-USD or equivalent exact decimals. Per million-token line cost in nano-USD equals tokens × USD per million × 1000. Round once at invoice granularity. Use separate rows for fixed fees. Track estimated price, simulated usage, observed usage and reconciled invoice separately. Missing prices or usage keep totals unknown.
- Cost per success = all chargeable attempts divided by oracle-passing tasks, including expenditure on failures. Zero successes means undefined. Projected monthly delta = per-task paired delta × comparable monthly volume by workload stratum. Require explicit volume, price date, currency, coverage and uncertainty. Never add overlapping intervention savings.
- TTFT uses monotonic client time from request dispatch to first nonempty content chunk. Label as first-content proxy when chunk boundaries differ from tokens. TTFD requires a separate UI paint event. Record inter-chunk gaps, completion latency, timeouts and cancellation independently. TPOT requires reliable token boundaries and at least two output tokens.
- Hosted cache reads are provider reports. Stable prefixes do not guarantee hits. Compare cold and warm cohorts separately with identical priming. vLLM cache counters, queueing and device telemetry require a dedicated instance or isolated time window. Do not assign shared GPU counters to one request. Model weights and internal layers are out of scope. [6–7]
- Offline replay can confirm application call counts and payload changes. It cannot establish provider latency, real cache hits or semantic quality for unseen prompts. Match fixtures by approved request fingerprint and attempt index. Fail closed on a missing fixture. Live evaluation is a separately authorized trusted-job path.

## 6. Causal investigation
Match spans by fixture, logical parent and normalized operation, allowing repeated and parallel calls. Compare counts before aligning durations. Candidate causes are ranked by reproducibility, changed call site, temporal order and share of measured delta. Report the first divergence as evidence, not proof of causality.
 
Intervention allowlist for v1 includes restoring one registered retry limit, retrieval count or prompt template. Freeze all other inputs. Recheck the baseline and candidate, then execute the changed configuration and a no-op control on fresh fixtures. Require the original violation to recur, the intervention to restore the budget, the no-op to retain the violation and quality checks to pass. Repeat with held-out cases. Label as supported only within the workload. A code patch needs its own new SHA. If several factors interact, test the combination and report non-additivity. No arbitrary automatic edits. Generate a pytest case from a fixed trusted template with typed fixture IDs and numeric budgets.

Optional language models receive redacted summaries only and may suggest hypotheses. No tool authority, no verdict writes, no automatic spend increases. A model judge is advisory until calibrated. The initial path needs no external AI key.

## 7. Service interfaces
Version prefix /v1. JSON, UUID resource IDs, UTC timestamps, cursor pagination with an opaque (created_at,id) cursor, limit 50 by default and 100 maximum. Use application/problem+json with stable error code, trace ID and safe detail. Return 401 unauthenticated, 404 inaccessible resources, 409 stale state, 422 invalid schema and 429 with retry delay. Require Idempotency-Key for mutations creating work. Same key with a different payload returns 409.

|Method and route|Actor|Contract|
|---|---|---|
|POST /github/events|Verified GitHub|202 after durable deduplication. Ignore unsupported events.|
|POST /repos/{id}/runs|Maintainer|base, head, mode, policy version, workload ID → 202 run ID and status URL. Resolve refs server-side.|
|GET /repos/{id}/runs|Reader|Filter by PR, state, verdict and time. Return summary only.|
|GET /runs/{id}|Reader|State, coverage, decision, revisions, metric summaries, finding keys and evidence expiry. ETag for polling.|
|GET /runs/{id}/findings/{key}|Reader|Paired evidence, assumptions, intervention results and safe replay arguments.|
|POST /runs/{id}/cancel or /replay|Maintainer|202 new intent. Replay creates child run. No mutation of completed evidence.|
|PUT /repos/{id}/policy|Owner|If-Match required. Validate, append immutable version and audit in same transaction.|
|GET /runs/{id}/artifacts/{key}|Authorized reader|Reauthorize and issue a short-lived scoped download or 410 on expiry.|
|POST /runner/leases|Runner identity|Atomically claim eligible work, return short-lived per-run capability or 204.|
|POST /runner/leases/{id}/heartbeat or /complete|Current lease owner|Generation, manifest digest, evidence references. Reject expired leases and cross-run writes.|

Example response fragment for a confirmed deterministic change
```json
{"schema":1,"state":"complete","verdict":"fail","coverage":{"required":1,"observed":1},"findings":[{"key":"orders.reads.20","metric":"sql.select.count","unit":"queries/request","base":1,"head":21,"delta":20,"maximum":3,"case":"orders-20","cause_status":"hypothesis"}]}
```

## 8. Persistence, identity and concurrency
See schema.sql for the PostgreSQL design draft. Use Alembic migrations, separate migration owner and unprivileged runtime roles, transaction-local tenant context set from verified membership and forced row security. Policy alone is insufficient for a compromised service or privileged database role. Apply repository authorization separately on every read and mutation. No pooled connection retains a previous user's tenant setting. [4]

GitHub installation ID maps to an organisation using a minimal routing table accessible only to ingress. Resolve signed-in GitHub user through server-side OAuth, protect sessions with secure HTTP-only cookies and CSRF checks, validate installation membership at login, on role changes and before exports. Readers view redacted evidence, maintainers run and cancel, owners set budgets, finance sees aggregates only. Revoke immediately on uninstall. Private artifacts use tenant/repo/run prefixes and server-issued keys.

Within tenant scope, claim a queued row with SELECT FOR UPDATE SKIP LOCKED ordered by creation time. Increment generation, set owner and 90-second expiry, commit before starting work. Heartbeat every 20 seconds. Finalize only on matching generation, state, owner and unexpired lease. Retry infrastructure faults twice with jitter. Never retry a failing assertion into a pass. Reconcile orphaned artifacts by digest. Outbox is at-least-once with deterministic external ID and remote lookup before recreation.

## 9. Deployment and operations
- Developer setup uses CLI plus test fixtures. Compose starts local PostgreSQL, API, worker and web for trusted samples only. Keep application data planes off shared developer machines for unknown code. GitHub Actions can invoke observation mode without secrets. Never execute PR code under a privileged pull_request_target job. [1]
- Proposed first hosted installation uses AWS Mumbai for an India-based pilot subject to customer approval. Separate staging and production accounts. TLS load balancer → ECS Fargate API with static UI, private worker, private RDS PostgreSQL Multi-AZ, encrypted S3 lifecycle storage, Secrets Manager and CloudWatch. Disposable EC2 guest instances run in a separate restricted account with no instance role. Build immutable images in trusted CI. Customer-hosted runners are an alternative. No infrastructure provisioned.
- Deploy with Terraform, environment approvals, short-lived deployment credentials, pinned dependencies and image digests. Build once, promote same image, deploy additive migrations first, canary one repository, then expand. Roll back services to previous image and pause enforcement on incident through audited owner action. Never drop old columns in same deployment.
- Keep raw inputs out of storage. Suggested retention 14 days redacted trace artifacts, 90 days summaries, 180 days audit events pending contract. On deletion revoke access first, purge objects and metadata with a deletion receipt, replay tombstones after backup restore. Target RPO 15 minutes and RTO 4 hours. Verify point-in-time recovery and orphan cleanup in staging before rollout.
- Export queue age, heartbeat expiry, time to verdict, incomplete fraction, evidence bytes, check delivery failures, quota usage and estimated comparison cost. Do not use PR IDs as metric labels. Page on oldest queued job over 5 minutes for 10 minutes, repeated publishing failure or missing guest cleanup. On cost spike stop new live trials, preserve evidence and reconcile provider usage. On service outage keep required checks visibly unavailable.
- Cost guardrails include preflight estimates, per-run ceilings, organisation reservations in a transaction, concurrency caps and a hard wall clock. Reserve before live requests, reconcile actual usage and keep unknown charges outstanding. Default live cap is zero. Compute operating cost from measured runner seconds, storage, data transfer and live provider calls before claiming savings.

## 10. Research and decision sources
Official references reviewed for this design. Recheck contracts against pinned versions before implementation.
1. [GitHub Actions trust boundaries](https://docs.github.com/en/actions/reference/security/secure-use)
2. [GitHub check runs and permissions](https://docs.github.com/en/rest/checks/runs)
3. [Webhook delivery handling](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
4. [PostgreSQL row security](https://opentelemetry.io/docs/specs/semconv/gen-ai/gen-ai-spans/)
5. [OpenTelemetry GenAI conventions and migration](https://platform.openai.com/docs/guides/prompt-caching)
6. [OpenAI prompt caching](https://docs.vllm.ai/en/latest/usage/metrics/)
7. [vLLM production metrics](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)

Comparable approaches worth testing against the same fixtures include [AgentCI](https://github.com/Jasvina/agentci) for replay, [Braintrust](https://www.braintrust.dev/articles/llm-eval-pipeline-github-actions) for evaluation comparisons and [CI Guardrail](https://github.com/wartzar-bee/ci-guardrail) for cost checks. The product hypothesis is that controlled interventions and runnable evidence reduce diagnosis time beyond a trace diff. This is unproven.
