"""Request and response models of the browser API. The TypeScript client is generated from these."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt

Timestamp = Annotated[datetime, AfterValidator(lambda value: value.astimezone(UTC))]
Role = Literal["reader", "maintainer", "owner", "finance"]
RunState = Literal["queued", "leased", "running", "analyzing", "complete", "failed", "cancelled", "superseded"]
Verdict = Literal["pass", "fail", "inconclusive"]
Enforcement = Literal["advisory", "enforced"]
Number = int | float
CommitId = Annotated[str, Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class User(BaseModel):
    id: int
    login: str


class Repository(BaseModel):
    id: UUID
    full_name: str
    role: Role


class SessionView(BaseModel):
    user: User
    csrf_token: str
    repositories: list[Repository]


class SetupItem(BaseModel):
    ok: bool
    code: str
    remedy: str | None


class RunnerStatus(BaseModel):
    name: str
    last_seen_at: Timestamp | None
    ok: bool


class Setup(BaseModel):
    installation: SetupItem
    policy: SetupItem
    workload: SetupItem
    runner: SetupItem
    runners: list[RunnerStatus]


class Coverage(BaseModel):
    required: int
    observed: int


class RunSummary(BaseModel):
    id: UUID
    pull_number: int | None
    author: str | None
    base_sha: str
    head_sha: str
    state: RunState
    verdict: Verdict | None
    reason_code: str | None
    coverage: Coverage | None
    enforcement: Enforcement
    created_at: Timestamp
    started_at: Timestamp | None
    finished_at: Timestamp | None
    attempt: int
    current: bool
    finding_count: int


class RunPage(BaseModel):
    items: list[RunSummary]
    next_cursor: str | None


class CreateRun(RequestModel):
    base: CommitId
    head: CommitId
    mode: Literal["explicit"]
    policy_version: Annotated[StrictInt, Field(ge=1, le=2_147_483_647)] | None = None
    workload_id: UUID | None = None


class RunAccepted(BaseModel):
    run_id: UUID
    status_url: str


class Decision(BaseModel):
    outcome: Literal["pass", "fail", "inconclusive", "error", "cancelled"]
    exit_code: int
    check_conclusion: Literal["success", "neutral", "failure", "cancelled"] | None


class Revisions(BaseModel):
    mode: Literal["merge_base", "synthetic_merge", "explicit"]
    base: str
    head: str
    target: str | None


class Source(BaseModel):
    source: str
    version: str
    completeness: str


class Measurement(BaseModel):
    key: str
    case: str
    metric: str
    unit: str
    base: Number | None
    head: Number | None
    delta: Number | None
    relative_delta: float | None
    maximum: int
    minimum_increase: int
    sample_size: int
    required_sample_size: int
    base_samples: list[int | None] | None
    head_samples: list[int | None] | None
    breaches: int
    decision: Verdict
    reason: str
    confidence: str
    cause_status: Literal["hypothesis", "supported", "rejected"] | None
    source: Source | None = None
    input_size: int | None = None


class Missing(BaseModel):
    case: str | None
    metric: str | None
    reason: str
    detail: str | None = None


class FindingSummary(BaseModel):
    key: str
    case: str
    metric: str
    base: Number | None
    head: Number | None
    delta: Number | None
    unit: str
    maximum: int
    cause_status: Literal["hypothesis", "supported", "rejected"] | None


class UsageSummary(BaseModel):
    provenance: str
    attempts: int
    attempts_with_usage: int
    unknown_attempts: int
    successful_tasks: int
    models: dict[str, int]
    total_nano_usd: str | None
    per_success_nano_usd: str | None
    priced_as_of: str | None


class Usage(BaseModel):
    base: UsageSummary
    head: UsageSummary


class Artifact(BaseModel):
    key: str
    size: int
    digest: str
    expires_at: Timestamp
    expired: bool


class RunDetail(BaseModel):
    id: UUID
    repo_id: UUID
    pull_number: int | None
    author: str | None
    state: RunState
    cancel_requested: bool
    verdict: Verdict | None
    reason_code: str | None
    decision: Decision | None
    coverage: Coverage | None
    revisions: Revisions
    comparison_digest: str
    policy_version: int
    workload_key: str
    workload_version: int
    enforcement: Enforcement
    attempt: int
    current: bool
    parent_run_id: UUID | None
    superseded_by_run_id: UUID | None
    created_at: Timestamp
    started_at: Timestamp | None
    finished_at: Timestamp | None
    measurements: list[Measurement]
    missingness: list[Missing]
    findings: list[FindingSummary]
    usage: Usage | None
    artifacts: list[Artifact]


class Divergence(BaseModel):
    pair: int
    operation: str
    base: int | str
    head: int | str
    fingerprint: str | None = None
    position: int | None = None
    reason: str | None = None


class Intervention(BaseModel):
    key: str
    kind: str
    status: Literal["supported", "rejected", "inconclusive"]
    held_out_cases: list[str]
    intervened: Number | None
    noop: Number | None
    quality: Verdict | None


class FindingEvidence(Measurement):
    first_divergence: Divergence | None = None
    interventions: list[Intervention] = []


class Statement(BaseModel):
    fingerprint: str
    operation: str
    calls: int


class ModelCall(BaseModel):
    operation: str
    number: int
    outcome: str
    reason: str
    model: str
    usage: dict[str, int | None] | None
    billing: str


class Attempt(BaseModel):
    pair: int
    http_status: int | None
    oracle: str
    sql: list[Statement]
    model: list[ModelCall]
    duration_ms: int | None = None


class PairedAttempts(BaseModel):
    base: list[Attempt]
    head: list[Attempt]


class ReplayArguments(BaseModel):
    case: str
    base: str
    head: str
    workload_key: str
    workload_version: int
    comparison_digest: str
    command: str | None


class FindingDetail(BaseModel):
    run_id: UUID
    finding: FindingEvidence
    evidence_status: Literal["available", "expired", "unavailable"]
    attempts: PairedAttempts | None
    replay: ReplayArguments


class Policy(BaseModel):
    version: int
    digest: str
    document: dict
    enforcement: Enforcement
    live_cap_nano_usd: int
    artifact_retention_days: int
    created_by: int
    created_at: Timestamp


class PolicyPage(BaseModel):
    items: list[Policy]
    next_cursor: str | None


class UpdatePolicy(RequestModel):
    document: dict
    enforcement: Enforcement
    live_cap_nano_usd: Annotated[StrictInt, Field(ge=0, le=9_223_372_036_854_775_807)]
    artifact_retention_days: Annotated[StrictInt, Field(ge=1, le=90)]
    reason_code: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class WorkloadCase(BaseModel):
    key: str
    metrics: list[str]
    input_size: int | None


class Workload(BaseModel):
    id: UUID
    key: str
    version: int
    digest: str
    kind: str | None
    is_default: bool
    cases: list[WorkloadCase]
    created_at: Timestamp


class WorkloadList(BaseModel):
    items: list[Workload]


class Cost(BaseModel):
    repository: str
    window_start: Timestamp
    window_end: Timestamp
    runs_counted: int
    runs_excluded: int
    attempts: int
    attempts_with_usage: int
    known_usage_fraction: float | None
    successful_tasks: int
    total_nano_usd: str | None
    cost_per_successful_task_nano_usd: str | None
    models: dict[str, int]
    provenance: Literal["simulated"]
    priced_as_of: str | None


class AuditEvent(BaseModel):
    id: UUID
    created_at: Timestamp
    actor_kind: Literal["github_user", "system"]
    actor_github_user_id: int | None
    action: str
    resource_id: UUID
    reason_code: str


class AuditPage(BaseModel):
    items: list[AuditEvent]
    next_cursor: str | None


class Health(BaseModel):
    status: Literal["ok"]


