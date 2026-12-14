from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .local_router import project_size, tightly_scoped, work_focus
from .settings import Model


def failure_kind(row):
    if kind := row.get("failure_kind"):
        return kind
    message = row.get("failure", "")
    if "insufficient quota or balance" in message:
        return "quota"
    if "HTTP 429" in message:
        return "rate_limit"
    if any(marker in message for marker in (
        "ReadTimeout", "stopped reporting turn progress", "did not finish the turn",
    )):
        return "stall"
    return ""


class RouteHealth:
    """Shares route cooldowns across workers and restores them on resume."""

    def __init__(self, usage=()):
        self.until = {}
        limits = {}
        for row in usage:
            if row.get("status") != "interrupted" or not row.get("model"):
                continue
            ref = row["model"]
            provider = ref.split("/", 1)[0]
            if scope := row.get("cooldown_scope"):
                self.record(scope, provider, ref, row.get("retry_at") or 0)
                continue
            # The previous release saved errors as text. Repeated legacy 429s
            # get a longer break because the response headers were not saved.
            kind = failure_kind(row)
            if kind == "rate_limit":
                limits[provider] = limits.get(provider, 0) + 1
            seconds = {
                "rate_limit": 900 if limits.get(provider, 0) > 1 else 120,
                "quota": 900,
                "stall": 180,
            }.get(kind)
            if seconds:
                self.record(
                    "model" if kind == "stall" else "provider", provider, ref,
                    row.get("at", 0) + (row.get("elapsed") or 0) + seconds,
                )

    def record(self, scope, provider, ref, until):
        key = (scope, provider if scope == "provider" else ref)
        self.until[key] = max(until, self.until.get(key, 0))

    def delay(self, model):
        until = max(
            self.until.get(("provider", model.connection), 0),
            self.until.get(("model", model.ref), 0),
        )
        return max(0, until - time.time())


@dataclass(frozen=True)
class Assessment:
    category: str
    complex: bool
    sensitive: bool
    size: str = "small"
    focus: str = "general"


def assess(prompt: str):
    sensitive = bool(
        re.search(
            r"\b(security|permission|credential|authentication|privacy|payment)\w*", prompt, re.I
        )
    )
    request = re.search(
        r"\b(build|implement|create|refactor|fix|modify|write|add|repair|update|develop|"
        r"design|redesign|migrate|port|retire|document|review|audit|test)\b",
        prompt,
        re.I,
    )
    question = re.match(
        r"\s*(?:please\s+)?(?:(?:can|could|would) you\s+)?"
        r"(?:what|why|how|explain|summarize|compare|tell me|who|when)\b",
        prompt,
        re.I,
    )
    direct_edit = re.match(
        r"\s*(?:please\s+)?(?:could you\s+|can you\s+)?"
        r"(?:make|change|remove|replace|rename|move|set)\b",
        prompt,
        re.I,
    )
    category = (
        "conversation"
        if question or not (request or direct_edit)
        else "review"
        if request and not direct_edit and request.group().lower() in {"review", "audit"}
        else "development"
    )
    size = project_size(prompt)
    independent = bool(
        re.search(r"\bindependent (?:tasks|modules|deliverables|components)\b", prompt, re.I)
    )
    needs_project = bool(
        re.search(
            r"architect|service|project|repository|refactor|dashboard|tests?|integrat|system|database",
            prompt,
            re.I,
        )
    )
    if category == "development" and (independent or sensitive):
        size = "large"
    elif category == "development" and needs_project and size == "small" and not tightly_scoped(prompt):
        size = "medium"
    return Assessment(
        category,
        category != "conversation" and (sensitive or size != "small"),
        sensitive,
        size,
        work_focus(prompt),
    )


def plan(a, mode, workflow=()):
    if workflow:
        valid = {"ARCHITECT", "BUILDER", "SPECIALIST", "REVIEWER", "VERIFIER"}
        if len(set(workflow)) != len(workflow) or set(workflow) - valid:
            raise ValueError("Workflow needs unique supported roles")
        if a.category == "development" and (
            "BUILDER" not in workflow or workflow[-1] != "VERIFIER"
        ):
            raise ValueError("Development workflows require a builder and final verifier")
        return [(r, list(workflow[i - 1 : i])) for i, r in enumerate(workflow)]
    if a.category == "conversation":
        return [("ASSISTANT", [])]
    if a.category == "review":
        return [("REVIEWER", [])]
    if not a.complex and mode not in {"PRECISION", "MAX"}:
        return [("BUILDER", []), ("VERIFIER", ["BUILDER"])]
    return [
        ("ARCHITECT", []),
        ("BUILDER", ["ARCHITECT"]),
        ("SPECIALIST", ["ARCHITECT"]),
        ("REVIEWER", ["BUILDER", "SPECIALIST"]),
        ("VERIFIER", ["REVIEWER"]),
    ]


