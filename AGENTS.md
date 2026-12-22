# Working on ProofMerge

ProofMerge compares paired Python API workloads and produces replayable evidence about correctness, SQL amplification and inference work. Start with the offline lab and use the gates in [plan.md](plan.md) to decide when to expand to repository comparisons, GitHub checks and hosting.

## Project references

- [ProofMerge-PRD.md](ProofMerge-PRD.md) defines user workflows, R01–R12, supported stacks and dashboard routes.
- [ProofMerge-Architecture.md](ProofMerge-Architecture.md) defines process boundaries, evidence and API semantics, permissions, persistence and proposed operations.
- [ProofMerge-Evaluations.md](ProofMerge-Evaluations.md) defines the fixtures, scoring, acceptance evidence and rollout stop conditions.
- [plan.md](plan.md) owns delivery order, parallel assignments and release status. Record changes to a source contract in a decision note and amend the affected phase and acceptance tests.
- Consult the current official GitHub, PostgreSQL, provider and cloud documentation for each external contract as it is implemented. Pin the versions verified. Treat displaced links in Architecture §10 as a documentation issue.

## Ownership in each wave

The lead defines shared interfaces and gives every worker an explicit file scope, test command and completion criteria. Use up to three parallel workers with the lead integrating. Keep dependency-heavy work in sequence. Ask before editing someone else's files or broadening a task.

| Area | Owns | Handoff |
| --- | --- | --- |
| Engine | `packages/core` and its tests | Typed workload, metric and evidence contracts with deterministic verdicts |
| Runner and adapters | `services/runner`, `packages/adapters`, `evals/lab` and associated tests | Paired and reset workloads, externally observed evidence, bounded execution and redaction |
| Control plane | `services/api`, `services/worker`, migrations under `infra` and integration tests | OpenAPI, transactional queue, authorization and publication state |
| Product and verification | `packages/cli`, `apps/web`, scoring, CI and release evidence as assigned | Reproduction path, accessible report, independent verification and release evidence |

At handoff state the changed files, assumptions, passing and failed commands, gaps and external dependencies. The lead reconciles overlapping contracts, runs the combined checks and updates the plan. A fresh reviewer owns independent verification in a later wave. Keep holdout labels and reference fixes outside implementations, runner artifacts and tuning inputs.

## Engineering rules

- Target Python 3.11 and Linux for release. Keep `packages/core` free of network, database and SDK dependencies. Generate the TypeScript client from FastAPI OpenAPI and calculate verdicts server-side.
- Resolve immutable commit IDs and trusted workload and policy versions before dispatch. Keep work, artifacts and publication tied to the frozen identity and active head. Replays and patch checks append linked runs.
- Require an independent response oracle and sufficient telemetry. Preserve missingness, use exact arithmetic for pricing and distinguish simulated requests, observed attempts and billed usage. Three consistent fresh pairs are required for a deterministic enforced failure. Record a causal explanation as a hypothesis until the prescribed controls pass.
- The bundled lab executes only ProofMerge's trusted synthetic workload. Arbitrary repository code, dependency installation and build hooks require the disposable Linux guest boundary. Enforce deadlines, limits and egress outside guests. Confirm cleanup during success, cancellation, timeout and failure.
- Use fixture or sandbox identities, bounded input and explicit field allowlists. Evidence must exclude raw prompts, SQL literals, headers, secrets and customer payloads. Releases need repository-scoped access, retention and audit controls. Live model traffic requires the trusted, capped path defined in the architecture. The default paid-call cap is zero.
- Durable mutations must remain correct under retries and concurrency. Verify transaction ownership, idempotency, lease generation and current-head checks. Keep privileged credentials in their process boundary.

## Local checks and GitHub

- From the ProofMerge root, run `python -m unittest discover -s tests`. Run the normal CLI install and bundled demo with an independent replay before changing the offline milestone status. Compare expected exit codes explicitly because a reproduced regression exits 1.
- Confirm `git rev-parse --show-toplevel` points to this project before staging or committing. Stage explicit paths. Keep credentials, generated reports, fixture data from customers and private evidence out of Git.
- Use focused `codex/` branches and draft PRs targeting the project's confirmed default branch. One PR per reviewable contract or end-to-end slice. Describe the change, reproduction, test results, open gaps and rollback. Require passing checks and human review before production enforcement. GitHub check workflows only accept trusted policy inputs.
- Use the planning skill for scope and phase work and the GitHub connector or authenticated CLI for repository changes. Use the relevant official documentation, browser accessibility tooling and deployment skill for the systems actually introduced by each phase.
