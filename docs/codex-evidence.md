# How Codex was used

Codex planned ProofMerge, built the offline lab and wrote the first server components in one session with three subagents
on 22 December 2026. Later work, from commit `179e93f` on, was written with a different AI coding assistant. This page
covers only the Codex work and says where it ends.

The figures come from the local Codex session logs and Git. The logs are not published, because they hold local paths and
account details.

## Sessions

All times are UTC. Each thread ran in Codex 0.179.0, started from the VS Code integration.

| Thread | Started | Model | Effort | Tokens | Result |
| --- | --- | --- | --- | --- | --- |
| Lead | 17:10 | `gpt-6.2-sol` | high | 6.5 M | Read the three specifications, wrote `AGENTS.md`, the CLI, CI and webhook storage, integrated and published |
| `plan` | 17:12 | `gpt-6.2-sol` | high | 2.8 M | `plan.md`, then the PostgreSQL schema, roles and permission checks |
| `core` | 17:12 | `gpt-6.2-sol` | high | 3.2 M | Comparison engine, token accounting, lease queue, and a review of the lab |
| `fixtures` | 17:13 | `gpt-6.2-sol` | high | 3.8 M | Offline lab, revision pinning, signed webhook intake |
| Approval review, two threads | 17:13, 17:23 | `codex-auto-review` | low | 0.7 M | 16 requests to run a command outside the sandbox, all allowed |

The work ended at 17:26. Of 16.9 M input tokens, 98% came from the cache. Output was 0.1 M tokens.

## Capabilities used, and why

| Capability | Use |
| --- | --- |
| Planning skill | Turned the specifications into seven phases with a release gate each |
| `AGENTS.md` | Fixed file ownership, engineering rules and checks before parallel work started. Later work follows it too |
| Parallel subagents | Three workers with separate files. The lead integrated and gave each its next task |
| Subagent as reviewer | `core` reviewed the lab, which it had not written, without editing it |
| Sandbox and approval review | Git, network and Docker commands needed an approval |
| Web search | Checked GitHub's security guidance and pinned the CI actions to commits |
| GitHub connector and CLI | Checked repository access and opened [pull request #1](https://github.com/KanavjeetS/Proof-Merge/pull/1) |

## What the review caught

The `core` review found that the lab reported a pass when both revisions skipped a required case. The lead made the CLI
compare the results with the full list of expected cases and added a regression test before the first pull request. "Missing
evidence is never a pass" has been the main rule of the project since.

## Where the work is

| Commit | Origin |
| --- | --- |
| `08ebbc5` | Codex: specifications, plan and `AGENTS.md` |
| `fa5cc6d` | Codex: offline lab, comparison engine, CLI and CI |
| `39f267c` | Codex wrote the schema, webhooks, leases, revision pinning and token accounting. Later work added small changes and the test runner in the same commit |
| `179e93f` onward through the release candidate implementation | Later implementation used a different assistant |

At commit `92990c2`, 4,084 of 24,738 lines (17%) date from the first three commits. This leaves out lock files, generated
files and the example workloads. These parts are still close to what Codex wrote:

- [The comparison engine](../packages/core/compare.py) and [token accounting](../packages/core/usage.py)
- [The first database migration](../infra/migrations/versions/0001_control_plane.py)
- [Webhook verification](../services/api/webhooks.py) and [ingress](../services/api/ingress.py)
- [The lease queue](../services/worker/leases.py) and [revision pinning](../services/runner/revisions.py)

`git blame -s FILE` shows the origin of each line.

## Model and effort

Every building thread used one model at high effort, and only the approval review used a cheaper setting. High effort
suited the plan, the schema and the lease queue. The CI file and the README did not need it.

## Submission review

Codex reviewed the finished candidate in a separate checkout, reconstructed the published submission branch with its
phase-by-phase commits, exercised the documented installation and synthetic evaluation, and prepared the
[reviewer guide](submission.md). The original implementation section above applies only to the work documented there.
