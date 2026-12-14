"""Multi-dimensional complexity scoring with configurable weights and historical calibration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

DIMENSIONS: tuple[str, ...] = (
    "reasoning_difficulty",
    "implementation_scope",
    "architectural_complexity",
    "dependency_complexity",
    "visual_creative_requirements",
    "security_sensitivity",
    "tool_usage_requirements",
    "context_requirements",
    "uncertainty",
    "integration_difficulty",
    "verification_difficulty",
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "reasoning_difficulty": 1.35,
    "implementation_scope": 1.15,
    "architectural_complexity": 1.30,
    "dependency_complexity": 1.10,
    "visual_creative_requirements": 1.10,
    "security_sensitivity": 1.25,
    "tool_usage_requirements": 0.90,
    "context_requirements": 0.95,
    "uncertainty": 1.05,
    "integration_difficulty": 1.15,
    "verification_difficulty": 1.00,
}


def complexity_band(score: float) -> str:
    """Map normalized 0-100 score to an operational tier label."""
    if score <= 20:
        return "routine"
    if score <= 40:
        return "basic"
    if score <= 60:
        return "multi_file"
    if score <= 80:
        return "advanced"
    return "frontier"


@dataclass(frozen=True)
class ComplexityAssessment:
    score: float
    band: str
    dimensions: dict[str, float]
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    signals: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 2),
            "band": self.band,
            "dimensions": {k: round(v, 2) for k, v in self.dimensions.items()},
            "signals": list(self.signals),
        }


_PATTERNS: dict[str, tuple[tuple[re.Pattern[str], float, str], ...]] = {
    "reasoning_difficulty": (
        (re.compile(r"\b(?:shader|glsl|wgsl|webgpu|webgl|raymarch|raytrac|fluid|physics|compiler|consensus|distributed|lock-free|cryptograph)\w*\b", re.I), 75.0, "deep-algorithmic-domain"),
        (re.compile(r"\b(?:algorithm|optimi[sz]|schedule|scheduler|concurrency|async|graph|dag|state machine|orchestrat)\w*\b", re.I), 45.0, "algorithmic-reasoning"),
        (re.compile(r"\b(?:debug|race condition|deadlock|memory leak|diagnose|root cause)\b", re.I), 48.0, "diagnostic-reasoning"),
        (re.compile(r"\b(?:typo|rename|formatting|bump version|comment)\b", re.I), -20.0, "trivial-edit"),
    ),
    "implementation_scope": (
        (re.compile(r"\b(?:platform|ecosystem|monorepo|full[- ]stack|multi[- ](?:tenant|service|page|module)|application|website|dashboard)\b", re.I), 55.0, "broad-scope"),
        (re.compile(r"\b(?:independent (?:modules|deliverables|components|tasks)|several|multiple)\b", re.I), 35.0, "multi-deliverable"),
        (re.compile(r"\b(?:single[- ](?:file|script|function)|one (?:file|function|line|typo))\b", re.I), -25.0, "narrow-scope"),
    ),
    "architectural_complexity": (
        (re.compile(r"\b(?:architect|microservice|event[- ]driven|plugin|pipeline|engine|failover|migration|zero[- ]downtime)\w*\b", re.I), 65.0, "system-architecture"),
        (re.compile(r"\b(?:api|backend|frontend|database|storage|router|cache|queue)\b", re.I), 30.0, "subsystem-boundaries"),
    ),
    "dependency_complexity": (
        (re.compile(r"\b(?:three\.js|threejs|babylon|pixi|react|next\.js|svelte|vue|vite|playwright|docker|sqlite|postgres|redis|graphql|grpc)\b", re.I), 45.0, "external-stack"),
        (re.compile(r"\b(?:integrat|backward compat|version|migrate|dependency|lockfile|package\.json)\w*\b", re.I), 35.0, "dependency-coupling"),
    ),
    "visual_creative_requirements": (
        (re.compile(r"\b(?:3d|webgl|webgpu|shader|liquid distortion|parallax|cinematic|particle|canvas|three\.js|svg|generated graphics|motion|choreograph)\w*\b", re.I), 78.0, "advanced-visuals"),
        (re.compile(r"\b(?:responsive|animation|transition|css|ui|ux|design|typography|palette|layout|polished|visually rich|interactive)\b", re.I), 42.0, "visual-design"),
    ),
    "security_sensitivity": (
        (re.compile(r"\b(?:auth(?:entication|orization)?|oauth|jwt|rbac|encrypt|credential|secret|permission|payment|billing|audit|sandbox|xss|csrf|sql injection)\w*\b", re.I), 72.0, "security-critical"),
        (re.compile(r"\b(?:privacy|redact|validate|sanitize|rate[- ]limit)\w*\b", re.I), 38.0, "security-boundary"),
    ),
    "tool_usage_requirements": (
        (re.compile(r"\b(?:npm|build|pytest|test suite|docker|browser|screenshot|git|cli|shell|benchmark|image generation)\b", re.I), 45.0, "tooling-required"),
    ),
    "context_requirements": (
        (re.compile(r"\b(?:repository|codebase|existing|across (?:files|modules|services)|refactor|legacy)\b", re.I), 48.0, "repo-context"),
    ),
    "uncertainty": (
        (re.compile(r"\b(?:modern|rich|polished|best|appropriate|novel|innovative|improve|explore|investigate)\b", re.I), 38.0, "open-ended-spec"),
        (re.compile(r"\b(?:exact|only|keep .* unchanged|preserve|must return|deterministic)\b", re.I), -10.0, "well-constrained"),
    ),
    "integration_difficulty": (
        (re.compile(r"\b(?:end[- ]to[- ]end|e2e|integrat|sync|real[- ]time|contract|cross[- ](?:service|platform)|multi[- ]agent)\w*\b", re.I), 58.0, "integration-heavy"),
    ),
    "verification_difficulty": (
        (re.compile(r"\b(?:visual|render|animation|3d|performance|concurrency|race|load|accessibility|responsive|e2e|browser)\b", re.I), 55.0, "hard-verification"),
        (re.compile(r"\b(?:unit test|pytest|lint|typecheck|syntax)\b", re.I), 25.0, "automated-checks"),
    ),
}


class ComplexityScorer:
    """Score prompts and subtasks across 11 engineering dimensions."""

    def __init__(self, weights: dict[str, float] | None = None):
        self.weights: dict[str, float] = {**DEFAULT_WEIGHTS}
        if weights:
            for dim, val in weights.items():
                if dim in self.weights and val > 0:
                    self.weights[dim] = float(val)

    def score(
        self,
        text: str,
        *,
        file_count: int = 0,
        repo_file_count: int = 0,
        requirement_count: int = 0,
        owned_paths: tuple[str, ...] | list[str] = (),
        required_capabilities: tuple[str, ...] | list[str] = (),
        has_images: bool = False,
        extra_context_bytes: int = 0,
    ) -> ComplexityAssessment:
        dims = {dim: 12.0 for dim in DIMENSIONS}
        signals: list[str] = []
        lowered = text or ""

        for dim, rules in _PATTERNS.items():
            base = dims[dim]
            for pattern, delta, label in rules:
                matches = pattern.findall(lowered)
                if matches:
                    # Diminishing returns for repeated keyword hits; cap per rule.
                    boost = delta if delta < 0 else delta * min(1.35, 1.0 + 0.12 * (len(matches) - 1))
                    base += boost
                    signals.append(label)
            dims[dim] = base

        # Structural signals independent of prompt prose length
        req_count = max(requirement_count, sum(1 for line in lowered.splitlines() if line.strip()))
        if req_count >= 5:
            dims["implementation_scope"] += min(28.0, (req_count - 3) * 4.5)
            dims["integration_difficulty"] += min(18.0, (req_count - 4) * 3.0)
        if file_count >= 2 or len(owned_paths) >= 2:
            n_files = max(file_count, len(owned_paths))
            dims["implementation_scope"] += min(30.0, n_files * 5.0)
            dims["integration_difficulty"] += min(22.0, n_files * 3.5)
        if repo_file_count >= 20:
            dims["context_requirements"] += min(28.0, repo_file_count * 0.4)
        if extra_context_bytes > 20_000:
            dims["context_requirements"] += min(25.0, extra_context_bytes / 8000.0)

        # File-extension / capability awareness (short prompt for .wgsl/.glsl is still complex)
        shader_paths = [p for p in owned_paths if p.lower().endswith((".glsl", ".wgsl", ".vert", ".frag"))]
        if shader_paths or "webgl_shaders" in required_capabilities:
            dims["reasoning_difficulty"] = max(dims["reasoning_difficulty"], 78.0)
            dims["visual_creative_requirements"] = max(dims["visual_creative_requirements"], 75.0)
            dims["verification_difficulty"] = max(dims["verification_difficulty"], 68.0)
            signals.append("shader-engineering")
        if has_images or "image_generation" in required_capabilities:
            dims["visual_creative_requirements"] = max(dims["visual_creative_requirements"], 70.0)
            dims["tool_usage_requirements"] = max(dims["tool_usage_requirements"], 55.0)
            signals.append("multimodal-assets")
        if "software_architecture" in required_capabilities:
            dims["architectural_complexity"] = max(dims["architectural_complexity"], 60.0)
        if "security" in required_capabilities:
            dims["security_sensitivity"] = max(dims["security_sensitivity"], 68.0)

        # Bullet / section density indicates multi-part specification
        bullets = len(re.findall(r"(?m)^\s*(?:#{1,4}\s+|[-*]\s+|\d+[.)]\s+)\S", lowered))
        if bullets >= 3:
            dims["implementation_scope"] += min(20.0, bullets * 3.0)
            dims["uncertainty"] = max(8.0, dims["uncertainty"] - 6.0)

        # Tight single-file / typo guard keeps truly trivial tasks in 0-20
        if re.search(r"\b(?:fix|correct)\s+(?:a|the|one)\s+typo\b", lowered, re.I) and req_count <= 2:
            for d in dims:
                dims[d] = min(dims[d], 18.0)
            signals.append("narrow-typo-cap")

        # Clamp all dimensions to [0, 100]
        clamped = {dim: max(0.0, min(100.0, val)) for dim, val in dims.items()}

        # Weighted mean + peak-dimension influence so a short high-difficulty task
        # (like a custom GPU shader) isn't diluted to "basic" by low scores elsewhere.
        total_w = sum(self.weights[d] for d in DIMENSIONS)
        weighted_avg = sum(clamped[d] * self.weights[d] for d in DIMENSIONS) / max(1e-6, total_w)
        top_three = sorted(clamped.values(), reverse=True)[:3]
        peak_pressure = sum(top_three) / len(top_three)
        overall = max(0.0, min(100.0, 0.62 * weighted_avg + 0.38 * peak_pressure))

        return ComplexityAssessment(
            score=overall,
            band=complexity_band(overall),
            dimensions=clamped,
            weights=dict(self.weights),
            signals=tuple(dict.fromkeys(signals)),
        )
