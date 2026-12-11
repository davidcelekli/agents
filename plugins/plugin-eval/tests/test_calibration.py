"""Judge panel (`judges` setting) and the human-label calibration gate.

Everything here runs offline: `query_llm` is patched, so no model is called and
claude-agent-sdk does not need to be installed.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from plugin_eval.calibration import (
    DEFAULT_FLOOR,
    HumanLabel,
    LabelSet,
    apply_calibration,
    compare,
    load_label_set,
    load_report,
)
from plugin_eval.cli import app
from plugin_eval.engine import EvalEngine
from plugin_eval.layers.judge import JudgeAnalyzer, JudgeConfig, judge_agreement
from plugin_eval.models import Depth, EvalConfig, LayerResult
from plugin_eval.stats import wilson_score_ci

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED = REPO_ROOT / "evals" / "judge-labels" / "seed.json"


def _stub_judge(scores: dict[str, float]):
    """A query_llm stand-in that answers each assessment from `scores`."""

    async def fake(prompt: str, system: str = "", model: str = "", usage_sink=None) -> dict:
        if "Generate 10 synthetic user prompts" in prompt:
            return {"f1": scores["triggering_accuracy"], "predictions": []}
        if "orchestration fitness" in prompt:
            return {"score": scores["orchestration_fitness"]}
        if "Simulate 3 realistic tasks" in prompt:
            return {"score": scores["output_quality"]}
        if "scope calibration" in prompt:
            return {"score": scores["scope_calibration"]}
        raise AssertionError("unexpected prompt")

    return fake


ALL_HIGH = {
    "triggering_accuracy": 0.9,
    "orchestration_fitness": 1.0,
    "output_quality": 0.8,
    "scope_calibration": 0.75,
}


# --------------------------------------------------------------------------
# judges setting
# --------------------------------------------------------------------------


class TestJudgePanel:
    @pytest.mark.asyncio
    async def test_one_judge_keeps_the_single_judge_shape(self, sample_skill_dir: Path):
        with patch("plugin_eval.layers.judge.query_llm", side_effect=_stub_judge(ALL_HIGH)) as q:
            result = await JudgeAnalyzer(JudgeConfig(judges=1)).analyze_skill(sample_skill_dir)
        assert q.call_count == 4
        assert result.sub_scores == ALL_HIGH
        assert "judges" not in result.metadata
        assert result.metadata["orchestration"] == {"score": 1.0}

    @pytest.mark.asyncio
    async def test_three_judges_run_three_panels_and_average(self, sample_skill_dir: Path):
        panels = [
            dict(ALL_HIGH, scope_calibration=0.5),
            dict(ALL_HIGH, scope_calibration=0.75),
            dict(ALL_HIGH, scope_calibration=1.0),
        ]
        # Give each call the next judge's answer for its prompt kind, so the
        # result does not depend on how the panels interleave.
        answers = {k: [p[k] for p in panels] for k in ALL_HIGH}

        async def per_kind(prompt: str, system: str = "", model: str = "", usage_sink=None):
            for key, marker in (
                ("triggering_accuracy", "Generate 10 synthetic user prompts"),
                ("orchestration_fitness", "orchestration fitness"),
                ("output_quality", "Simulate 3 realistic tasks"),
                ("scope_calibration", "scope calibration"),
            ):
                if marker in prompt:
                    value = answers[key].pop(0)
                    return {"f1": value} if key == "triggering_accuracy" else {"score": value}
            raise AssertionError("unexpected prompt")

        with patch("plugin_eval.layers.judge.query_llm", side_effect=per_kind) as q:
            result = await JudgeAnalyzer(JudgeConfig(judges=3)).analyze_skill(sample_skill_dir)

        assert q.call_count == 12
        assert result.sub_scores["scope_calibration"] == pytest.approx(0.75)
        panel_meta = result.metadata["judges"]
        assert panel_meta["count"] == 3
        assert sorted(j["scope_calibration"] for j in panel_meta["per_judge"]) == [0.5, 0.75, 1.0]
        scope = panel_meta["agreement"]["scope_calibration"]
        assert scope["spread"] == pytest.approx(0.5)
        # Pairs (0.5, 0.75) and (0.75, 1.0) are within 0.25; (0.5, 1.0) is not.
        assert scope["pairwise_agreement"] == pytest.approx(2 / 3)
        assert panel_meta["agreement"]["orchestration_fitness"]["pairwise_agreement"] == 1.0

    @pytest.mark.asyncio
    async def test_a_dimension_one_judge_missed_uses_the_others(self, sample_skill_dir: Path):
        responses = iter(
            [
                {"f1": 0.8},
                {"unmeasured": True, "error": "x"},
                {"score": 0.6},
                {"score": 0.5},
                {"f1": 0.6},
                {"score": 0.9},
                {"score": 0.6},
                {"score": 0.5},
            ]
        )

        async def fake(prompt: str, system: str = "", model: str = "", usage_sink=None):
            return next(responses)

        # Sequential semaphore keeps the call order deterministic.
        analyzer = JudgeAnalyzer(JudgeConfig(judges=2, concurrency=1))
        with patch("plugin_eval.layers.judge.query_llm", side_effect=fake):
            result = await analyzer.analyze_skill(sample_skill_dir)
        assert result.metadata["unmeasured"] == []
        agreement = result.metadata["judges"]["agreement"]
        assert sum(a["measured"] for a in agreement.values()) == 7

    def test_agreement_with_one_measurement_has_no_pairs(self):
        out = judge_agreement([{"x": 0.5}, {"x": None}], "x")
        assert out == {"measured": 1, "spread": 0.0, "pairwise_agreement": None}

    def test_engine_passes_judges_through(self, sample_skill_dir: Path):
        engine = EvalEngine(EvalConfig(depth=Depth.STANDARD, judges=2))
        with patch("plugin_eval.layers.judge.query_llm", side_effect=_stub_judge(ALL_HIGH)) as q:
            result = engine.evaluate_skill(sample_skill_dir)
        assert q.call_count == 8
        judge = next(lr for lr in result.layers if lr.layer == "judge")
        assert judge.metadata["judges"]["count"] == 2


# --------------------------------------------------------------------------
# calibration
# --------------------------------------------------------------------------


def _labels(*items: tuple[str, str, float], tolerance: float = 0.25) -> LabelSet:
    return LabelSet(
        name="t",
        provenance="test",
        tolerance=tolerance,
        labels=[HumanLabel(skill=s, dimension=d, score=v, labeler="test") for s, d, v in items],
    )


class TestCompare:
    def test_agreement_counts_and_wilson_bound(self):
        labels = _labels(
            ("a", "scope_calibration", 0.75),
            ("b", "scope_calibration", 0.5),
            ("c", "scope_calibration", 1.0),
        )
        judged = {
            "a": {"scope_calibration": 1.0},  # within 0.25: agrees
            "b": {"scope_calibration": 1.0},  # 0.5 apart: disagrees
            "c": {"scope_calibration": 0.75},  # agrees
        }
        report = compare(labels, judged, judges=1)
        cal = report.dimensions["scope_calibration"]
        assert (cal.trials, cal.agreements, cal.unmeasured) == (3, 2, 0)
        lower, upper = wilson_score_ci(2, 3, confidence=0.95)
        assert cal.wilson_lower == pytest.approx(lower)
        assert cal.wilson_upper == pytest.approx(upper)
        assert [row["agrees"] for row in report.per_label] == [True, False, True]

    def test_unmeasured_judge_counts_as_disagreement(self):
        labels = _labels(("a", "output_quality", 0.5))
        report = compare(labels, {"a": {}}, judges=1)
        cal = report.dimensions["output_quality"]
        assert (cal.trials, cal.agreements, cal.unmeasured) == (1, 0, 1)

    def test_unknown_dimension_is_rejected(self, tmp_path: Path):
        path = tmp_path / "labels.json"
        path.write_text(
            json.dumps(
                {
                    "name": "x",
                    "provenance": "x",
                    "labels": [{"skill": "s", "dimension": "vibes", "score": 1.0, "labeler": "x"}],
                }
            )
        )
        with pytest.raises(ValueError, match="vibes"):
            load_label_set(path)


def _judge_layer() -> LayerResult:
    return LayerResult(layer="judge", score=0.85, sub_scores=dict(ALL_HIGH), metadata={})


def _report(agreements: int, trials: int, judges: int = 1):
    labels = _labels(*[(f"s{i}", "orchestration_fitness", 1.0) for i in range(trials)])
    judged = {
        f"s{i}": {"orchestration_fitness": 1.0 if i < agreements else 0.0} for i in range(trials)
    }
    return compare(labels, judged, judges=judges)


class TestGate:
    def test_below_floor_is_withheld_and_reported(self):
        out = apply_calibration(_judge_layer(), _report(4, 4), floor=DEFAULT_FLOOR, judges=1)
        assert "orchestration_fitness" not in out.sub_scores
        cal = out.metadata["calibration"]
        assert cal["uncalibrated_scores"]["orchestration_fitness"] == 1.0
        assert cal["dimensions"]["orchestration_fitness"]["status"] == "uncalibrated"
        # Dimensions with no labels are uncalibrated too.
        assert cal["dimensions"]["triggering_accuracy"]["status"] == "uncalibrated"
        assert out.sub_scores == {}
        assert out.score == 0.0

    def test_enough_agreement_passes_the_floor(self):
        # 20/20 gives a Wilson lower bound of about 0.84.
        out = apply_calibration(_judge_layer(), _report(20, 20), floor=DEFAULT_FLOOR, judges=1)
        assert out.sub_scores == {"orchestration_fitness": 1.0}
        status = out.metadata["calibration"]["dimensions"]["orchestration_fitness"]["status"]
        assert status == "calibrated"

    def test_judge_count_mismatch_is_uncalibrated(self):
        out = apply_calibration(_judge_layer(), _report(20, 20, judges=1), floor=0.8, judges=3)
        assert out.sub_scores == {}
        reason = out.metadata["calibration"]["dimensions"]["orchestration_fitness"]["reason"]
        assert "1 judge" in reason

    def test_engine_leaves_uncalibrated_judge_scores_out_of_the_composite(
        self, sample_skill_dir: Path, tmp_path: Path
    ):
        report_path = tmp_path / "cal.json"
        report_path.write_text(_report(4, 4).model_dump_json())
        stub = _stub_judge(dict(ALL_HIGH, orchestration_fitness=0.0))

        def run(config: EvalConfig):
            with patch("plugin_eval.layers.judge.query_llm", side_effect=stub):
                return EvalEngine(config).evaluate_skill(sample_skill_dir)

        static_only = EvalEngine(EvalConfig(depth=Depth.QUICK)).evaluate_skill(sample_skill_dir)
        gated = run(EvalConfig(depth=Depth.STANDARD, calibration_path=str(report_path)))
        ungated = run(EvalConfig(depth=Depth.STANDARD))

        def dim(result, name):
            assert result.composite is not None
            return next(d.score for d in result.composite.dimensions if d.name == name)

        # The gated run blends only the static layer for this dimension.
        assert dim(gated, "orchestration_fitness") == pytest.approx(
            dim(static_only, "orchestration_fitness")
        )
        assert dim(ungated, "orchestration_fitness") < dim(gated, "orchestration_fitness")


# --------------------------------------------------------------------------
# seed label set and CLI
# --------------------------------------------------------------------------


class TestSeedLabels:
    def test_seed_skills_exist(self):
        label_set, root = load_label_set(SEED)
        for label in label_set.labels:
            assert (root / label.skill / "SKILL.md").is_file(), label.skill

    def test_seed_is_marked_as_seed_data(self):
        label_set, _ = load_label_set(SEED)
        assert "SEED DATA" in label_set.provenance
        assert {lb.labeler for lb in label_set.labels} == {"seed-unreviewed"}

    def test_seed_cannot_calibrate_the_judge_even_at_full_agreement(self):
        label_set, _ = load_label_set(SEED)
        perfect = {lb.skill: {} for lb in label_set.labels}
        for lb in label_set.labels:
            perfect[lb.skill][lb.dimension] = lb.score
        report = compare(label_set, perfect, judges=1)
        for cal in report.dimensions.values():
            assert cal.agreements == cal.trials
            assert cal.wilson_lower < DEFAULT_FLOOR


def test_calibrate_command_writes_a_report_offline(tmp_path: Path):
    out = tmp_path / "report.json"
    # The stub agrees with every seed label: orchestration 1.0 vs labels of
    # 1.0 and 0.75, scope 0.75 everywhere.
    with patch("plugin_eval.layers.judge.query_llm", side_effect=_stub_judge(ALL_HIGH)):
        result = CliRunner().invoke(app, ["calibrate", str(SEED), "--report", str(out)])
    assert result.exit_code == 0, result.output
    report = load_report(out)
    assert report.label_set == "seed"
    assert report.dimensions["scope_calibration"].agreements == 4
    assert "uncalibrated" in result.stdout
    assert "experimental" in result.stderr


def test_score_rejects_a_missing_calibration_report(sample_skill_dir: Path, tmp_path: Path):
    result = CliRunner().invoke(
        app,
        ["score", str(sample_skill_dir), "--calibration", str(tmp_path / "none.json")],
    )
    assert result.exit_code == 2


def test_score_warns_about_uncalibrated_dimensions(sample_skill_dir: Path, tmp_path: Path):
    report_path = tmp_path / "cal.json"
    report_path.write_text(_report(4, 4).model_dump_json())
    with patch("plugin_eval.layers.judge.query_llm", side_effect=_stub_judge(ALL_HIGH)):
        result = CliRunner().invoke(
            app,
            [
                "score",
                str(sample_skill_dir),
                "--output",
                "json",
                "--calibration",
                str(report_path),
            ],
        )
    assert result.exit_code == 0, result.output
    assert "uncalibrated" in result.stderr
    payload = json.loads(result.stdout)
    judge = next(lr for lr in payload["layers"] if lr["layer"] == "judge")
    assert judge["sub_scores"] == {}
    assert set(judge["metadata"]["calibration"]["uncalibrated_scores"]) == set(ALL_HIGH)


def test_markdown_report_shows_panel_and_calibration():
    from plugin_eval.models import PluginEvalResult
    from plugin_eval.reporter import Reporter

    judge = apply_calibration(_judge_layer(), _report(4, 4), floor=DEFAULT_FLOOR, judges=1)
    judge.metadata["judges"] = {
        "count": 2,
        "per_judge": [{"scope_calibration": 0.5}, {"scope_calibration": None}],
        "agreement": {
            "scope_calibration": {"measured": 1, "spread": 0.0, "pairwise_agreement": None}
        },
    }
    result = PluginEvalResult(plugin_path="p", timestamp="t", config=EvalConfig(), layers=[judge])
    md = Reporter().to_markdown(result)
    assert "## Judge Panel" in md
    assert "| scope_calibration | 0.50, — | 0.00 | — |" in md
    assert "## Judge Calibration" in md
    assert "| orchestration_fitness | uncalibrated |" in md
