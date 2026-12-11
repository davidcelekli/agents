"""Layer 2: LLM Judge — semantic evaluation via Claude, model-tiered, async."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from plugin_eval.layers._sdk import collect_sdk_output, usage_total_tokens
from plugin_eval.models import LayerResult
from plugin_eval.parser import ParsedSkill, parse_skill

# ---------------------------------------------------------------------------
# Anchored rubrics
# ---------------------------------------------------------------------------

ORCHESTRATION_RUBRIC = """
Score 0.0 — Poor: Skill acts as standalone agent; manages its own tool calls and sub-tasks.
Score 0.25 — Below average: Skill has some orchestration logic mixed with worker tasks.
Score 0.5 — Average: Skill delegates some tasks but still coordinates multi-step flows itself.
Score 0.75 — Good: Skill is mostly a worker; inputs/outputs documented, minimal coordination.
Score 1.0 — Excellent: Pure worker role; composable, clear contracts, no orchestration logic.
""".strip()

SCOPE_RUBRIC = """
Score 0.0 — Too thin: Stub or trivial wrapper with near-zero unique value.
Score 0.25 — Under-scoped: Covers only a narrow slice; misses obvious related tasks.
Score 0.5 — Average: Reasonable scope but either too broad or somewhat narrow.
Score 0.75 — Well-scoped: Covers one coherent domain; neither bloated nor sparse.
Score 1.0 — Perfectly calibrated: Minimal surface area, maximum cohesion, ideal composability.
""".strip()

# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

_MODEL_MAP: dict[str, str] = {
    "haiku": "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-5",
    "opus": "claude-opus-4-8",
}


def _resolve_model(tier: str) -> str:
    """Map a tier name to a full model ID."""
    return _MODEL_MAP.get(tier, _MODEL_MAP["sonnet"])


# ---------------------------------------------------------------------------
# LLM query helper (abstracted for testability)
# ---------------------------------------------------------------------------


def _extract_and_parse(messages: list) -> dict:
    """Pull assistant text from SDK messages and parse JSON.

    Returns the parsed dict on success, or an {"unmeasured": True, ...} marker
    when the run errored, produced no text, or returned non-JSON.
    """
    output = collect_sdk_output(messages)
    text = output.text.strip()
    raw = text or (output.result or "")
    if output.errored:
        return {
            "unmeasured": True,
            "error": "judge LLM call returned an error result",
            **({"raw": raw} if raw else {}),
        }
    if not raw.strip():
        return {"unmeasured": True, "error": "judge LLM returned no text"}

    stripped = raw.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", stripped)
    if fence_match:
        stripped = fence_match.group(1).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return {"unmeasured": True, "error": "judge response was not valid JSON", "raw": raw}


async def query_llm(
    prompt: str,
    system: str = "",
    model: str = "claude-sonnet-5",
    usage_sink: dict[str, int] | None = None,
) -> dict:
    """Call Claude via the Agent SDK and return a parsed JSON dict.

    Degrades to an {"unmeasured": True, ...} marker (never raises) when the SDK
    is missing or the call fails, so the judge layer can be skipped instead of
    crashing the whole evaluation.

    When `usage_sink` is given, the call's token usage (if any) is added to it
    under the SDK-reported model (falling back to the requested `model` if the
    stream reported none), letting callers accumulate per-model usage across
    calls even when routing or fallback selects a different model.
    """
    try:
        from claude_agent_sdk import (  # type: ignore[import-untyped]
            ClaudeAgentOptions,
            query,
        )
    except ImportError:
        return {
            "unmeasured": True,
            "error": "claude-agent-sdk not installed (uv sync --extra llm)",
        }

    full_prompt = f"{system}\n\n{prompt}" if system else prompt
    try:
        messages = [
            message
            async for message in query(
                prompt=full_prompt,
                options=ClaudeAgentOptions(model=model, allowed_tools=[]),
            )
        ]
    except Exception as exc:  # noqa: BLE001 — judge is best-effort; degrade to unmeasured
        return {"unmeasured": True, "error": f"judge LLM call failed: {exc}"}

    if usage_sink is not None:
        output = collect_sdk_output(messages)
        tokens = usage_total_tokens(output.usage)
        if tokens:
            usage_model = output.model or model
            usage_sink[usage_model] = usage_sink.get(usage_model, 0) + tokens

    return _extract_and_parse(messages)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _measured_score(result: Any, key: str) -> float | None:
    """Return the numeric score for an assessment, or None if it was unmeasured.

    Tolerates non-dict JSON (e.g. a list or bare string) by treating it as
    unmeasured rather than raising.
    """
    if not isinstance(result, dict) or result.get("unmeasured"):
        return None
    val = result.get(key)
    return float(val) if isinstance(val, (int, float)) else None


_DIMENSIONS: tuple[str, ...] = (
    "triggering_accuracy",
    "orchestration_fitness",
    "output_quality",
    "scope_calibration",
)

# Two judges agree on a dimension when their scores are within one rubric step.
AGREEMENT_TOLERANCE = 0.25


def _panel_scores(panel: tuple[Any, Any, Any, Any]) -> dict[str, float | None]:
    """Map one judge's four raw responses to dimension scores (None = unmeasured)."""
    triggering, orchestration, output_quality, scope = panel
    return {
        "triggering_accuracy": _measured_score(triggering, "f1"),
        "orchestration_fitness": _measured_score(orchestration, "score"),
        "output_quality": _measured_score(output_quality, "score"),
        "scope_calibration": _measured_score(scope, "score"),
    }


