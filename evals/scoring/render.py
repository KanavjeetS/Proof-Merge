"""Markdown form of a scorecard. Every ratio is shown with its sample size and interval."""


def render_markdown(card: dict) -> str:
    benchmark, cases = card["benchmark"], card["cases"]
    lines = [
        f"# Benchmark {benchmark['id']} version {benchmark['version']}",
        "",
        benchmark["description"],
        "",
        f"- Split: {card['split']}",
        f"- Policy digest: `{benchmark['policy_sha256']}`",
        f"- Benchmark runs: {card['runs']} (repeats never add samples)",
        f"- Cases: {cases['registered']} registered, {cases['scored']} scored ({cases['faults']} faults, "
        f"{cases['clean_controls']} clean controls), {cases['failure_mode']} failure-mode, "
        f"{cases['unsupported']} unsupported",
        "",
        "| Measure | Count | Value | Wilson 95% | Target | Gate |",
        "| --- | ---: | ---: | --- | --- | --- |",
    ]
    for name, metric in card["metrics"].items():
        gate = card["gates"].get(name, {"target": "reported only", "status": "-"})
        value = "undefined" if metric["value"] is None else f"{metric['value']:.1%}"
        lines.append(
            f"| {name} | {metric['numerator']}/{metric['denominator']} | {value} | "
            f"{_interval(metric['wilson_95'])} | {gate['target']} | {gate['status']} |"
        )
    enforcement = card["enforcement"]
    lines += [
        "",
        f"## Enforcement gate: {card['gates']['enforcement']['status']}",
        "",
        f"- Independent clean controls: {enforcement['independent_controls']}, flagged: "
        f"{enforcement['false_positive_controls']}, Wilson 95%: {_interval(enforcement['wilson_95'])}",
    ]
    lines += [f"- {blocker}" for blocker in enforcement["blockers"]]
    lines += [
        "",
        "## Exclusions and gaps",
        "",
        f"- Unresolved cases: {_named(card['unresolved'])}",
        f"- Incomplete controls: {card['incomplete_controls']} of {cases['clean_controls']}",
        f"- Findings never replayed: {card['unreplayed_claims']}",
        f"- Failure-mode cases: {_named(card['failure_modes'])}",
        f"- Unsupported cases, outside every ratio above: {_named(card['unsupported'])}",
        f"- Patch and patch-descendant runs excluded: {len(card.get('excluded_patch_runs', []))}",
        f"- Results for cases not in the registry: {', '.join(card['unlisted_results']) or 'none'}",
        f"- Unmeasured strata: {', '.join(card['unmeasured_strata']) or 'none'}",
        "",
        "## Strata of the proposed holdout",
        "",
        "| Stratum | Scored here | Proposed holdout |",
        "| --- | ---: | ---: |",
    ]
    lines += [
        f"| {name} | {row['scored']} | {'separate set' if row['proposed'] is None else row['proposed']} |"
        for name, row in card["strata"].items()
    ]
    if card["split"] != "holdout":
        proposed = sum(row["proposed"] or 0 for row in card["strata"].values())
        lines += [
            "",
            f"Development results only. None of the {proposed} proposed holdout cases has been scored, "
            "and these figures are not external validation.",
        ]
    return "\n".join(lines)


def _interval(value: list[float] | None) -> str:
    return "undefined" if value is None else f"{value[0]:.1%} to {value[1]:.1%}"


def _named(entries: dict[str, str]) -> str:
    return ", ".join(f"{name} ({reason})" for name, reason in entries.items()) or "none"
