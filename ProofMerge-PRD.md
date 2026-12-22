# ProofMerge | Technical product requirements
Version 0.1 • 22 December 2026 • Design for a solo build • No release claim

## Decision

Build a local-first change verifier for teams shipping Python APIs. Answer “Which request became more expensive or did more work, and what evidence would justify changing the code?” Engineers should be able to run it on a laptop and attach the same evidence to a GitHub check. Companies can evaluate adoption without exporting prompts or granting access to production. The dashboard is optional for running checks.

Start with a support endpoint that silently calls a model twice and an orders endpoint that issues one query per row. Both still return correct responses. The first useful release compares two Git revisions without editing either, produces a replay command and shows the exact metric that crossed a versioned budget. The included lab measures toy cases only.

## Customers and discovery
- A senior reviewer wants a short verdict on the current head SHA and a reproducible failing case. Measure median minutes from opening the report to identifying a verified cause.
- The application owner defines what successful completion means and sets per-workload budgets. Measure successful tasks, additional provider attempts and estimated spend per successful task.
- Platform engineering controls compute, egress, retention, repository membership and merge enforcement. Measure CI minutes, interruptions and false blocks.
- A finance viewer can see aggregate cost assumptions and coverage without raw traces or source code.

Before enforcement, interview five maintainers across at least three projects. Ask them to walk through their last escaped regression, inspect the actual signal available before merge, record time spent, and identify which checks they would allow to block. Obtain consent before collecting data. Trial in observation mode for two weeks. Reconsider the product if reviewers cannot reproduce the findings or teams decline to define workloads. No interviews or savings are claimed here.

## Experience and acceptance
|ID|User workflow|Release acceptance|
|---|---|---|
|R01|Install CLI and run proofmerge init|Detect Python project, emit example policy and fixtures without overwriting files. Offline demo needs no account.|
|R02|Run proofmerge compare --base SHA --head SHA --policy PATH|Pin both commits, test bundle, lockfiles, runner digest, fixture seed, pricing and tool versions. Record missing prerequisites.|
|R03|Inspect an API change|Run isolated paired HTTP cases with fixture resets and an independent response oracle. Surface changed status, schema and semantic assertions.|
|R04|Inspect SQL amplification|Count statements after fixture setup. Show count by normalized statement fingerprint and input size. Repeated 1 to 21 reads at size 20 must trigger the example budget.|
|R05|Inspect inference spend|Report requests, retries, provider usage, model/version and per-task cost. Missing usage yields unknown spend. Duplicate attempts and billed attempts are distinct.|
|R06|Understand a finding|Show base, head, absolute change, relative change where defined, unit, threshold, sample size, confidence, first divergent operation and replay command.|
|R07|Test a suspected explanation|Run a preapproved single intervention in a third environment. Display original, candidate and intervened measurements plus quality. An untested explanation stays a hypothesis.|
|R08|Review on GitHub|Exactly one logical check per comparison. Link evidence and current SHA. Stale jobs cannot publish a passing decision for newer code.|
|R09|Investigate locally|proofmerge replay RUN --case CASE reproduces a pinned fixture. Export JSON, Markdown and a bounded pytest case. Report inaccessible artifacts explicitly.|
|R10|Manage a repository|Owner approves policy version, enforcement, retention and spend caps. Audit every change. A PR cannot loosen its own thresholds.|
|R11|Verify a manual patch|Compare the new revision with the original base on both the failure case and unseen controls. Preserve the failed run and link the new evidence.|
|R12|Operate under failure|A timeout, empty selection, truncated trace, exhausted budget or invalid base never produces a clean result for required checks.|

## Product boundaries
First release supports Linux runners, Python 3.11, FastAPI, pytest, SQLAlchemy with PostgreSQL or SQLite, one OpenAI-compatible adapter with verified usage mapping and GitHub. Offline deterministic fixtures are the default. Real calls require a trusted revision, approved data and a capped evaluation account. Initial install is single organisation, with repository permissions. Multi-tenant SaaS requires isolation review.
 
After the first release, add streaming latency trials, provider cache experiments, optional vLLM metrics, broader SDK support, calibrated model judging and proposed patches in a disposable workspace. Keep these behind flags until their own tests pass. No automatic merges, arbitrary code repairs, cross-provider price equivalence, production traffic capture, universal bug detection or neural-layer attribution.

## Frontend specification
React and TypeScript with a static Vite build served under the API origin. Generate the network client from OpenAPI. Use server-side cursor pagination and conditional polling every 5 seconds during active runs, back off when hidden, stop on terminal states. Never make the UI responsible for verdict calculation.

|Route|Main content and actions|Failure and access states|
|---|---|---|
|/setup|Choose installation, repository and runner. Validate configuration and execute a sample.|Missing permission, no runner heartbeat or missing workloads opens a targeted remedy.|
|/repos/:id|Recent checks by PR, author, state, time and decision. Filter advisory vs enforced. Show coverage and cost unit.|First run instructions, stale results and unsupported stack remain explicit.|
|/runs/:id|Top line verdict, SHAs, workload coverage, largest confirmed change, baseline table, findings sorted by impact. Cancel or replay.|Partial data never styled as success. Link superseding run.|
|/runs/:id/findings/:key|Paired timelines grouped by request, normalized operations, source location if known, intervention matrix, copy replay command.|Show unavailable attribution, rejected hypothesis and missing telemetry.|
|/repos/:id/cost|Cost per successful task, gross spend, model mix, known usage fraction, pricing date, volume sensitivity.|Separate measured usage from projections. Suppress unsupported totals.|
|/repos/:id/settings|Versioned policies, diff preview, retention, test budget and runner status.|Owner only. Reject stale writes and display latest version.|
|/audit|Actor, action, time, affected resource, reason.|Read-only for owners. No raw prompt content.|

Keyboard navigation, visible focus, text labels with icons, colour-independent status, accessible table alternatives and reduced motion. On narrow screens stack the verdict and evidence before charts. Verify at 375, 768 and 1440 px. Never render PR text as active HTML.

## Example acceptance story
An orders change preserves all twenty amounts. The reviewer sees 1 → 21 SELECTs and a failing read budget, runs the generated case, replaces per-row access with one query and reruns. The report now shows one read at every tested size, exact matching outputs and a link to the original failure. The same workflow must handle a duplicated inference request without claiming real spend from a mock.

## Targets, pending measurement
Local first useful report within 10 minutes on a documented reference machine. Warm CI additional p95 under 5 minutes for the agreed fixture set, hard stop at 15 minutes. Hosted report read p95 under 500 ms at 20 concurrent users over 10,000 runs. Maximum 2 active comparisons per repo and 10 per organisation initially. No paid calls by default. Recalibrate these targets from pilot measurements. See the evaluation plan for release criteria.
