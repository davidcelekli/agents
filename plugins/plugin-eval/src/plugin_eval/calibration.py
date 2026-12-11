"""Judge calibration: compare LLM judge scores with human labels.

A label set holds human scores for some judge dimensions of some skills. The
`calibrate` command runs the judge on those skills and counts, per dimension,
how often the judge agrees with the human label (within `tolerance`). The
Wilson 95% lower bound of that agreement rate is the calibration figure. When
`score` gets a calibration report, a judge dimension whose lower bound is below
the floor is reported as "uncalibrated" and left out of the composite.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from plugin_eval.models import LayerResult
from plugin_eval.stats import wilson_score_ci

# The judge dimensions a label can target (the judge layer's sub-score keys).
JUDGE_DIMENSIONS: frozenset[str] = frozenset(
    {"triggering_accuracy", "orchestration_fitness", "output_quality", "scope_calibration"}
)

DEFAULT_FLOOR = 0.8


class HumanLabel(BaseModel):
    skill: str  # skill directory, relative to the label file's `root`
    dimension: str
    score: float = Field(ge=0.0, le=1.0)
    labeler: str
    note: str = ""


class LabelSet(BaseModel):
    name: str
    provenance: str
    root: str = "."  # resolved against the label file's directory
    tolerance: float = Field(default=0.25, ge=0.0, le=1.0)
    labels: list[HumanLabel]


class DimensionCalibration(BaseModel):
    trials: int
    agreements: int
    unmeasured: int  # judge returned no score; counted as a disagreement
    agreement_rate: float
    wilson_lower: float
    wilson_upper: float


class CalibrationReport(BaseModel):
    label_set: str
    provenance: str
    tolerance: float
    judges: int
    created: str
    dimensions: dict[str, DimensionCalibration]
    per_label: list[dict[str, Any]] = Field(default_factory=list)


def load_label_set(path: Path) -> tuple[LabelSet, Path]:
    """Load a label file and return it with the directory skill paths resolve against."""
    label_set = LabelSet.model_validate_json(path.read_text(encoding="utf-8"))
    unknown = sorted({lb.dimension for lb in label_set.labels} - JUDGE_DIMENSIONS)
    if unknown:
        raise ValueError(f"labels name unknown judge dimensions: {', '.join(unknown)}")
    return label_set, (path.parent / label_set.root).resolve()


def load_report(path: Path) -> CalibrationReport:
    return CalibrationReport.model_validate_json(path.read_text(encoding="utf-8"))


def agrees(judge: float | None, human: float, tolerance: float) -> bool:
    """A judge score agrees with a human label when it is within `tolerance`."""
    return judge is not None and abs(judge - human) <= tolerance + 1e-9


def compare(
    label_set: LabelSet,
    judge_scores: dict[str, dict[str, float]],
    judges: int,
) -> CalibrationReport:
    """Count judge-human agreement per dimension and attach Wilson 95% bounds.

    `judge_scores` maps each labelled skill to the judge layer's sub-scores.
    A dimension the judge could not measure counts as a disagreement, so an
    unreliable judge cannot look calibrated by failing quietly.
    """
    counts: dict[str, list[int]] = {}  # dim -> [trials, agreements, unmeasured]
    per_label: list[dict[str, Any]] = []
    for label in label_set.labels:
        judged = judge_scores.get(label.skill, {}).get(label.dimension)
        ok = agrees(judged, label.score, label_set.tolerance)
        c = counts.setdefault(label.dimension, [0, 0, 0])
        c[0] += 1
        c[1] += int(ok)
        c[2] += int(judged is None)
        per_label.append(
            {
                "skill": label.skill,
                "dimension": label.dimension,
                "human": label.score,
                "judge": judged,
                "agrees": ok,
            }
        )

    dimensions: dict[str, DimensionCalibration] = {}
    for dim, (trials, agreements, unmeasured) in sorted(counts.items()):
        lower, upper = wilson_score_ci(agreements, trials, confidence=0.95)
        dimensions[dim] = DimensionCalibration(
            trials=trials,
            agreements=agreements,
            unmeasured=unmeasured,
            agreement_rate=agreements / trials,
            wilson_lower=lower,
            wilson_upper=upper,
        )

    return CalibrationReport(
        label_set=label_set.name,
        provenance=label_set.provenance,
        tolerance=label_set.tolerance,
        judges=judges,
        created=datetime.now(UTC).isoformat(),
        dimensions=dimensions,
        per_label=per_label,
    )


async def calibrate(
    label_set: LabelSet,
    root: Path,
    judge: Callable[[Path], Awaitable[LayerResult]],
    judges: int,
) -> CalibrationReport:
    """Run `judge` once on every labelled skill and compare with the labels."""
    judge_scores: dict[str, dict[str, float]] = {}
    for skill in dict.fromkeys(lb.skill for lb in label_set.labels):
        result = await judge(root / skill)
        judge_scores[skill] = {
            k: float(v) for k, v in result.sub_scores.items() if isinstance(v, (int, float))
        }
    return compare(label_set, judge_scores, judges)


def dimension_status(
    report: CalibrationReport, dimension: str, floor: float, judges: int
) -> tuple[str, str]:
    """Return ("calibrated" | "uncalibrated", reason) for one judge dimension."""
    if report.judges != judges:
        return (
            "uncalibrated",
            f"report was made with {report.judges} judge(s), this run uses {judges}",
        )
    cal = report.dimensions.get(dimension)
    if cal is None:
        return "uncalibrated", "no human labels for this dimension"
    if cal.wilson_lower < floor:
        return (
            "uncalibrated",
            f"agreement {cal.agreements}/{cal.trials}, Wilson 95% lower bound "
            f"{cal.wilson_lower:.2f} < floor {floor:.2f}",
        )
    return (
        "calibrated",
        f"agreement {cal.agreements}/{cal.trials}, Wilson 95% lower bound "
        f"{cal.wilson_lower:.2f} >= floor {floor:.2f}",
    )


def apply_calibration(
    judge_result: LayerResult, report: CalibrationReport, floor: float, judges: int
) -> LayerResult:
    """Keep only calibrated judge sub-scores; move the rest to metadata.

    The returned layer's sub_scores feed the composite, so an uncalibrated
    dimension falls back to the other layers. Its raw score stays visible
    under metadata["calibration"]["uncalibrated_scores"].
    """
    kept: dict[str, Any] = {}
    withheld: dict[str, Any] = {}
    statuses: dict[str, dict[str, str]] = {}
    for dim, value in judge_result.sub_scores.items():
        status, reason = dimension_status(report, dim, floor, judges)
        statuses[dim] = {"status": status, "reason": reason}
        (kept if status == "calibrated" else withheld)[dim] = value

    numeric = [float(v) for v in kept.values() if isinstance(v, (int, float))]
    metadata = dict(judge_result.metadata)
    metadata["calibration"] = {
        "label_set": report.label_set,
        "floor": floor,
        "dimensions": statuses,
        "uncalibrated_scores": withheld,
    }
    return judge_result.model_copy(
        update={
            "sub_scores": kept,
            "score": sum(numeric) / len(numeric) if numeric else 0.0,
            "metadata": metadata,
        }
    )


def write_report(report: CalibrationReport, path: Path) -> None:
    path.write_text(json.dumps(report.model_dump(), indent=2) + "\n", encoding="utf-8")
