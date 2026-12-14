"""Capability-aware model routing with expected successful completion cost and explanations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..routing import RouteHealth, estimate_cost
from ..settings import Config, Model
from .capabilities import ModelCapabilityRegistry
from .intelligence import TaskNode


@dataclass(frozen=True)
class RoutingDecision:
    task_id: str
    selected_model: str
    provider: str
    tier: str
    expected_completion_cost: float | None
    completion_probability: float
    capability_match: float
    explanation: str
    alternatives: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "selected_model": self.selected_model,
            "provider": self.provider,
            "tier": self.tier,
            "expected_completion_cost": self.expected_completion_cost,
            "completion_probability": round(self.completion_probability, 3),
            "capability_match": round(self.capability_match, 3),
            "explanation": self.explanation,
            "alternatives": list(self.alternatives),
        }


class CapabilityRouter:
    """Selects models by capability fit, complexity, expected successful completion cost, and policy."""

    def __init__(
        self,
        cfg: Config,
        registry: ModelCapabilityRegistry,
        route_health: RouteHealth | None = None,
    ):
        self.cfg = cfg
        self.registry = registry
        self.route_health = route_health or RouteHealth()

    def rank_for_task(
        self,
        task: TaskNode,
        *,
        mode: str = "AUTO",
        allowed_providers: set[str] | None = None,
        remaining_budget: float | None = None,
        busy_models: set[str] | None = None,
        quality_first: bool = False,
        context_bytes: int = 2000,
        output_allowance: int = 1500,
        excluded_models: set[str] | None = None,
    ) -> list[tuple[float, Model, RoutingDecision]]:
        providers = set(allowed_providers) if allowed_providers is not None else set(self.cfg.project_providers())
        excluded = set(excluded_models or ())
        busy = set(busy_models or ())
        complexity = task.complexity.score if task.complexity else 35.0
        req_caps = list(task.required_capabilities)
        if not req_caps:
            req_caps = {
                "ARCHITECT": ["software_architecture", "general_reasoning"],
                "BUILDER": ["code_generation"],
                "SPECIALIST": ["general_reasoning"],
                "REVIEWER": ["debugging", "general_reasoning"],
                "REPAIR": ["debugging", "code_generation"],
                "ASSISTANT": ["general_reasoning"],
            }.get(task.parent_role, ["general_reasoning"])

        # Honor explicit role pins or MANUAL mode
        prefer = self.cfg.roles.get(task.parent_role)
        if prefer and any(m.ref == prefer and m.connection not in providers for m in self.cfg.models):
            prefer = None
        if mode == "MANUAL" and not prefer:
            raise ValueError(f"Select a model for {task.parent_role} in MANUAL mode")

        scored: list[tuple[float, Model, RoutingDecision]] = []
        pool = (
            [m for m in self.cfg.models if m.connection in providers and m.available]
            if "image_generation" in req_caps
            else self.cfg.selectable_models()
        )
        for model in pool:
            if model.connection not in providers or model.ref in excluded:
                continue
            if prefer and model.ref != prefer:
                continue
            if model.window < context_bytes // 3 + min(model.output, output_allowance):
                continue
            if self.route_health.delay(model) > 0:
                continue

            profile = self.registry.get(model.ref)
            if profile is None or not profile.available:
                continue

            # Hard guard: image_generation cannot be served by a vision-only or non-image-gen model
            if "image_generation" in req_caps and not profile.has_capability("image_generation", 0.5):
                continue

            cap_scores = [profile.score(c) for c in req_caps]
            cap_match = sum(cap_scores) / max(1, len(cap_scores))
            min_cap = min(cap_scores) if cap_scores else 0.5

            # Penalize assigning high-complexity or shader/architecture work to weak models
            # solely because they have a large context window.
            complexity_norm = complexity / 100.0
            required_bar = 0.40 + 0.45 * complexity_norm
            if task.parent_role in {"ARCHITECT", "REVIEWER", "REPAIR"}:
                required_bar = max(required_bar, 0.65)
            cap_deficit = max(0.0, required_bar - min_cap)

            # Completion probability on first attempt
            p_complete = max(
                0.15,
                min(
                    0.99,
                    profile.historical_success
                    * (1.0 - 0.55 * cap_deficit)
                    * (1.0 - 0.35 * profile.historical_repair_rate),
                ),
            )

            raw_cost = estimate_cost(model, max(500, context_bytes // 4), min(model.output, output_allowance))
            if remaining_budget is not None and (raw_cost is None or raw_cost > remaining_budget):
                continue

            # Expected successful completion cost accounts for repair retries on cheap/weak models
            expected_retries = (1.0 - p_complete) / max(0.15, p_complete)
            if raw_cost is not None:
                expected_cost = raw_cost * (1.0 + 1.35 * expected_retries)
            else:
                expected_cost = None

            latency = (1.0 / max(0.05, profile.response_speed)) * (1.0 + expected_retries)

            # Objective function by mode and optimization policy
            if mode == "FAST":
                objective = latency + 6.0 * cap_deficit + (1.0 - p_complete) * 4.0
            elif mode == "ECO" and not quality_first:
                price_term = expected_cost if expected_cost is not None else (0.02 * (1 + expected_retries))
                objective = price_term * 25.0 + 8.0 * cap_deficit + (1.0 - p_complete) * 3.0
            elif quality_first or mode in {"MAX", "PRECISION"} or complexity >= 65:
                objective = (
                    -cap_match * 12.0
                    - p_complete * 8.0
                    + cap_deficit * 20.0
                    + latency * 0.03
                    + ((expected_cost or 0.0) * 0.5 if not quality_first else 0.0)
                )
            else:
                # Balanced AUTO: minimize expected successful completion cost + quality/risk balance
                price_term = (expected_cost if expected_cost is not None else 0.005 * (6 - model.quality))
                objective = (
                    price_term * 12.0
                    + cap_deficit * 16.0
                    - cap_match * 5.0
                    - p_complete * 4.0
                    + latency * 0.05
                )

            if model.ref in busy:
                objective += 1.5
            objective -= model.preference * 0.5

            reason_parts = [
                f"role={task.parent_role}",
                f"complexity={complexity:.0f}/100",
                f"caps={','.join(req_caps)} ({cap_match:.2f})",
                f"p_ok={p_complete:.0%}",
            ]
            if expected_cost is not None:
                reason_parts.append(f"E[cost]=${expected_cost:.5f}")
            if quality_first:
                reason_parts.append("quality-first")
            if cap_deficit > 0.15:
                reason_parts.append(f"deficit={cap_deficit:.2f}")

            decision = RoutingDecision(
                task_id=task.task_id,
                selected_model=model.ref,
                provider=model.connection,
                tier=model.tier,
                expected_completion_cost=round(expected_cost, 6) if expected_cost is not None else None,
                completion_probability=p_complete,
                capability_match=cap_match,
                explanation=" · ".join(reason_parts),
            )
            scored.append((objective, model, decision))

        scored.sort(key=lambda item: (item[0], item[1].ref))
        if not scored:
            raise ValueError(
                f"No eligible model matches capabilities {req_caps} and limits for {task.task_id}"
            )
        alts = tuple(item[1].ref for item in scored[1:4])
        top_obj, top_model, top_dec = scored[0]
        scored[0] = (
            top_obj,
            top_model,
            RoutingDecision(
                task_id=top_dec.task_id,
                selected_model=top_dec.selected_model,
                provider=top_dec.provider,
                tier=top_dec.tier,
                expected_completion_cost=top_dec.expected_completion_cost,
                completion_probability=top_dec.completion_probability,
                capability_match=top_dec.capability_match,
                explanation=top_dec.explanation,
                alternatives=alts,
            ),
        )
        return scored

    def select_planner(
        self,
        *,
        mode: str = "AUTO",
        allowed_providers: set[str] | None = None,
        quality_first: bool = False,
    ) -> RoutingDecision | None:
        """Select a capable external planner model dynamically without hardcoding model IDs."""
        planner_task = TaskNode(
            task_id="ARCHITECT",
            title="External Architectural Planning",
            objective="Decompose mission into a structured, dependency-aware task graph.",
            parent_role="ARCHITECT",
            required_capabilities=["software_architecture", "general_reasoning", "structured_output"],
            estimated_tokens=3000,
        )
        try:
            ranked = self.rank_for_task(
                planner_task,
                mode=mode,
                allowed_providers=allowed_providers,
                quality_first=quality_first,
            )
            return ranked[0][2]
        except ValueError:
            return None

    def escalation_candidate(
        self,
        task: TaskNode,
        current_model_ref: str,
        *,
        tried_models: set[str],
        allowed_providers: set[str] | None = None,
    ) -> RoutingDecision | None:
        """Find a more capable compatible model when progressive escalation is warranted."""
        current_profile = self.registry.get(current_model_ref)
        current_score = (
            sum(current_profile.score(c) for c in (task.required_capabilities or ["general_reasoning"]))
            / max(1, len(task.required_capabilities or ["general_reasoning"]))
            if current_profile
            else 0.5
        )
        try:
            ranked = self.rank_for_task(
                task,
                mode="PRECISION",
                allowed_providers=allowed_providers,
                quality_first=True,
                excluded_models=tried_models | {current_model_ref},
            )
        except ValueError:
            return None
        for _, _, dec in ranked:
            if dec.capability_match >= current_score:
                return dec
        return ranked[0][2] if ranked else None
