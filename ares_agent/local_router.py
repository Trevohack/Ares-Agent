"""Small text classifiers and usage estimates that run entirely in the local process."""

import json
import re
from collections import Counter
from importlib.resources import files
from math import ceil, log
from pathlib import PurePosixPath
from statistics import median

from .efficiency import words

EXAMPLES = {
    "small": (
        "add a greeting function",
        "rename one variable in this file",
        "fix the error message",
        "change the button color",
        "correct the typo in the README",
        "write a unit test for one function",
        "return the date in ISO format",
        "update the version number",
        "add a simple health endpoint",
        "explain a list comprehension",
        "correct the spelling in a menu label",
        "rename a parameter without changing behavior",
        "add one assertion to an existing test",
        "update one default value",
        "fix a typo in the command help",
        "format a single timestamp",
    ),
    "medium": (
        "build a service with tests and a health endpoint",
        "add pagination to an API with validation and tests",
        "implement an upload form and preview",
        "refactor a module and preserve its interface",
        "build a typed API service",
        "design a dashboard with search",
        "create a CLI with config and tests",
        "add a database query and integration tests",
        "implement concurrent independent modules",
        "review this repository",
        "build a terminal application to browse records and filter results",
        "add an interactive file selector with search and keyboard navigation",
        "implement a paginated endpoint and validate input",
        "create a command line parser with tests for invalid arguments",
        "add CSV import and export to the existing application",
        "build a calculator with history and unit tests",
    ),
    "large": (
        "design a multi-tenant platform with authentication, migrations, billing and audit logs",
        "build a distributed event-driven pipeline spanning services and queues",
        "migrate a monorepo with independent applications and infrastructure",
        "implement a complete system with multiple providers, orchestration and checkpoints",
        "redesign authorization and role boundaries across the stack",
        "integrate several subsystems with forward and backward compatibility",
        "build a production dashboard with roles, live updates, API and persistence",
        "refactor the architecture and introduce a new deployment model",
        "build a modular interactive simulator with several visualizations, data sources and comparison modes",
        "implement a multi-service workflow engine with retries recovery and observability",
        "migrate clients and workers across multiple databases with zero downtime",
        "create a collaborative application with real time synchronization version history and access control",
        "design a multi-package plugin ecosystem spanning runtime storage and user interface",
        "build several independent modules and integrate their public contracts",
    ),
}

TRAINING = json.loads(files("ares_agent").joinpath("router_training.json").read_text(encoding="utf-8"))
_CROSS_CUTTING = re.compile(
    r"\b(?:cross[- ](?:service|platform|package|repository)|multi[- ](?:tenant|service|package)|"
    r"multiple (?:subsystems|services|clients|providers)|independent (?:deliverables|modules|"
    r"applications|tasks)|mixed[- ]version|zero[- ]downtime|backward compatibility|"
    r"orchestration system|distributed|provider failover|monorepo migration|"
    r"across (?:the stack|all clients|desktop|web|mobile|services|subsystems))\b", re.I,
)
_TIGHT_SCOPE = re.compile(
    r"\b(?:single[- ](?:file|script|function)|one (?:line|file|assertion|function|test)|"
    r"(?:fix|correct|repair) (?:(?:a|the|one) )?typo)\b", re.I,
)
_NARROW_EDIT = re.compile(
    r"^\s*(?:please\s+)?(?:fix|correct|repair) (?:(?:a|the|one) )?typo\b", re.I
)
_SYSTEMS = re.compile(r"\b(?:api|desktop|mobile|web|sdk|workers?|queue|database|cli)\b", re.I)
_CROSS_ACTION = re.compile(r"\b(?:migrate|redesign|sync|roll out|share|move)\b", re.I)
_CROSS_LINK = re.compile(r"\b(?:across|together|without downtime|mixed[- ]version)\b", re.I)
_CONCERNS = re.compile(
    r"\b(?:version history|synchronization|authentication|access control|migrations?|"
    r"persistence|billing|offline|compatibility|deployment|recovery|observability)\b", re.I,
)
_DOC_PATH = re.compile(r"(?:^|/)(?:docs?|documentation)/|\.(?:md|mdx|rst|adoc)(?:$)", re.I)
_SUPPORT_PATH = re.compile(
    r"(?:^|/)(?:tests?|fixtures?|examples?|scripts|mocks)(?:/|$)|"
    r"(?:^|/)test_[^/]+$|\.(?:test|spec)\.[^/]+$", re.I,
)