def judge_agreement(per_judge: list[dict[str, float | None]], dim: str) -> dict[str, Any]:
    """Summarize how closely the judges agree on one dimension.

    `spread` is max - min of the measured scores. `pairwise_agreement` is the
    share of judge pairs whose scores are within AGREEMENT_TOLERANCE; it is
    None when fewer than two judges measured the dimension.
    """
    scores: list[float] = [v for s in per_judge if (v := s[dim]) is not None]
    pairs = [(a, b) for i, a in enumerate(scores) for b in scores[i + 1 :]]
    return {
        "measured": len(scores),
        "spread": (max(scores) - min(scores)) if scores else None,
        "pairwise_agreement": (
            sum(abs(a - b) <= AGREEMENT_TOLERANCE + 1e-9 for a, b in pairs) / len(pairs)
            if pairs
            else None
        ),
    }


@dataclass
class JudgeConfig:
    judges: int = 1
    concurrency: int = 4


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


class JudgeAnalyzer:
    """Semantic skill evaluation using Claude as a judge."""

    def __init__(self, config: JudgeConfig) -> None:
        self.config = config
        self._sem = asyncio.Semaphore(config.concurrency)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def analyze_skill(self, skill_or_dir: Path | ParsedSkill) -> LayerResult:
        """Run the 4 assessments once per judge and return a LayerResult.

        With `judges` > 1, each judge is a separate run of all four
        assessments. The sub-score for a dimension is the mean of the judges
        that measured it, and metadata["judges"] holds each judge's scores and
        how far apart they are.
        """
        skill = skill_or_dir if isinstance(skill_or_dir, ParsedSkill) else parse_skill(skill_or_dir)
        # Local to this call so concurrent/repeated analyze_skill invocations on
        # the same analyzer instance never mix or accumulate token counts.
        model_usage: dict[str, int] = {}
        panels = await asyncio.gather(
            *(self._run_panel(skill, model_usage) for _ in range(self.config.judges))
        )

        per_judge = [_panel_scores(panel) for panel in panels]
        sub_scores: dict[str, float] = {}
        for dim in _DIMENSIONS:
            measured: list[float] = [v for scores in per_judge if (v := scores[dim]) is not None]
            if measured:
                sub_scores[dim] = sum(measured) / len(measured)
        unmeasured = sorted(d for d in _DIMENSIONS if d not in sub_scores)

        # Layer score is display-only; the composite engine blends per-dimension
        # sub_scores (omitted keys are excluded). Use the mean of measured dims.
        score = sum(sub_scores.values()) / len(sub_scores) if sub_scores else 0.0

        # The first judge's raw responses keep the single-judge metadata shape.
        triggering, orchestration, output_quality, scope = panels[0]
        metadata: dict = {
            "triggering": triggering,
            "orchestration": orchestration,
            "output_quality": output_quality,
            "scope": scope,
            "unmeasured": unmeasured,
            "model_usage": model_usage,
        }
        if self.config.judges > 1:
            metadata["judges"] = {
                "count": self.config.judges,
                "per_judge": per_judge,
                "agreement": {dim: judge_agreement(per_judge, dim) for dim in _DIMENSIONS},
            }

        return LayerResult(
            layer="judge",
            score=score,
            sub_scores=sub_scores,
            metadata=metadata,
        )

    async def _run_panel(
        self, skill: ParsedSkill, model_usage: dict[str, int]
    ) -> tuple[dict, dict, dict, dict]:
        """One judge: the four assessments, run concurrently."""
        triggering, orchestration, output_quality, scope = await asyncio.gather(
            self.assess_triggering(skill, model_usage),
            self.assess_orchestration(skill, model_usage),
            self.assess_output_quality(skill, model_usage),
            self.assess_scope(skill, model_usage),
        )
        return triggering, orchestration, output_quality, scope

    # ------------------------------------------------------------------
    # Individual assessments
    # ------------------------------------------------------------------

    async def assess_triggering(
        self, skill: Path | ParsedSkill, usage_sink: dict[str, int] | None = None
    ) -> dict:
        """Generate 10 synthetic prompts and classify triggering accuracy via Haiku."""
        if isinstance(skill, Path):
            skill = parse_skill(skill)
        model = _resolve_model("haiku")

        system = (
            "You are an expert evaluator of Claude Code skills. "
            "Respond ONLY with valid JSON — no explanation, no markdown fences."
        )
        prompt = f"""Given this skill description:

<description>
{skill.description}
</description>

Generate 10 synthetic user prompts: 5 that SHOULD trigger this skill and 5 that should NOT.
For each prompt, also predict whether a typical Claude model would trigger this skill.

Return JSON matching this schema:
{{
  "predictions": [
    {{"prompt": "...", "should_trigger": true, "would_trigger": true}},
    ...
  ],
  "precision": <float 0-1>,
  "recall": <float 0-1>,
  "f1": <float 0-1>
}}"""

        async with self._sem:
            return await query_llm(prompt, system=system, model=model, usage_sink=usage_sink)

    async def assess_orchestration(
        self, skill: Path | ParsedSkill, usage_sink: dict[str, int] | None = None
    ) -> dict:
        """Rate orchestration fitness using an anchored rubric via Sonnet."""
        if isinstance(skill, Path):
            skill = parse_skill(skill)
        model = _resolve_model("sonnet")

        system = (
            "You are an expert evaluator of Claude Code skills. "
            "Respond ONLY with valid JSON — no explanation, no markdown fences."
        )
        prompt = f"""Evaluate this skill's orchestration fitness.

A skill should be a pure WORKER — it should NOT orchestrate other tools or agents.
It should accept clear inputs and produce clear outputs.

Rubric:
{ORCHESTRATION_RUBRIC}

Skill content:
<skill>
{skill.raw_content[:3000]}
</skill>

Return JSON:
{{
  "score": <float 0.0-1.0 matching rubric>,
  "reasoning": "<one sentence>",
  "evidence": ["<quote or observation>", ...]
}}"""

        async with self._sem:
            return await query_llm(prompt, system=system, model=model, usage_sink=usage_sink)

    async def assess_output_quality(
        self, skill: Path | ParsedSkill, usage_sink: dict[str, int] | None = None
    ) -> dict:
        """Simulate 3 tasks and judge output quality via Sonnet."""
        if isinstance(skill, Path):
            skill = parse_skill(skill)
        model = _resolve_model("sonnet")

        system = (
            "You are an expert evaluator of Claude Code skills. "
            "Respond ONLY with valid JSON — no explanation, no markdown fences."
        )
        prompt = f"""Simulate 3 realistic tasks this skill would handle, then evaluate the
expected output quality based on the skill's instructions.

Skill content:
<skill>
{skill.raw_content[:3000]}
</skill>

Return JSON:
{{
  "score": <float 0.0-1.0>,
  "simulations": [
    {{"task": "...", "expected_output": "...", "quality_notes": "..."}}
  ]
}}"""

        async with self._sem:
            return await query_llm(prompt, system=system, model=model, usage_sink=usage_sink)

    async def assess_scope(
        self, skill: Path | ParsedSkill, usage_sink: dict[str, int] | None = None
    ) -> dict:
        """Evaluate scope calibration using an anchored rubric via Sonnet."""
        if isinstance(skill, Path):
            skill = parse_skill(skill)
        model = _resolve_model("sonnet")

        system = (
            "You are an expert evaluator of Claude Code skills. "
            "Respond ONLY with valid JSON — no explanation, no markdown fences."
        )
        prompt = f"""Evaluate this skill's scope calibration.

Rubric:
{SCOPE_RUBRIC}

Skill content:
<skill>
{skill.raw_content[:3000]}
</skill>

Return JSON:
{{
  "score": <float 0.0-1.0 matching rubric>,
  "assessment": "<one sentence>"
}}"""

        async with self._sem:
            return await query_llm(prompt, system=system, model=model, usage_sink=usage_sink)
