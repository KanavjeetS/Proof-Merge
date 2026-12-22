"""Render a run as a GitHub check.

Case names, operations and other values that a repository can influence appear
only inside code spans, where GitHub renders no links, HTML or mentions.
"""

import unicodedata

from packages.core.policy import decide

from .github import OUTPUT_LIMIT

CHECK_NAME = "ProofMerge"
_MAX_ROWS = 50
_MAX_CELL = 120
_HEADLINES = {
    "pass": "All required budgets passed",
    "fail": "Budget violation reproduced",
    "inconclusive": "Incomplete: required evidence is missing",
    "error": "Not completed: configuration or infrastructure error",
    "cancelled": "Cancelled or superseded",
}
_REMEDIES = {
    "inconclusive": "Fix the missing or invalid evidence listed below, then run the comparison again.",
    "error": "Resolve the reported error on the runner, then run the comparison again.",
}


def code(value: object) -> str:
    """Show untrusted text literally: one line, no control characters, no way out of the code span."""
    cleaned = "".join(" " if unicodedata.category(char)[0] in "CZ" else char for char in str(value))
    cleaned = cleaned.replace("`", "'").replace("|", "\\|")
    if len(cleaned) > _MAX_CELL:
        cleaned = cleaned[:_MAX_CELL].rstrip("\\") + "..."
    return f"`{cleaned or ' '}`"


def queued_fields(run: dict) -> dict:
    return {
        "status": "queued",
        "output": {"title": "Comparison queued", "summary": _bounded([*_revisions(run), "", "Waiting for a runner."])},
    }


def final_fields(run: dict, findings: list[dict], *, superseded: bool = False) -> dict:
    """Build the completed check. `superseded` withdraws a result that no longer describes the pull request."""
    decision = decide("superseded", None) if superseded else decide(run["state"], run["verdict"])
    conclusion = decision.enforced if run["enforcement"] == "enforced" else decision.advisory
    coverage = run["coverage"] or {}
    lines = [
        f"**{_HEADLINES[decision.outcome]}**",
        "",
        f"- Verdict: {code(decision.outcome if superseded else run['verdict'] or 'none')}",
        f"- State: {code('superseded' if superseded else run['state'])}",
        f"- Enforcement: {code(run['enforcement'])}",
        f"- Coverage: {code(coverage.get('observed', 0))} of {code(coverage.get('required', 'unknown'))} observed",
        *_revisions(run),
    ]
    if superseded:
        lines += ["", "A newer commit, base or attempt exists, so this result does not apply to the pull request."]
    elif decision.outcome in _REMEDIES:
        lines += ["", f"**Why this is incomplete:** {code(run['reason_code'] or 'unknown')}",
                  _REMEDIES[decision.outcome]]
        lines += _missing(run["missingness"] or [])
    elif run["reason_code"]:
        lines += ["", f"Reason: {code(run['reason_code'])}"]
    if findings and not superseded:
        lines += _findings(findings)
    return {
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": _HEADLINES[decision.outcome], "summary": _bounded(lines)},
    }


def _revisions(run: dict) -> list[str]:
    lines = [f"- Base: {code(run['base_sha'])}", f"- Head: {code(run['head_sha'])}"]
    if run["target_sha"]:
        lines.append(f"- Target: {code(run['target_sha'])}")
    return lines


def _missing(entries: list[dict]) -> list[str]:
    lines = [
        f"- {code(entry.get('case') or 'all cases')} {code(entry.get('metric') or 'all metrics')}: "
        f"{code(entry.get('reason'))}"
        for entry in entries[:_MAX_ROWS]
    ]
    if len(entries) > _MAX_ROWS:
        lines.append(f"- {len(entries) - _MAX_ROWS} more in the full report.")
    return ["", *lines] if lines else []


def _findings(findings: list[dict]) -> list[str]:
    lines = ["", "| Case | Metric | Base | Head | Maximum | Minimum increase |", "|---|---|---|---|---|---|"]
    for finding in findings[:_MAX_ROWS]:
        cells = (finding.get(name) for name in ("case", "metric", "base", "head", "maximum", "minimum_increase"))
        lines.append("| " + " | ".join(code(cell) for cell in cells) + " |")
    if len(findings) > _MAX_ROWS:
        lines += ["", f"{len(findings) - _MAX_ROWS} more findings are in the full report."]
    return lines


def _bounded(lines: list[str]) -> str:
    """Cut at a line boundary, so truncation can never leave a code span open."""
    text = "\n".join(lines)
    if len(text) <= OUTPUT_LIMIT:
        return text
    return text[: text.rfind("\n", 0, OUTPUT_LIMIT - 40)] + "\n\nTruncated. See the full report."
