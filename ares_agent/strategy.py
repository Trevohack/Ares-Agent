"""Compare complete candidate workflows, including extra context and retry exposure."""

import re
from dataclasses import dataclass

from .routing import estimate_cost, plan, ranked


@dataclass
class Forecast:
    calls: int
    tokens: int
    seconds: float
    dollars: float | None
    score: float
    label: str


def web_workflow(cfg, assessment, prompt):
    return (
        cfg.mode in {"AUTO", "ECO", "FAST"}
        and not cfg.workflow
        and assessment.category == "development"
        and assessment.size == "large"
        and not assessment.sensitive
        and bool(re.search(r"\b(npm|vite|react|svelte|vue|next\.js)\b", prompt, re.I))
    )


def ready_brief(cfg, assessment, prompt):
    if cfg.workflow or cfg.only_model or assessment.category != "development":
        return False
    if re.search(r"\b(?:skip (?:the )?(?:architect|planning)|start (?:implementing|building) directly)\b", prompt, re.I):
        return True
    if re.search(r"(?im)^\s*(?:[-*]\s*)?Files:\s*\S.*$", prompt):
        return True
    return assessment.size != "small" and len(prompt.split()) >= 75 and (
        len(re.findall(r"(?m)^\s*(?:#{1,4} |[-*] |\d+[.)] )\S", prompt)) >= 3
        or sum(bool(re.search(pattern, prompt, re.I)) for pattern in (
            r"\b(?:responsive|mobile|breakpoint|layout|typography|palette|motion)\b",
            r"\b(?:component|route|endpoint|homepage|section|page|interface)s?\b",
            r"\b(?:use|include|must|acceptance|verify|require)\b",
        )) == 3
    )


def choose(cfg, assessment, prompt, stats):
    if cfg.only_model:
        if assessment.category == "development":
            return [
                ("BUILDER", []),
                ("VERIFIER", ["BUILDER"]),
            ], "One model with local verification."
        role = "REVIEWER" if assessment.category == "review" else "ASSISTANT"
        return [(role, [])], "One model."
    default = plan(assessment, cfg.mode, cfg.workflow)
    if ready_brief(cfg, assessment, prompt):
        return [("BUILDER", []), ("REVIEWER", ["BUILDER"]), ("VERIFIER", ["REVIEWER"])], (
            "Use the supplied brief directly, then review and verify the implementation."
        )
    if web_workflow(cfg, assessment, prompt):
        return [
            ("ARCHITECT", []),
            ("BUILDER", ["ARCHITECT"]),
            ("REVIEWER", ["BUILDER"]),
            ("VERIFIER", ["REVIEWER"]),
        ], "Plan the web app, build in cohesive work items, then review the integrated app."
    if (
        assessment.category == "development"
        and cfg.mode == "AUTO"
        and not cfg.workflow
        and len(default) == 2
        and any("roles" in s for s in stats.values())
    ):
        try:
            routes = ranked(
                cfg,
                "BUILDER",
                cfg.mode,
                len(prompt.encode()) + 500,
                stats,
                cfg.budget,
                project=assessment.size,
                focus=assessment.focus,
            )
        except ValueError:
            return default, "Direct build and verification. Check provider admission at execution."
        history = stats.get(routes[0].ref, {}).get("roles", {}).get("BUILDER", (0, 0))
        samples, rejected = history
        if samples >= 4 and rejected / samples >= 0.35:
            return [("BUILDER", []), ("REVIEWER", ["BUILDER"]), ("VERIFIER", ["REVIEWER"])], (
                f"Independent review added after {rejected} of {samples} recorded builder proposals needed repair."
            )
    if assessment.category != "development" or not assessment.complex or cfg.workflow:
        return default, "Explicit or direct task graph."
    if cfg.mode in {"AUTO", "ECO", "FAST"} and assessment.size == "medium":
        return [("BUILDER", []), ("REVIEWER", ["BUILDER"]), ("VERIFIER", ["REVIEWER"])], (
            "Build, independent review and verification. The scope fits a single builder."
        )
    candidates = [("contract, parallel build and specialist check, review, verify", default)]
    if (
        cfg.mode in {"AUTO", "ECO", "FAST"}
        and not assessment.sensitive
        and assessment.size != "large"
    ):
        candidates.append(
            (
                "build, independent review, verify",
                [("BUILDER", []), ("REVIEWER", ["BUILDER"]), ("VERIFIER", ["REVIEWER"])],
            )
        )
    ranked_plans = []
    for label, graph in candidates:
        costs = []
        lengths = {}
        tokens = 0
        calls = 0
        quality = 0
        for role, deps in graph:
            start = max((lengths[d] for d in deps), default=0.0)
            if role == "VERIFIER":
                lengths[role] = start + 0.1
                continue
            inputs = len(prompt.encode()) + 650 + len(deps) * 320
            try:
                model = ranked(
                    cfg, role, cfg.mode, inputs, stats, cfg.budget,
                    project=assessment.size, focus=assessment.focus,
                )[0]
            except ValueError:
                break
            info = stats.get(model.ref, {})
            risk = (info.get("failed", 0) + 1) / (info.get("calls", 0) + 5)
            multiplier = 1 + risk * cfg.retries
            output = min(model.output, 650 if role != "BUILDER" else 1500)
            lengths[role] = start + (info.get("latency") or model.latency) * multiplier
            cost = estimate_cost(model, inputs, output)
            costs.append(None if cost is None else cost * multiplier)
            tokens += int((inputs + output) * multiplier)
            quality += model.quality
            calls += 1
        else:
            price = None if None in costs else sum(costs)
            latency = max(lengths.values())
            if (
                (cfg.tokens is not None and tokens > cfg.tokens)
                or latency > cfg.seconds
                or cfg.budget is not None
                and (price is None or price > cfg.budget)
            ):
                continue
            if cfg.mode == "ECO":
                score = (price if price is not None else tokens / 100000) + latency / 1e6
            elif cfg.mode == "FAST":
                score = latency
            else:
                score = (
                    -(quality / calls)
                    - (0.8 if len(graph) > 3 else 0)
                    + latency * 0.015
                    + (price or 0) * 3
                )
            forecast = Forecast(calls, tokens, latency, price, score, label)
            ranked_plans.append((score, graph, forecast))
    if not ranked_plans:
        return default, "No complete forecast fit. Actual admission checks apply to each call."
    _, graph, f = min(ranked_plans, key=lambda p: p[0])
    price = "unknown price" if f.dollars is None else f"USD {f.dollars:.5f}"
    return (
        graph,
        f"{f.label}. Forecast: {f.calls} scheduled model calls, {f.tokens} tokens, {f.seconds:.1f}s, {price}. Includes expected retries and handoff context; actual usage is recorded independently.",
    )