def features(text):
    unigrams = words(text)
    ordered = [w for w in re.findall(r"[a-z0-9]+", text.casefold()) if w in unigrams]
    return unigrams | {f"{left} {right}" for left, right in zip(ordered, ordered[1:])}


def fit(examples) -> tuple[dict[str, Counter[str]], dict[str, int], set[str]]:
    counts = {
        tier: Counter(term for sample in samples for term in features(sample))
        for tier, samples in examples.items()
    }
    return (
        counts,
        {tier: sum(terms.values()) for tier, terms in counts.items()},
        set().union(*counts.values()),
    )


def grouped(rows, label, seed=None):
    examples = {key: list(values) for key, values in (seed or {}).items()}
    for row in rows:
        examples.setdefault(row[label], []).append(row["text"])
    return examples


_SCOPE = fit(grouped(TRAINING["cases"], "size", EXAMPLES))
_FOCUS = fit(grouped(TRAINING["cases"], "focus"))


def classify(text, fitted, fallback):
    counts, totals, vocabulary = fitted
    observed = sorted(features(text) & vocabulary)
    if not observed:
        return fallback
    return max(counts, key=lambda label: sum(
        log((counts[label][word] + 1) / (totals[label] + len(vocabulary)))
        for word in observed
    ))


def prose_only(text):
    text = re.sub(r"```[\s\S]*?(?:```|$)", " ", text)
    return "\n".join(dict.fromkeys(text.splitlines()))


def tightly_scoped(text):
    return bool(
        _NARROW_EDIT.search(text) and not re.search(r"\btypo\s+across\b", text, re.I)
        or _TIGHT_SCOPE.search(text) and not _CROSS_CUTTING.search(text)
    )


def project_size(prompt: str) -> str:
    prose = prose_only(prompt)
    terms = len(prose.split())
    if tightly_scoped(prose):
        return "small"
    systems = {match.group().casefold() for match in _SYSTEMS.finditer(prose)}
    if len(systems) >= 2 and _CROSS_ACTION.search(prose) and _CROSS_LINK.search(prose):
        return "large"
    result = classify(prose, _SCOPE, "medium" if terms >= 24 else "small")
    cross_cutting = bool(_CROSS_CUTTING.search(prose))
    if result == "large" and terms < 24 and not cross_cutting and len({
        match.group().casefold() for match in _CONCERNS.finditer(prose)
    }) < 2:
        return "medium"
    if cross_cutting and result == "small":
        return "medium"
    if result == "small" and (
        terms >= 125
        or re.match(r"\s*(?:please\s+)?refactor\b", prose, re.I)
        or (prose.count(",") >= 2 and re.search(r"\b(?:game|tool|interface|dashboard)\b", prose, re.I))
    ):
        return "medium"
    return result


def work_focus(prompt, paths=()):
    """An owned file boundary is stronger evidence than the work-item title."""
    if paths:
        if all(_DOC_PATH.search(path) for path in paths):
            return "documentation"
        if all(_DOC_PATH.search(path) or _SUPPORT_PATH.search(path) for path in paths):
            return "support"
        return "foundation"
    text = prose_only(prompt)
    if re.match(r"\s*(?:please\s+)?(?:docs? only|document|rewrite the (?:docs|readme))\b", text, re.I):
        return "documentation"
    lead = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text[:500])
    if re.search(
        r"\b(?:build|implement|create|develop)\s+[^.!?\n]{0,150}"
        r"\b(?:website|web (?:site|app)|application|frontend|service)\b",
        lead, re.I,
    ):
        return "foundation"
    focus = classify(text, _FOCUS, "general")
    if focus == "support":
        change = re.match(r"\s*(?:please\s+)?(?:implement|build|create|add)\s+(.+)", text, re.I)
        if change and not re.match(
            r"(?:(?:a|an|the|one|new) )?"
            r"(?:(?:unit|integration|regression|acceptance|end.to.end|test) )?"
            r"(?:tests?|fixtures?|mocks?|examples?|harness|fake)\b",
            change[1], re.I,
        ) and not re.search(
            r"\b(?:tests only|fixtures only|no (?:source|production) changes)\b", text, re.I,
        ):
            return "foundation"
    return focus


