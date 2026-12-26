"""Render stored runs as Markdown or a bounded pytest case."""

import json

from packages.core.policy import parse_policy
from packages.core.replay import lineage_kind


def _cell(value: object) -> str:
    return "unknown" if value is None else str(value).replace("|", "\\|")


def render_markdown(artifact: dict) -> str:
    report, manifest = artifact["report"], artifact["manifest"]
    coverage = report["coverage"]
    lines = [
        "# ProofMerge report",
        "",
        f"**{report['verdict'].upper()}**",
        "",
        f"- Run: `{artifact['id']}`",
        f"- Mode: `{manifest['mode']}`",
        f"- Base: `{manifest['base']}`",
        f"- Head: `{manifest['head']}`",
        f"- Comparison digest: `{artifact['comparison_sha256']}`",
        f"- Coverage: {coverage['observed']} of {coverage['required']} required measurements",
    ]
    if artifact["parent_id"]:
        lines.append(f"- Follows run: `{artifact['parent_id']}` ({lineage_kind(artifact)})")
    usage = report["usage"]["head"]
    if usage["attempts"]:
        spend = "unknown" if usage["total_nano_usd"] is None else f"{usage['total_nano_usd']} nano-USD (estimated)"
        lines.append(f"- Head inference: {usage['attempts']} {usage['provenance']} attempts, spend {spend}")
    lines += [
        "",
        "| Case | Metric | Base | Head | Change | Maximum | Unit | Pairs | Decision |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | ---: | --- |",
    ]
    lines += [
        f"| {row['case']} | {row['metric']} | {_cell(row['base'])} | {_cell(row['head'])} | {_cell(row['delta'])} | "
        f"{row['maximum']} | {row['unit']} | {row['sample_size']} | {row['decision']} |"
        for row in report["measurements"]
    ]
    provenance = manifest.get("case_provenance")
    if provenance:
        lines += ["", "## Replay inputs", "", f"- Repository: `{manifest['repository']}`",
                  "", "| Case | Fixture SHA-256 | Fixed input seed | Oracle |", "| --- | --- | ---: | --- |"]
        for name, item in sorted(provenance.items()):
            lines.append(f"| {_cell(name)} | `{item['fixture_sha256']}` | {item['seed']} | {_cell(item['oracle'])} |")
    if admission := manifest.get("admission"):
        spec = admission["spec"]
        lines += ["", "## Benchmark admission", "",
                  f"- Frozen registry digest: `{spec['registry_sha256']}`",
                  f"- Frozen case digest: `{spec['case_sha256']}`",
                  f"- Reviewed source licence: {_cell(spec['licence'])}",
                  f"- Pinned base licence digest: `{spec['source_licence']['base_sha256']}`",
                  f"- Pinned head licence digest: `{spec['source_licence']['head_sha256']}`",
                  "- Admission is a digest-bound consistency receipt, not signed execution or VM attestation."]
    if terminal := artifact["evidence"].get("terminal"):
        lines.append(f"\nTerminal receipt: **{terminal}**. No completed measurements.")
    for finding in report["findings"]:
        lines += [
            "",
            f"## {finding['case']}: {finding['metric']}",
            "",
            f"{finding['base']} → {finding['head']} {finding['unit']}, above the budget of {finding['maximum']}. "
            f"Reproduced in {finding['breaches']} of {finding['required_sample_size']} fresh pairs.",
        ]
        divergence = finding["first_divergence"]
        if divergence:
            lines.append(
                f"First divergence: `{divergence['operation']}` ({divergence['base']} → {divergence['head']})."
            )
        lines.append(f"Cause: {finding['cause_status']}.")
        lines += [
            f"- Intervention `{trial['key']}`: {trial['status']} "
            f"(changed {_cell(trial['intervened'])}, no-op {_cell(trial['noop'])})"
            for trial in finding["interventions"]
        ]
        lines += ["", f"Replay: `{finding['replay_command']}`"]
    if report["missingness"]:
        lines += ["", "## Missing evidence", "", "```json", json.dumps(report["missingness"], indent=2), "```"]
    return "\n".join(lines)


def render_pytest(artifact: dict, case: str | None) -> str:
    """Fill a fixed template with validated identifiers and numeric budgets only."""
    findings = [item for item in artifact["report"]["findings"] if item["case"] == case]
    if case is None or not findings:
        raise ValueError("pytest export requires --case naming a confirmed finding")
    budgets = tuple(parse_policy(artifact["policy"])[item["metric"]] for item in findings)
    manifest = artifact["manifest"]
    if manifest["mode"] == "bundled-lab":
        return (
            "from evals.lab.workloads import LAB_VERSION, run_lab_with_evidence\n"
            "from packages.core.compare import Budget, compare\n\n\n"
            "def test_proofmerge_regression():\n"
            f"    assert LAB_VERSION == {manifest['runtime']['lab_version']!r}\n"
            f"    base, head, _ = run_lab_with_evidence({case!r})\n"
            f"    report = compare(base, head, {budgets!r})\n"
            "    assert report['verdict'] == 'pass', report\n"
        )
    if manifest["mode"] == "revisions":
        identity = {
            "base": manifest["base"],
            "workload_digest": manifest["workload"]["digest"],
            "case": case,
            "policy": artifact["policy"],
        }
        return (
            '"""Set PROOFMERGE_REPO, PROOFMERGE_WORKLOAD and PROOFMERGE_HEAD, then run pytest."""\n'
            "import os\n"
            "from pathlib import Path\n\n"
            "from services.runner.comparison import Request, compare_revisions, load_bundle\n"
            "from services.runner.docker_driver import DockerDriver\n\n"
            f"PINNED = {identity!r}\n\n\n"
            "def test_proofmerge_regression():\n"
            '    bundle = load_bundle(Path(os.environ["PROOFMERGE_WORKLOAD"]))\n'
            '    assert bundle.digest == PINNED["workload_digest"]\n'
            f"    head = os.environ.get(\"PROOFMERGE_HEAD\", {manifest['head']!r})\n"
            '    request = Request(Path(os.environ["PROOFMERGE_REPO"]), PINNED["base"], head, PINNED["policy"],\n'
            '                      bundle, (PINNED["case"],), mode="explicit")\n'
            '    report = compare_revisions(request, DockerDriver())["report"]\n'
            "    assert report[\"verdict\"] == \"pass\", report\n"
        )
    raise ValueError("pytest export is unavailable for this run")
