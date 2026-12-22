# Evaluation protocol and rollout
A test plan is not a benchmark result. Run the lab separately. Record benchmark outcomes only from immutable inputs.

## Three integration targets
1. Orders service. Seed SQLite and then PostgreSQL versions with 1, 5, 20 and 100 rows, duplicate prices, empty results and pagination. Assert stable ordering and exact amounts independently of the base. Mutate batched reads into lazy loads. Exclude schema and fixture SQL. Require the observed query-growth pattern and a failing executable test.
2. Support classification API. Replay deterministic responses through a test gateway. Include one deliberate duplicate, one legitimate two-sample vote, 429 then success, an unknown-billing timeout and cache-inclusive input counts. Require the correct number of attempts, disjoint charge mapping and no invented price. Trusted trials with capped live traffic validate provider mappings separately.
3. Independent maintained Python service with permission or compatible licence. Pin a real issue, pre-fix SHA, fixed SHA and reproducible workload before tuning. Use a separate external reviewer to label evidence. Repeat on a second independent repository before general availability. Record incompatibilities and retain them in coverage. Do not count synthetic examples as external validation.

## Dataset contract
Freeze benchmark ID, repository, licence, revisions, seed, fixture digest, environment, expected oracle, relevant component, required telemetry, thresholds, expected outcome and reference fix. Labels reside in a separate scorer. Keep each underlying bug family and derivative variants in one split. Develop on separate fixtures. Freeze policy before opening the holdout.

Proposed holdout of 120 cases includes 10 each of duplicate calls, context inflation, retry amplification, query growth, cache changes, latency, quality loss and interacting faults, plus 40 clean controls. Unsupported classes must appear as unmeasured. Report v1 metrics only for preregistered supported cases. Add a separate set of missing-data, cancelled and failed-run cases. Do not use the same fixtures to generate and validate a fix.

## Scoring
- Match findings by scenario, metric and direction. Deduplicate matching claims. Score case-level binary detection and finding precision separately. Precision = TP/(TP+FP), recall = TP/(TP+FN), false-positive rate = FP/clean cases. Unresolved positives count as missed. Report abstentions, incomplete controls and covered denominator separately. Undefined ratios remain undefined.
- Initial targets are precision ≥95%, recall ≥90%, observed false positives ≤5%, at least 95% coverage, correct cause among first three ≥85% of all independently labelled faults and reproducible confirmed findings ≥90%. Report sample sizes and Wilson 95% intervals. Even zero false positives in 40 controls leaves a two-sided Wilson upper bound near 8.8%. Require the upper bound below 5% before enforcement, with at least 100 independent clean controls and no unresolved required controls. Repeated runs are not independent cases.
- For deterministic metrics use three fresh pairs. All must reproduce the threshold breach for an enforced failure. Mixed results are inconclusive. Example SQL policy requires head above 3 and increased by at least 2. Explicit budgets handle a zero baseline. Compare raw counts, not rounded percentages.
- Time measurements use a fixed hardware class, randomized matched order, five warmups per arm and at least 30 measured pairs for exploratory medians. Preserve errors and timeouts. For p95 require at least 200 measured pairs and inspect stability across runs. Bootstrap paired resamples with a recorded seed and 10,000 draws. Advisory latency warning when lower 95% bound exceeds both 15% and 50 ms. If intervals straddle budgets, report uncertainty. Preselect primary endpoints and control multiple comparisons before adding enforced timing checks.
- Validate semantic changes with reference outputs and deterministic invariants first. For open responses use at least two blinded human raters, adjudicate disagreements, hold out examples by task, test swapped answer order and report per-class agreement, false accepts and cost. Judge remains advisory. Require zero critical invariant violations and a predeclared quality non-inferiority margin for any optimization claim.
- Human trial compares ordinary CI, paired metrics alone and paired metrics plus intervention evidence. Counterbalance tasks and order across maintainers. Record time to independently verified diagnosis, unresolved cases, compute time, paid usage and interruptions. Report distributions, not just best runs. Target 50% less median diagnosis time without more wrong diagnoses.

## Test matrix and stop conditions
|Layer|Required checks|Stop rollout when|
|---|---|---|
|Core|Token boundaries, zero denominators, currencies, retries, missing usage, deterministic serialization, baseline failures|A partial trace produces pass or known tokens are counted twice|
|Runner|Cancellation, resource exhaustion, fixture reset, failed dependency build, stale lease, orphan sweep|Any cross-run residue, unbounded work or surviving guest|
|Storage|Migrate empty and previous DB, verify row isolation under pooled connections, concurrent claims, deduplication, restore and purge|Any cross-tenant read, stale write or lost event|
|API|Contract validation, duplicate webhook, stale SHA, access revocation, idempotent replay, export expiry|Unauthorized access or obsolete check accepted|
|Browser|Playwright onboarding, incomplete result, keyboard navigation, narrow layout, copy replay, finance role|Decision or cost provenance hidden|
|Operations|20 concurrent readers, queue surge, interrupted deploy, remote outage, backup restoration, quotas|Recovery target missed or paid work escapes cap|

## Rollout
Local dry run → staging GitHub installation → two independent projects in advisory mode → repository-owner opt-in to deterministic gates → gradual expansion. Publish failures and exclusions. Require review of the threat model, dependency licences, consent, least privilege, recovery drill and billing reconciliation before paid pilots. Any false block triggers investigation, scope reduction and a full rerun of affected holdout strata. A changed policy gets a new benchmark version.