def family(role):
    prefix = role.split("-", 1)[0]
    return {"BUILD": "BUILDER", "CHECK": "REVIEWER"}.get(prefix, prefix)


def output_step(tokens):
    return 256 * ceil(tokens / 256)


def file_weight(path):
    name = PurePosixPath(path)
    if name.name in {"package.json", "tsconfig.json"} or name.suffix in {".json", ".toml", ".yaml", ".yml"}:
        return 400
    if name.suffix in {".md", ".txt", ".svg"}:
        return 650
    if name.suffix in {".wgsl", ".glsl"} or any(
        part in {"shaders", "scenes", "webgl"} for part in name.parts
    ):
        return 1800
    return 1050


def larger_output(allowance, output, reasoning, forecast):
    # A truncated response is a lower bound. Allow for the observed reasoning
    # again, while leaving headroom for the visible deliverable to finish.
    return output_step(max(allowance * 1.5, output * 1.25, forecast + reasoning))


class LocalUsageModel:
    """Empirical role/model estimates fitted from reported, successful local turns."""

    def __init__(self, samples=()):
        self.samples = tuple(
            row for row in samples if row.get("reported") and row.get("status") == "ok"
        )

    def predict(self, role, model, size, recent=()):
        role = family(role)
        # Cold-start priors disappear as measured observations accumulate.
        prior_out = {
            "ASSISTANT": 400,
            "SPECIALIST": 600,
            "ARCHITECT": 1100,
            "BUILDER": 1800,
            "REPAIR": 1900,
            "REVIEWER": 700,
        }.get(role, 800)
        scale = {"small": 0.75, "medium": 1.0, "large": 1.6}[size]
        prior_in = int((2400 if role in {"REVIEWER", "REPAIR"} else 1600) * scale)
        prior_out = int(prior_out * scale)
        rows = [
            r
            for r in (*self.samples, *recent)
            if family(r["role"]) == role and r.get("reported") and r.get("status") == "ok"
        ]
        matched = [r for r in rows if r["model"] == model]
        rows = (matched or rows)[-32:]
        inputs = [prior_in, *(r["input"] for r in rows)]
        outputs = sorted([prior_out, *(r["output"] for r in rows)])
        return int(median(inputs)), outputs[(3 * len(outputs) - 1) // 4]

    def output_target(self, role, model, size, recent, *, brief_tokens=0, work=(), planning=False):
        _, predicted = self.predict(role, model, size, recent)
        role = family(role)
        if planning:
            return output_step(1800 + min(1800, brief_tokens // 2))
        if role not in {"BUILDER", "REPAIR"}:
            floor = 512 if role == "ASSISTANT" else 768
            return output_step(max(floor, predicted * 1.4 + min(2500, brief_tokens // 5)))
        if not work:
            return output_step(max(1536, predicted * 1.45 + min(6000, brief_tokens * 0.8)))
        samples = [
            row for row in (*self.samples, *recent)
            if row.get("reported") and row.get("accepted")
            and row["model"] == model and row.get("file_weight", 0) > 0
        ][-16:]
        rates = sorted([1.0, 1.0, *(
            (row["output"] - row.get("reasoning", 0)) / row["file_weight"]
            for row in samples
        )])
        rate = max(0.5, rates[(3 * len(rates) - 1) // 4])
        reasoning = max(768, median([768, *(row.get("reasoning", 0) for row in samples)]))
        return output_step(256 + reasoning + 1.25 * rate * sum(work))

    def remaining(self, state, size):
        estimate = 0
        for role, task in state["tasks"].items():
            if role == "VERIFIER" or task["state"] == "complete" or task.get("aggregate") or task.get("local_check"):
                continue
            model = task.get("model")
            inputs, output = self.predict(role, model, size, state["usage"])
            paths = task.get("missing_paths", task.get("paths", ()))
            if paths or task.get("can_split"):
                output = self.output_target(
                    role, model, size, state["usage"], work=[file_weight(path) for path in paths],
                    planning=bool(task.get("can_split")),
                )
            estimate += inputs + output
        return estimate
