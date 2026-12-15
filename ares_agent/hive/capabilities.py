"""Dynamic model capability registry separating verified, declared, and estimated capabilities."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..providers import gemini_thinking_levels, supports_images
from ..settings import Config, Connection, Model

CAPABILITY_DIMENSIONS: tuple[str, ...] = (
    "general_reasoning",
    "software_architecture",
    "code_generation",
    "debugging",
    "frontend_development",
    "backend_development",
    "creative_design",
    "advanced_animation",
    "webgl_shaders",
    "image_generation",
    "image_understanding",
    "tool_calling",
    "structured_output",
    "long_context_reasoning",
)


@dataclass
class CapabilityProfile:
    model_ref: str
    connection: str
    model_id: str
    tier: str
    context_window: int
    max_output: int
    input_price: float | None
    output_price: float | None
    response_speed: float  # higher is faster (1 / latency)
    available: bool
    verified: dict[str, float] = field(default_factory=dict)
    declared: dict[str, float] = field(default_factory=dict)
    estimated: dict[str, float] = field(default_factory=dict)
    historical_success: float = 0.85
    historical_repair_rate: float = 0.10
    observation_count: int = 0

    def score(self, capability: str) -> float:
        """Resolve effective score in [0.0, 1.0]: verified > declared > estimated."""
        if capability in self.verified:
            return self.verified[capability]
        if capability in self.declared:
            return self.declared[capability]
        return self.estimated.get(capability, 0.35)

    def has_capability(self, capability: str, minimum: float = 0.55) -> bool:
        if capability == "image_generation":
            # Never satisfy image generation from generic estimation unless declared or verified.
            return max(self.verified.get(capability, 0.0), self.declared.get(capability, 0.0)) >= minimum
        return self.score(capability) >= minimum

    def provenance(self, capability: str) -> str:
        if capability in self.verified:
            return "verified"
        if capability in self.declared:
            return "declared"
        return "estimated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_ref": self.model_ref,
            "tier": self.tier,
            "context_window": self.context_window,
            "max_output": self.max_output,
            "available": self.available,
            "historical_success": round(self.historical_success, 3),
            "historical_repair_rate": round(self.historical_repair_rate, 3),
            "observation_count": self.observation_count,
            "scores": {cap: round(self.score(cap), 3) for cap in CAPABILITY_DIMENSIONS},
            "provenance": {cap: self.provenance(cap) for cap in CAPABILITY_DIMENSIONS},
        }


def _declared_from_model(model: Model, conn: Connection | None) -> dict[str, float]:
    caps = {c.casefold() for c in model.capabilities}
    declared: dict[str, float] = {}
    if "tools" in caps:
        declared["tool_calling"] = 0.90
    if "json" in caps or "structured" in caps or (conn and conn.protocol == "codex"):
        declared["structured_output"] = 0.90
    if "vision" in caps or (conn and supports_images(conn, model)):
        declared["image_understanding"] = 0.88
    if "image_generation" in caps or "image-gen" in caps or re.search(r"(?:^|[-/])(?:imagen|gpt-image|dall-e|flux)(?:[-/]|$)", model.id, re.I):
        declared["image_generation"] = 0.92
    # Explicit domain tags when configured in runtime.json capabilities
    mapping = {
        "architecture": "software_architecture",
        "reasoning": "general_reasoning",
        "code": "code_generation",
        "coding": "code_generation",
        "debugging": "debugging",
        "frontend": "frontend_development",
        "backend": "backend_development",
        "design": "creative_design",
        "animation": "advanced_animation",
        "webgl": "webgl_shaders",
        "shaders": "webgl_shaders",
        "webgpu": "webgl_shaders",
    }
    for raw_tag in caps:
        if raw_tag in mapping:
            declared[mapping[raw_tag]] = 0.88
        elif raw_tag in CAPABILITY_DIMENSIONS:
            declared[raw_tag] = 0.88
    return declared


def _estimated_from_model(model: Model, conn: Connection | None) -> dict[str, float]:
    mid = model.id.casefold()
    quality_base = 0.30 + 0.12 * model.quality  # 1->0.42, 3->0.66, 5->0.90
    if model.tier == "advanced":
        quality_base = max(quality_base, 0.82)
    elif model.tier == "balanced":
        quality_base = max(quality_base, 0.68)
    elif model.tier == "fast":
        quality_base = min(max(quality_base, 0.52), 0.72)

    est: dict[str, float] = {
        "general_reasoning": quality_base,
        "software_architecture": min(0.95, quality_base + (0.06 if model.tier == "advanced" else -0.05)),
        "code_generation": min(0.95, quality_base + 0.04),
        "debugging": min(0.95, quality_base),
        "frontend_development": min(0.92, quality_base),
        "backend_development": min(0.94, quality_base),
        "creative_design": min(0.92, quality_base - (0.08 if model.tier == "fast" else 0.0)),
        "advanced_animation": max(0.25, quality_base - (0.18 if model.tier == "fast" else 0.04)),
        "webgl_shaders": max(0.20, quality_base - (0.25 if model.tier == "fast" else 0.06)),
        "image_generation": 0.0,  # Strictly never assumed without explicit capability/model ID
        "image_understanding": 0.0 if conn is None else (0.75 if supports_images(conn, model) else 0.0),
        "tool_calling": 0.65 if "tools" in model.capabilities else 0.45,
        "structured_output": 0.78 if (conn and conn.protocol in {"codex", "gemini", "vertex-gemini"}) else 0.65,
        "long_context_reasoning": min(0.92, 0.35 + (0.35 if model.window >= 64000 else 0.10) + 0.05 * model.quality),
    }

    # Lightweight model-family adjustments (never assuming presence of any model)
    # Match the size label as an ID segment. "gemini" itself ends in "mini".
    mini = re.search(r"(?<![a-z0-9])mini(?![a-z0-9])", mid)
    if any(tok in mid for tok in ("hydrogen", "astra", "opus", "pro", "o3", "o4", "sonnet-4", "gpt-5", "gpt-6.2")):
        if model.tier != "fast" and not mini and "luna" not in mid and "flash" not in mid and "carbon" not in mid:
            est["general_reasoning"] = max(est["general_reasoning"], 0.85)
            est["software_architecture"] = max(est["software_architecture"], 0.86)
            est["webgl_shaders"] = max(est["webgl_shaders"], 0.80)
            est["advanced_animation"] = max(est["advanced_animation"], 0.82)
    if any(tok in mid for tok in ("neon", "sonnet", "sol", "coder", "deepseek")):
        est["code_generation"] = max(est["code_generation"], 0.82)
        est["frontend_development"] = max(est["frontend_development"], 0.80)
        est["backend_development"] = max(est["backend_development"], 0.82)
    if any(tok in mid for tok in ("fable", "creative", "design")):
        est["creative_design"] = max(est["creative_design"], 0.86)
        est["frontend_development"] = max(est["frontend_development"], 0.84)
    if mini or any(tok in mid for tok in ("nano", "haiku", "flash", "carbon", "luna", "local", "small")):
        # Economical/fast models get penalized on frontier tasks regardless of large context windows
        est["software_architecture"] = min(est["software_architecture"], 0.62)
        est["webgl_shaders"] = min(est["webgl_shaders"], 0.48)
        est["advanced_animation"] = min(est["advanced_animation"], 0.54)
        est["creative_design"] = min(est["creative_design"], 0.62)
    if conn and conn.protocol in {"gemini", "vertex-gemini"} and gemini_thinking_levels(model.id):
        est["structured_output"] = max(est["structured_output"], 0.85)
    return {k: max(0.0, min(1.0, v)) for k, v in est.items()}


def lead_capable(model: Model) -> bool:
    """Estimate a lead builder for display when discovery supplied no specific tier."""
    return model.quality >= 4 or _estimated_from_model(model, None)["software_architecture"] >= 0.8


class ModelCapabilityRegistry:
    """Dynamic capability registry built from Config, provider metadata, and verified mission history."""

    def __init__(
        self,
        cfg: Config,
        stats: dict[str, Any] | None = None,
        learned_capabilities: dict[str, dict[str, dict[str, float]]] | None = None,
    ):
        self.cfg = cfg
        self.stats = stats or {}
        self.learned_capabilities = learned_capabilities or {}
        self._profiles: dict[str, CapabilityProfile] = {}
        self._build()

    def _build(self) -> None:
        conns = {c.name: c for c in self.cfg.connections}
        for model in self.cfg.models:
            conn = conns.get(model.connection)
            available = bool(conn and conn.approved and model.available)
            declared = _declared_from_model(model, conn)
            estimated = _estimated_from_model(model, conn)

            info = self.stats.get(model.ref, {})
            calls = int(info.get("calls", 0) or 0)
            failed = int(info.get("failed", 0) or 0)
            # Bayesian-smoothed historical success & repair rate
            hist_success = (calls - failed + 4.25) / (calls + 5.0)
            roles = info.get("roles", {})
            total_samples = sum(s for s, _ in roles.values())
            total_rejected = sum(r for _, r in roles.values())
            repair_rate = (total_rejected + 0.4) / (total_samples + 4.0)

            verified: dict[str, float] = {}
            for cap, meta in self.learned_capabilities.get(model.ref, {}).items():
                if meta.get("samples", 0) >= 3 and meta.get("confidence", 0.0) >= 0.5:
                    verified[cap] = max(0.0, min(1.0, float(meta["score"])))

            latency = float(info.get("latency") or model.latency or 4.0)
            self._profiles[model.ref] = CapabilityProfile(
                model_ref=model.ref,
                connection=model.connection,
                model_id=model.id,
                tier=model.tier,
                context_window=model.window,
                max_output=model.output,
                input_price=model.input_price,
                output_price=model.output_price,
                response_speed=1.0 / max(0.05, latency),
                available=available,
                verified=verified,
                declared=declared,
                estimated=estimated,
                historical_success=hist_success,
                historical_repair_rate=repair_rate,
                observation_count=calls + total_samples,
            )

    def get(self, model_ref: str) -> CapabilityProfile | None:
        return self._profiles.get(model_ref)

    def all_profiles(self, *, available_only: bool = True) -> list[CapabilityProfile]:
        return [
            p for p in self._profiles.values()
            if (not available_only or p.available)
        ]

    def register_verified(self, model_ref: str, capability: str, score: float) -> None:
        if profile := self._profiles.get(model_ref):
            profile.verified[capability] = max(0.0, min(1.0, score))

    def capable_of(
        self,
        required_capabilities: tuple[str, ...] | list[str],
        *,
        minimum_score: float = 0.5,
        allowed_connections: set[str] | None = None,
    ) -> list[CapabilityProfile]:
        out = []
        for profile in self.all_profiles(available_only=True):
            if allowed_connections is not None and profile.connection not in allowed_connections:
                continue
            if all(profile.has_capability(cap, minimum_score) for cap in required_capabilities):
                out.append(profile)
        return out
