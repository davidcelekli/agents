"""Typer CLI for plugin-eval."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from plugin_eval.engine import EvalEngine
from plugin_eval.models import Depth, EvalConfig
from plugin_eval.reporter import Reporter

app = typer.Typer(
    name="plugin-eval",
    help="Evaluate Claude Code plugins and skills.",
    add_completion=False,
)
console = Console()
stderr_console = Console(stderr=True)

EXPERIMENTAL_NOTE = (
    "note: the judge and Monte Carlo layers are experimental and not validated "
    "against human labels; see evals/README.md"
)


def _detect_target(path: Path) -> str:
    """Return 'skill' if SKILL.md exists, 'plugin' if .claude-plugin/ exists, else 'unknown'."""
    if (path / "SKILL.md").exists():
        return "skill"
    if (path / ".claude-plugin").exists():
        return "plugin"
    return "unknown"


def _run_score(
    path: Path,
    depth: Depth,
    output: str,
    verbose: bool,
    concurrency: int,
    threshold: float | None,
    judges: int = 1,
    calibration: Path | None = None,
    calibration_floor: float = 0.8,
) -> int:
    """Core scoring logic; returns exit code."""
    if not path.exists():
        console.print(f"[red]Error: Path does not exist: {path}[/red]")
        raise typer.Exit(code=2)
    if calibration is not None and not calibration.is_file():
        console.print(f"[red]Error: Calibration report does not exist: {calibration}[/red]")
        raise typer.Exit(code=2)

    config = EvalConfig(
        depth=depth,
        output_format=output,
        verbose=verbose,
        concurrency=concurrency,
        judges=judges,
        calibration_path=str(calibration) if calibration is not None else None,
        calibration_floor=calibration_floor,
    )
    engine = EvalEngine(config)

    target = _detect_target(path)
    if target == "skill":
        if depth != Depth.QUICK:
            typer.echo(EXPERIMENTAL_NOTE, err=True)
        result = engine.evaluate_skill(path)
    elif target == "plugin":
        if depth != Depth.QUICK:
            stderr_console.print(
                f"[yellow]warning:[/yellow] plugin-level evaluation only runs the "
                f"static layer; judge and Monte Carlo layers require per-skill "
                f"evaluation. Requested depth [bold]{depth.value}[/bold] will be "
                f"served from the static layer only — confidence label will be "
                f"[bold]Estimated[/bold] regardless. To use the deeper layers, "
                f"point at an individual skill directory."
            )
        result = engine.evaluate_plugin(path)
    else:
        # Attempt skill evaluation as fallback
        result = engine.evaluate_skill(path)

    reporter = Reporter()
    if output == "json":
        typer.echo(reporter.to_json(result))
    elif output == "html":
        typer.echo(reporter.to_html(result))
    else:
        # Default: markdown
        typer.echo(reporter.to_markdown(result))

    judge_layer = next((lr for lr in result.layers if lr.layer == "judge"), None)
    if judge_layer is not None:
        unmeasured = judge_layer.metadata.get("unmeasured") or []
        if unmeasured:
            stderr_console.print(
                f"[yellow]warning:[/yellow] LLM judge could not measure "
                f"{', '.join(unmeasured)}; composite computed from the remaining "
                f"layers. Check that claude-agent-sdk is installed and a model is "
                f"configured (run with --verbose for details)."
            )
        calibration_meta = judge_layer.metadata.get("calibration")
        if isinstance(calibration_meta, dict):
            withheld = sorted(calibration_meta.get("uncalibrated_scores") or {})
            if withheld:
                stderr_console.print(
                    f"[yellow]warning:[/yellow] judge scores for {', '.join(withheld)} "
                    f"are uncalibrated against the human labels and were left out of "
                    f"the composite; see the judge layer's calibration metadata."
                )

    if (
        threshold is not None
        and result.composite is not None
        and result.composite.score < threshold
    ):
        return 1

    return 0


@app.command()
def score(
    path: Path = typer.Argument(..., help="Plugin or skill directory to evaluate"),  # noqa: B008
    depth: Depth = typer.Option(Depth.STANDARD, help="Evaluation depth"),  # noqa: B008
    output: str = typer.Option("markdown", help="Output format: json|markdown|html"),  # noqa: B008
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),  # noqa: B008
    concurrency: int = typer.Option(4, help="Max concurrent LLM calls"),  # noqa: B008
    threshold: float | None = typer.Option(  # noqa: B008
        None, help="Minimum score threshold; exit code 1 if below"
    ),
    judges: int = typer.Option(  # noqa: B008
        1, min=1, max=5, help="Separate LLM judge runs; scores are averaged"
    ),
    calibration: Path | None = typer.Option(  # noqa: B008
        None, help="Calibration report from `plugin-eval calibrate`; gates judge scores"
    ),
    calibration_floor: float = typer.Option(  # noqa: B008
        0.8, min=0.0, max=1.0, help="Minimum Wilson 95% lower bound for a judge dimension"
    ),
) -> None:
    """Evaluate a plugin or skill directory and report its quality score."""
    exit_code = _run_score(
        path,
        depth,
        output,
        verbose,
        concurrency,
        threshold,
        judges,
        calibration,
        calibration_floor,
    )
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


@app.command()
def certify(
    path: Path = typer.Argument(..., help="Plugin or skill directory to certify"),  # noqa: B008
    output: str = typer.Option("markdown", help="Output format: json|markdown|html"),  # noqa: B008
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),  # noqa: B008
    concurrency: int = typer.Option(4, help="Max concurrent LLM calls"),  # noqa: B008
    threshold: float | None = typer.Option(None, help="Minimum score threshold"),  # noqa: B008
    judges: int = typer.Option(  # noqa: B008
        1, min=1, max=5, help="Separate LLM judge runs; scores are averaged"
    ),
    calibration: Path | None = typer.Option(  # noqa: B008
        None, help="Calibration report from `plugin-eval calibrate`; gates judge scores"
    ),
    calibration_floor: float = typer.Option(  # noqa: B008
        0.8, min=0.0, max=1.0, help="Minimum Wilson 95% lower bound for a judge dimension"
    ),
) -> None:
    """Certify a plugin or skill (runs at deep depth)."""
    exit_code = _run_score(
        path,
        Depth.DEEP,
        output,
        verbose,
        concurrency,
        threshold,
        judges,
        calibration,
        calibration_floor,
    )
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


@app.command()
def calibrate(
    labels: Path = typer.Argument(..., help="Human label file (JSON)"),  # noqa: B008
    report: Path = typer.Option(  # noqa: B008
        Path("judge-calibration.json"), help="Where to write the calibration report"
    ),
    judges: int = typer.Option(  # noqa: B008
        1, min=1, max=5, help="Separate LLM judge runs; scores are averaged"
    ),
    concurrency: int = typer.Option(4, help="Max concurrent LLM calls"),  # noqa: B008
    floor: float = typer.Option(  # noqa: B008
        0.8, min=0.0, max=1.0, help="Floor used for the status column"
    ),
) -> None:
    """Measure LLM judge agreement with human labels (Wilson 95% lower bound)."""
    if not labels.is_file():
        console.print(f"[red]Error: Label file does not exist: {labels}[/red]")
        raise typer.Exit(code=2)
    import asyncio

    from plugin_eval.calibration import (
        calibrate as run_calibration,
    )
    from plugin_eval.calibration import (
        dimension_status,
        load_label_set,
        write_report,
    )
    from plugin_eval.layers.judge import JudgeAnalyzer, JudgeConfig

    try:
        label_set, root = load_label_set(labels)
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(code=2) from exc
    typer.echo(EXPERIMENTAL_NOTE, err=True)
    analyzer = JudgeAnalyzer(JudgeConfig(judges=judges, concurrency=concurrency))
    result = asyncio.run(run_calibration(label_set, root, analyzer.analyze_skill, judges))
    write_report(result, report)

    lines = [
        f"# Judge calibration: {result.label_set}",
        "",
        f"Provenance: {result.provenance}",
        "",
        "| Dimension | Agree | Unmeasured | Wilson 95% | Status |",
        "|---|---|---|---|---|",
    ]
    for dim, cal in result.dimensions.items():
        status, _ = dimension_status(result, dim, floor, judges)
        lines.append(
            f"| {dim} | {cal.agreements}/{cal.trials} | {cal.unmeasured} | "
            f"[{cal.wilson_lower:.2f}, {cal.wilson_upper:.2f}] | {status} |"
        )
    lines += ["", f"Report written to {report}"]
    typer.echo("\n".join(lines))


@app.command()
def init(
    corpus_source: Path = typer.Argument(..., help="Path to plugins directory to index as corpus"),  # noqa: B008
    corpus_dir: Path = typer.Option(  # noqa: B008
        Path.home() / ".plugineval" / "corpus",  # noqa: B008
        help="Where to store corpus index",  # noqa: B008
    ),
) -> None:
    """Initialize corpus from a plugin directory."""
    if not corpus_source.exists():
        console.print(f"[red]Error: Source path does not exist: {corpus_source}[/red]")
        raise typer.Exit(code=2)
    from plugin_eval.corpus import Corpus  # lazy import — Task 10

    corpus = Corpus.init_from_source(corpus_source, corpus_dir)
    console.print(f"[green]Corpus initialized with {corpus.size} skills at {corpus_dir}[/green]")


@app.command()
def compare(
    skill_a: Path = typer.Argument(..., help="First skill directory"),  # noqa: B008
    skill_b: Path = typer.Argument(..., help="Second skill directory"),  # noqa: B008
    depth: Depth = typer.Option(Depth.QUICK, help="Evaluation depth"),  # noqa: B008
    output: str = typer.Option("markdown", help="Output format"),  # noqa: B008
) -> None:
    """Head-to-head comparison of two skills."""
    for p in (skill_a, skill_b):
        if not p.exists():
            console.print(f"[red]Error: Path does not exist: {p}[/red]")
            raise typer.Exit(code=2)
    if depth != Depth.QUICK:
        typer.echo(EXPERIMENTAL_NOTE, err=True)
    config = EvalConfig(depth=depth, output_format=output)
    engine = EvalEngine(config)
    result_a = engine.evaluate_skill(skill_a)
    result_b = engine.evaluate_skill(skill_b)
    score_a = result_a.composite.score if result_a.composite else 0
    score_b = result_b.composite.score if result_b.composite else 0
    lines = [
        f"# Head-to-Head: {skill_a.name} vs {skill_b.name}",
        "",
        f"| | {skill_a.name} | {skill_b.name} | Winner |",
        "|---|---|---|---|",
        f"| **Overall** | {score_a:.0f}/100 | {score_b:.0f}/100 | {'A' if score_a > score_b else 'B' if score_b > score_a else 'Tie'} |",
    ]
    if result_a.composite and result_b.composite:
        for da, db in zip(
            result_a.composite.dimensions, result_b.composite.dimensions, strict=False
        ):
            winner = "A" if da.score > db.score else "B" if db.score > da.score else "Tie"
            name = da.name.replace("_", " ").title()
            lines.append(f"| {name} | {da.score:.2f} | {db.score:.2f} | {winner} |")
    console.print("\n".join(lines))