def estimate_cost(m: Model, inputs, outputs):
    if m.input_price is None or m.output_price is None:
        return None
    return (m.input_price * inputs + m.output_price * outputs) / 1_000_000


def ranked(
    cfg, role, mode, size, stats, remaining=None, required=(), allowed=None, project="medium",
    focus="general", allowances=None, demand=0, busy=(), quality_first=False,
):
    candidates = []
    strong = role in {"REVIEWER", "REPAIR"} or mode in {"MAX", "PRECISION"}
    providers = cfg.project_providers() if allowed is None else allowed
    prefer = cfg.roles.get(role)
    if prefer and any(m.ref == prefer and m.connection not in providers for m in cfg.models):
        prefer = None
    if mode == "MANUAL" and not prefer:
        raise ValueError(f"Select a model for {role} in MANUAL mode")
    for model in cfg.selectable_models():
        allowance = model.output if allowances is None else allowances.get(model.ref, 0)
        if (
            model.connection not in providers
            or allowance <= 0
            or model.window < size + allowance
            or set(required) - set(model.capabilities)
        ):
            continue
        if prefer and model.ref != prefer:
            continue
        cost = estimate_cost(model, size, allowance)
        if remaining is not None and (cost is None or cost > remaining):
            continue
        info = stats.get(model.ref, {})
        failure = (info.get("failed", 0) + 1) / (info.get("calls", 0) + 5)
        latency = info.get("latency") or model.latency
        price = cost if cost is not None else 1
        quality = model.quality
        if mode == "FAST":
            score = latency * (1 + failure) + failure * 5
        elif mode == "ECO":
            score = price * (1 + 2 * failure) + (max(0, 3 - quality) * 0.005 if strong else 0)
        elif strong:
            score = -quality + failure + 0.01 * latency + price * 0.1
        else:
            score = price * (1 + failure) * 8 + latency * 0.05 + failure * 2
        tier_penalty = 0
        if quality_first and mode == "AUTO":
            score = -quality * 10 + failure * 4 + latency * 0.01
        if mode == "AUTO" and model.tier != "standard":
            tiers = (
                ("advanced", "balanced", "fast")
                if strong
                else (
                    ("fast", "balanced", "advanced")
                    if project == "small" and role == "ASSISTANT"
                    else ("balanced", "fast", "advanced")
                )
            )
            tier_penalty = tiers.index(model.tier) * 4
        selected = not strong and model.ref == cfg.base_model and mode in {"AUTO", "ECO", "FAST"}
        if mode == "AUTO" and focus in {"documentation", "support", "redesign"}:
            selected = False
        if mode == "AUTO":
            samples, rejected = info.get("roles", {}).get(role, (0, 0))
            # Shrink sparse feedback toward the tier prior; repeated invalid proposals can move a route.
            tier_penalty += 12 * rejected / (samples + 4)
            if focus != "general" and (info.get("calls", 0) < 2 or failure < 0.5):
                target = preferred_tier(role, project, focus)
                if target and model.tier == target and not quality_first:
                    tier_penalty -= 10
                if role == "BUILDER" and focus == "support" and model.id.startswith("gemini-4-carbon"):
                    tier_penalty -= 13
            if demand:
                tier_penalty += 10 * max(0, 1 - allowance / demand)
            if model.ref in busy:
                tier_penalty += 2
        candidates.append(
            (score + tier_penalty - model.preference - 100 * selected, model.ref, model)
        )
    if not candidates:
        raise ValueError(f"No approved model fits {role}, context, capability and budget limits")
    return [m for _, _, m in sorted(candidates, key=lambda x: (x[0], x[1]))]


def preferred_tier(role, project, focus):
    if role in {"REVIEWER", "REPAIR"} or (
        role in {"BUILDER", "ARCHITECT"} and focus == "redesign" and project == "large"
    ):
        return "advanced"
    if role == "ASSISTANT" or (role == "BUILDER" and focus == "documentation"):
        return "fast"
    if role == "ARCHITECT" or (role == "BUILDER" and focus == "foundation"):
        return "balanced"
    if role == "BUILDER" and focus == "support":
        return "fast"
    return ""
