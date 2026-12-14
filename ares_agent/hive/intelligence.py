"""Ares Local Intelligence: mission analysis, confidence scoring, task decomposition & DAG validation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from ..context import inventory
from ..local_router import work_focus
from ..routing import Assessment, assess
from ..security import WorkspaceIssue, path_for
from .complexity import ComplexityAssessment, ComplexityScorer

LANGUAGE_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"\b(?:python|pytest|fastapi|django|flask|pydantic)\b|\.py\b", re.I),
    "typescript": re.compile(r"\b(?:typescript|tsx)\b|\.tsx?\b", re.I),
    "javascript": re.compile(r"\b(?:javascript|node(?:\.js)?|mjs|cjs)\b|\.jsx?\b", re.I),
    "html_css": re.compile(r"\b(?:html|css|scss|tailwind|responsive|website|web app|frontend)\b|\.(?:html|css)\b", re.I),
    "glsl_wgsl": re.compile(r"\b(?:shader|glsl|wgsl|webgl|webgpu)\b|\.(?:glsl|wgsl|vert|frag)\b", re.I),
    "sql": re.compile(r"\b(?:sql|sqlite|postgres|postgresql|prisma|migration)\b|\.sql\b", re.I),
    "rust": re.compile(r"\b(?:rust|cargo)\b|\.rs\b", re.I),
    "go": re.compile(r"\b(?:golang)\b|\.go\b", re.I),
}

FRAMEWORK_PATTERNS: dict[str, re.Pattern[str]] = {
    "threejs": re.compile(r"\b(?:three\.?js|3d|webgl|webgpu|liquid distortion|shader)\b", re.I),
    "react": re.compile(r"\breact\b", re.I),
    "vite": re.compile(r"\bvite\b", re.I),
    "nextjs": re.compile(r"\bnext\.?js\b", re.I),
    "svelte": re.compile(r"\bsvelte\b", re.I),
    "vue": re.compile(r"\bvue\b", re.I),
    "fastapi": re.compile(r"\bfastapi\b", re.I),
    "textual": re.compile(r"\btextual\b", re.I),
    "pytest": re.compile(r"\bpytest\b", re.I),
}


@dataclass
class TaskNode:
    task_id: str
    title: str
    objective: str
    parent_role: str  # ARCHITECT, BUILDER, SPECIALIST, REVIEWER, VERIFIER, REPAIR, ASSISTANT
    parent_requirement_ids: list[str] = field(default_factory=list)
    expected_deliverables: list[str] = field(default_factory=list)
    required_capabilities: list[str] = field(default_factory=list)
    complexity: ComplexityAssessment | None = None
    dependency_ids: list[str] = field(default_factory=list)
    owned_file_paths: list[str] = field(default_factory=list)
    required_input_artifacts: list[str] = field(default_factory=list)
    expected_output_artifacts: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    verification_strategy: str = "static"
    estimated_tokens: int = 2000
    estimated_seconds: float = 15.0
    risk_classification: str = "low"  # low, medium, high, critical
    priority: int = 50
    review_focus: str = ""
    can_split: bool = False
    local_check: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "objective": self.objective,
            "parent_role": self.parent_role,
            "parent_requirement_ids": list(self.parent_requirement_ids),
            "expected_deliverables": list(self.expected_deliverables),
            "required_capabilities": list(self.required_capabilities),
            "complexity_score": round(self.complexity.score, 2) if self.complexity else 30.0,
            "complexity_band": self.complexity.band if self.complexity else "basic",
            "dependency_ids": list(self.dependency_ids),
            "owned_file_paths": list(self.owned_file_paths),
            "required_input_artifacts": list(self.required_input_artifacts),
            "expected_output_artifacts": list(self.expected_output_artifacts),
            "acceptance_criteria": list(self.acceptance_criteria),
            "verification_strategy": self.verification_strategy,
            "estimated_tokens": self.estimated_tokens,
            "estimated_seconds": self.estimated_seconds,
            "risk_classification": self.risk_classification,
            "priority": self.priority,
            "review_focus": self.review_focus,
            "can_split": self.can_split,
            "local_check": self.local_check,
        }


@dataclass
class TaskGraph:
    nodes: dict[str, TaskNode]
    rationale: str = ""
    decomposed_by: str = "local"  # local | external | brief | workflow
    estimated_parallel_speedup: float = 1.0

    def validate(self, root: Path | None = None, *, check_ownership: bool = True) -> None:
        if not self.nodes:
            raise ValueError("Task graph cannot be empty")
        for tid, node in self.nodes.items():
            if tid != node.task_id:
                raise ValueError(f"Mismatched task_id {tid} vs {node.task_id}")
            missing = set(node.dependency_ids) - set(self.nodes)
            if missing:
                raise ValueError(f"{tid} references missing dependencies: {', '.join(sorted(missing))}")
            if tid in node.dependency_ids:
                raise ValueError(f"{tid} cannot depend on itself")
        try:
            order = tuple(
                TopologicalSorter({tid: n.dependency_ids for tid, n in self.nodes.items()}).static_order()
            )
        except CycleError:
            raise ValueError("Task dependency graph contains a cycle") from None

        if check_ownership:
            owners: dict[str, str] = {}
            for tid in order:
                node = self.nodes[tid]
                if node.parent_role not in {"BUILDER", "SPECIALIST"}:
                    continue
                for rel in node.owned_file_paths:
                    norm = rel.replace("\\", "/").removeprefix("./")
                    if root is not None:
                        path_for(root, norm)
                    prev = owners.get(norm.casefold())
                    if prev and prev != tid:
                        raise WorkspaceIssue(norm, f"Conflicting file ownership between {prev} and {tid}")
                    owners[norm.casefold()] = tid

    def topological_order(self) -> list[str]:
        return list(
            TopologicalSorter({tid: n.dependency_ids for tid, n in self.nodes.items()}).static_order()
        )

    def to_legacy_plan(self) -> tuple[list[tuple[str, list[str]]], dict[str, dict[str, Any]]]:
        plan: list[tuple[str, list[str]]] = []
        assignments: dict[str, dict[str, Any]] = {}
        for tid in self.topological_order():
            node = self.nodes[tid]
            plan.append((tid, list(node.dependency_ids)))
            meta: dict[str, Any] = {
                "assignment": node.objective or node.title,
                "paths": list(node.owned_file_paths),
                "hive_task": node.to_dict(),
            }
            if node.can_split:
                meta["can_split"] = True
            if node.local_check:
                meta["local_check"] = True
            assignments[tid] = meta
        return plan, assignments


@dataclass(frozen=True)
class MissionAssessment:
    base: Assessment
    user_intent: str
    requirement_ids: list[str]
    requirement_count: int
    complexity: ComplexityAssessment
    repo_files: tuple[str, ...]
    repo_languages: tuple[str, ...]
    required_languages: tuple[str, ...]
    required_frameworks: tuple[str, ...]
    visual_design_required: bool
    security_sensitive: bool
    multimodal_required: bool
    image_generation_required: bool
    shader_or_3d_required: bool
    verification_requirements: tuple[str, ...]
    parallel_opportunities: int
    confidence: float
    escalate_planning: bool
    escalation_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.user_intent,
            "category": self.base.category,
            "size": self.base.size,
            "focus": self.base.focus,
            "requirement_count": self.requirement_count,
            "complexity": self.complexity.to_dict(),
            "repo_file_count": len(self.repo_files),
            "required_languages": list(self.required_languages),
            "required_frameworks": list(self.required_frameworks),
            "visual_design_required": self.visual_design_required,
            "security_sensitive": self.security_sensitive,
            "multimodal_required": self.multimodal_required,
            "image_generation_required": self.image_generation_required,
            "shader_or_3d_required": self.shader_or_3d_required,
            "verification_requirements": list(self.verification_requirements),
            "parallel_opportunities": self.parallel_opportunities,
            "confidence": round(self.confidence, 3),
            "escalate_planning": self.escalate_planning,
            "escalation_reason": self.escalation_reason,
        }


def inspect_repository(root: Path | None) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Inspect existing workspace structure quickly and safely."""
    if root is None or not root.exists():
        return (), (), ()
    files = tuple(inventory(root)[:300])
    langs: set[str] = set()
    frameworks: set[str] = set()
    ext_map = {
        ".py": "python",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".mjs": "javascript",
        ".html": "html_css",
        ".css": "html_css",
        ".glsl": "glsl_wgsl",
        ".wgsl": "glsl_wgsl",
        ".sql": "sql",
        ".rs": "rust",
        ".go": "go",
    }
    for f in files:
        suf = Path(f).suffix.lower()
        if suf in ext_map:
            langs.add(ext_map[suf])
    try:
        pkg = json.loads(path_for(root, "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        pkg = None
    if isinstance(pkg, dict):
        deps = set()
        for group in ("dependencies", "devDependencies"):
            if isinstance(entries := pkg.get(group), dict):
                deps.update(entries)
        for fw in ("three", "react", "vite", "next", "svelte", "vue"):
            if any(fw in d.lower() for d in deps):
                frameworks.add("threejs" if fw == "three" else ("nextjs" if fw == "next" else fw))
    if (root / "pyproject.toml").is_file():
        langs.add("python")
    return files, tuple(sorted(langs)), tuple(sorted(frameworks))


def should_split_benefit(
    task_count: int,
    estimated_work_tokens: int,
    *,
    overhead_per_worker_tokens: int = 900,
    coordination_penalty: float = 0.15,
) -> bool:
    """Return True only when splitting yields net latency or quality benefit after handoff overhead."""
    if task_count <= 1:
        return False
    # If total work is small enough that handoff + integration overhead exceeds work, keep together.
    total_overhead = (task_count - 1) * overhead_per_worker_tokens
    if estimated_work_tokens < total_overhead * (1.0 + coordination_penalty):
        return False
    return True


class LocalIntelligence:
    """Central local analysis and task decomposition engine."""

    def __init__(self, weights: dict[str, float] | None = None):
        self.scorer = ComplexityScorer(weights)

    def analyze(self, prompt: str, root: Path | None = None, *, conversation: bool = False) -> MissionAssessment:
        base = assess(prompt)
        if conversation:
            base = Assessment("conversation", False, False, "small", base.focus)

        lines = [line.strip() for line in prompt.splitlines() if line.strip()]
        req_ids = [f"REQ-{i:03d}" for i in range(1, max(1, len(lines)) + 1)]
        req_count = len(lines)

        repo_files, repo_langs, repo_frameworks = inspect_repository(root)
        req_langs = tuple(
            sorted({lang for lang, pat in LANGUAGE_PATTERNS.items() if pat.search(prompt)} | set(repo_langs))
        )
        req_fws = tuple(
            sorted({fw for fw, pat in FRAMEWORK_PATTERNS.items() if pat.search(prompt)} | set(repo_frameworks))
        )

        visual_design = bool(
            re.search(
                r"\b(?:website|web app|ui|ux|responsive|css|design|typography|palette|parallax|3d|animation|transition|visual)\b",
                prompt,
                re.I,
            )
        )
        shader_or_3d = bool(
            re.search(
                r"\b(?:3d|webgl|webgpu|three\.?js|shader|glsl|wgsl|liquid distortion|raymarch|particle system)\b",
                prompt,
                re.I,
            )
        )
        image_gen = bool(
            re.search(
                r"\b(?:generated graphics|generate (?:images?|art|assets|textures|icons)|custom artwork|illustrations?)\b",
                prompt,
                re.I,
            )
        )
        multimodal = image_gen or shader_or_3d or bool(
            re.search(r"@\"?[^\s\"']+\.(?:png|jpg|jpeg|webp|gif)\b", prompt, re.I)
        )

        req_caps: list[str] = []
        if base.category == "development":
            req_caps.append("code_generation")
        if visual_design:
            req_caps.extend(["frontend_development", "creative_design"])
        if shader_or_3d:
            req_caps.extend(["webgl_shaders", "advanced_animation"])
        if image_gen:
            req_caps.append("image_generation")
        if base.sensitive or re.search(
            r"\b(?:secur(?:e|ity)|auth(?:entication|orization)?|oauth|jwt|rbac|encrypt|credential|secret|permission|payment|billing|audit|xss|csrf)\b",
            prompt,
            re.I,
        ):
            req_caps.append("security")
            security_sensitive = True
        else:
            security_sensitive = False

        complexity = self.scorer.score(
            prompt,
            repo_file_count=len(repo_files),
            requirement_count=req_count,
            required_capabilities=req_caps,
            has_images=multimodal,
        )

        verification_reqs: list[str] = ["syntax"]
        if "python" in req_langs:
            verification_reqs.append("python_imports_and_tests")
        if visual_design:
            verification_reqs.extend(["html_accessibility", "visual_review", "responsive_layout"])
        if shader_or_3d:
            verification_reqs.append("performance_and_rendering")
        if base.sensitive:
            verification_reqs.append("security_review")

        # Identify explicit sections or independent deliverables
        explicit_sections = len(re.findall(r"(?m)^\s*#{1,4}\s+\S", prompt))
        clauses = len(
            re.findall(r"\b(?:and|plus|with|including)\b|,", prompt, re.I)
        )
        parallel_opps = max(1, explicit_sections) if explicit_sections >= 2 else (
            3 if (shader_or_3d and visual_design) else (2 if complexity.score >= 55 or clauses >= 4 else 1)
        )

        # Confidence estimation
        confidence = 0.88
        escalation_reason = ""
        if base.category == "conversation":
            confidence = 0.96
        elif explicit_sections >= 2 and re.search(r"(?im)^\s*(?:[-*]\s*)?Files:\s*\S", prompt):
            confidence = 0.95
        elif complexity.score >= 58 or (shader_or_3d and visual_design) or (image_gen and visual_design):
            confidence = 0.45
            escalation_reason = (
                f"High complexity ({complexity.score:.0f}/100, {complexity.band}); "
                "external planning model recommended for architecture and file contracts."
            )
        elif base.size == "large" and not re.search(r"\b(?:single[- ]file|one file)\b", prompt, re.I):
            confidence = 0.52
            escalation_reason = "Large multi-component scope benefits from external architectural decomposition."
        elif complexity.dimensions.get("uncertainty", 0.0) >= 60 and len(prompt.split()) >= 18:
            confidence = 0.55
            escalation_reason = "High specification uncertainty; external planner can formalize interfaces."

        if re.search(r"\bskip (?:the )?(?:architect|planning)\b", prompt, re.I):
            escalate = False
            confidence = max(confidence, 0.78)
            escalation_reason = ""
        else:
            escalate = base.category == "development" and confidence < 0.65

        intent = (
            "conversation" if base.category == "conversation"
            else "code_review" if base.category == "review"
            else "feature_or_system_build"
        )

        return MissionAssessment(
            base=base,
            user_intent=intent,
            requirement_ids=req_ids,
            requirement_count=req_count,
            complexity=complexity,
            repo_files=repo_files,
            repo_languages=repo_langs,
            required_languages=req_langs,
            required_frameworks=req_fws,
            visual_design_required=visual_design,
            security_sensitive=security_sensitive,
            multimodal_required=multimodal,
            image_generation_required=image_gen,
            shader_or_3d_required=shader_or_3d,
            verification_requirements=tuple(dict.fromkeys(verification_reqs)),
            parallel_opportunities=parallel_opps,
            confidence=confidence,
            escalate_planning=escalate,
            escalation_reason=escalation_reason,
        )

    def decompose_local(
        self,
        prompt: str,
        assessment: MissionAssessment,
        *,
        mode: str = "AUTO",
        only_model: str = "",
        workflow: tuple[str, ...] | list[str] = (),
        brief_items: list[dict[str, Any]] | None = None,
        root: Path | None = None,
    ) -> TaskGraph:
        """Build a validated TaskGraph locally, avoiding fragmentation when overhead outweighs speedup."""
        req_ids = assessment.requirement_ids
        score = assessment.complexity.score

        if assessment.base.category == "conversation":
            node = TaskNode(
                task_id="ASSISTANT",
                title="Direct Response",
                objective=prompt[:600],
                parent_role="ASSISTANT",
                parent_requirement_ids=req_ids,
                required_capabilities=["general_reasoning"],
                complexity=assessment.complexity,
                estimated_tokens=800,
                risk_classification="low",
            )
            return TaskGraph({"ASSISTANT": node}, rationale="Conversational query.", decomposed_by="local")

        if assessment.base.category == "review":
            node = TaskNode(
                task_id="REVIEWER",
                title="Repository / Code Review",
                objective=prompt[:600],
                parent_role="REVIEWER",
                parent_requirement_ids=req_ids,
                required_capabilities=["debugging", "general_reasoning"],
                complexity=assessment.complexity,
                review_focus="comprehensive",
                estimated_tokens=3000,
                risk_classification="medium" if assessment.security_sensitive else "low",
            )
            return TaskGraph({"REVIEWER": node}, rationale="Direct review mission.", decomposed_by="local")

        if only_model:
            nodes = {
                "BUILDER": TaskNode(
                    task_id="BUILDER",
                    title="Single-Model Implementation",
                    objective=prompt[:800],
                    parent_role="BUILDER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=["code_generation"],
                    complexity=assessment.complexity,
                    estimated_tokens=4000,
                ),
                "VERIFIER": TaskNode(
                    task_id="VERIFIER",
                    title="Deterministic Verification",
                    objective="Run syntax, import, and configured runtime verification checks.",
                    parent_role="VERIFIER",
                    parent_requirement_ids=req_ids,
                    dependency_ids=["BUILDER"],
                    verification_strategy="runtime_if_configured",
                    local_check=True,
                ),
            }
            return TaskGraph(nodes, rationale="Single-model execution with local verification.", decomposed_by="local")

        if workflow:
            nodes = {}
            for i, role in enumerate(workflow):
                deps = [workflow[i - 1]] if i > 0 else []
                caps = {
                    "ARCHITECT": ["software_architecture", "general_reasoning"],
                    "BUILDER": ["code_generation"],
                    "SPECIALIST": ["general_reasoning", "creative_design" if assessment.visual_design_required else "debugging"],
                    "REVIEWER": ["debugging", "general_reasoning"],
                    "VERIFIER": [],
                }.get(role, ["general_reasoning"])
                nodes[role] = TaskNode(
                    task_id=role,
                    title=f"{role.title()} Stage",
                    objective=f"Execute {role.lower()} responsibilities for the mission.",
                    parent_role=role,
                    parent_requirement_ids=req_ids,
                    required_capabilities=caps,
                    complexity=assessment.complexity,
                    dependency_ids=deps,
                    local_check=(role == "VERIFIER"),
                )
            return TaskGraph(nodes, rationale="User-configured workflow.", decomposed_by="workflow")

        # Explicit disjoint file sections from the brief
        if brief_items:
            nodes = {}
            claimed: dict[str, str] = {}
            check_ids: list[str] = []
            for i, item in enumerate(brief_items, 1):
                bid, cid = f"BUILD-{i}", f"CHECK-{i}"
                paths = [p.replace("\\", "/").removeprefix("./") for p in item["paths"]]
                for p in paths:
                    claimed[p.casefold()] = cid
                sub_comp = self.scorer.score(
                    item.get("title", "") + "\n" + "\n".join(paths),
                    file_count=len(paths),
                    owned_paths=paths,
                )
                caps = _capabilities_for_paths(paths, item.get("title", ""), assessment)
                nodes[bid] = TaskNode(
                    task_id=bid,
                    title=item.get("title", f"Module Group {i}")[:120],
                    objective=item.get("title", "")[:600],
                    parent_role="BUILDER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=caps,
                    complexity=sub_comp,
                    owned_file_paths=paths,
                    acceptance_criteria=[f"Implement {', '.join(paths)} cleanly."],
                    estimated_tokens=max(1800, len(paths) * 1400),
                    risk_classification="high" if sub_comp.score >= 65 else "medium",
                )
                nodes[cid] = TaskNode(
                    task_id=cid,
                    title=f"Static Check {i}",
                    objective=f"Verify syntax and structure for {', '.join(paths)}",
                    parent_role="VERIFIER",
                    dependency_ids=[bid],
                    owned_file_paths=paths,
                    local_check=True,
                )
                check_ids.append(cid)
            for i, item in enumerate(brief_items, 1):
                bid = f"BUILD-{i}"
                for need in item.get("needs", []):
                    norm = need.replace("\\", "/").removeprefix("./").casefold()
                    if norm in claimed and claimed[norm] not in nodes[bid].dependency_ids:
                        nodes[bid].dependency_ids.append(claimed[norm])
            nodes["REVIEWER"] = TaskNode(
                task_id="REVIEWER",
                title="Integrated Quality & Contract Review",
                objective="Review integrated changes against all requirements and contracts.",
                parent_role="REVIEWER",
                parent_requirement_ids=req_ids,
                required_capabilities=_review_capabilities(assessment),
                complexity=assessment.complexity,
                dependency_ids=check_ids,
                review_focus="integration",
            )
            nodes["VERIFIER"] = TaskNode(
                task_id="VERIFIER",
                title="Final Integrated Verification",
                objective="Run integrated deterministic and runtime verification.",
                parent_role="VERIFIER",
                parent_requirement_ids=req_ids,
                dependency_ids=["REVIEWER"],
                local_check=True,
                verification_strategy="runtime_if_configured",
            )
            graph = TaskGraph(
                nodes,
                rationale="Decomposed explicit brief sections into parallel file-owned workers.",
                decomposed_by="brief",
                estimated_parallel_speedup=min(len(brief_items), 3) * 0.75,
            )
            graph.validate(root)
            return graph

        # Simple, small, low-complexity tasks: avoid unnecessary team fragmentation
        if not assessment.base.complex and mode not in {"PRECISION", "MAX"} and score < 42:
            nodes = {
                "BUILDER": TaskNode(
                    task_id="BUILDER",
                    title="Focused Implementation",
                    objective=prompt[:800],
                    parent_role="BUILDER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=_capabilities_for_paths((), prompt, assessment),
                    complexity=assessment.complexity,
                    estimated_tokens=2200,
                    risk_classification="low",
                ),
                "VERIFIER": TaskNode(
                    task_id="VERIFIER",
                    title="Verification",
                    objective="Verify staged changes.",
                    parent_role="VERIFIER",
                    parent_requirement_ids=req_ids,
                    dependency_ids=["BUILDER"],
                    local_check=True,
                ),
            }
            return TaskGraph(nodes, rationale="Small task: single builder + local verifier avoids overhead.", decomposed_by="local")

        # Medium / non-escalated: cohesive Builder + Specialized Reviewer + Verifier
        if not assessment.escalate_planning and assessment.base.size != "large":
            nodes = {
                "BUILDER": TaskNode(
                    task_id="BUILDER",
                    title="Core Implementation",
                    objective=prompt[:800],
                    parent_role="BUILDER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=_capabilities_for_paths((), prompt, assessment),
                    complexity=assessment.complexity,
                    estimated_tokens=3600,
                    risk_classification="medium",
                ),
                "REVIEWER": TaskNode(
                    task_id="REVIEWER",
                    title="Correctness & Quality Review",
                    objective="Review requirements, edge cases, and implementation quality.",
                    parent_role="REVIEWER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=_review_capabilities(assessment),
                    complexity=assessment.complexity,
                    dependency_ids=["BUILDER"],
                    review_focus="functional_and_quality",
                ),
                "VERIFIER": TaskNode(
                    task_id="VERIFIER",
                    title="Final Verification",
                    objective="Run integrated verification checks.",
                    parent_role="VERIFIER",
                    parent_requirement_ids=req_ids,
                    dependency_ids=["REVIEWER"],
                    local_check=True,
                ),
            }
            return TaskGraph(nodes, rationale="Medium scope: cohesive builder, specialized reviewer, and verifier.", decomposed_by="local")

        # Large / high-complexity mission: Architect (external planner) + Parallel/Dynamic Workers + Review + Verify
        if assessment.escalate_planning:
            nodes = {
                "ARCHITECT": TaskNode(
                    task_id="ARCHITECT",
                    title="System Architecture & Task Decomposition",
                    objective="Define interface contracts, file ownership, and structured work_items.",
                    parent_role="ARCHITECT",
                    parent_requirement_ids=req_ids,
                    required_capabilities=["software_architecture", "general_reasoning", "structured_output"],
                    complexity=assessment.complexity,
                    estimated_tokens=3500,
                    risk_classification="high" if score >= 65 else "medium",
                    priority=100,
                ),
                "BUILDER": TaskNode(
                    task_id="BUILDER",
                    title="Implementation Execution",
                    objective="Implement architectural contracts and deliverables.",
                    parent_role="BUILDER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=_capabilities_for_paths((), prompt, assessment),
                    complexity=assessment.complexity,
                    dependency_ids=["ARCHITECT"],
                    estimated_tokens=6000,
                ),
                "SPECIALIST": TaskNode(
                    task_id="SPECIALIST",
                    title="Domain & Risk Specialist",
                    objective=(
                        "Prepare visual/shader/asset specifications and edge-case guidance."
                        if assessment.visual_design_required or assessment.shader_or_3d_required
                        else "Audit architecture contracts for security, edge cases, and integration risks."
                    ),
                    parent_role="SPECIALIST",
                    parent_requirement_ids=req_ids,
                    required_capabilities=(
                        ["creative_design", "webgl_shaders"]
                        if assessment.shader_or_3d_required
                        else ["general_reasoning", "debugging"]
                    ),
                    complexity=assessment.complexity,
                    dependency_ids=["ARCHITECT"],
                    estimated_tokens=2500,
                ),
                "REVIEWER": TaskNode(
                    task_id="REVIEWER",
                    title="Distributed Integration Review",
                    objective="Verify requirement coverage, correctness, visual quality, and security.",
                    parent_role="REVIEWER",
                    parent_requirement_ids=req_ids,
                    required_capabilities=_review_capabilities(assessment),
                    complexity=assessment.complexity,
                    dependency_ids=["BUILDER", "SPECIALIST"],
                    review_focus="comprehensive",
                ),
                "VERIFIER": TaskNode(
                    task_id="VERIFIER",
                    title="Final Integrated Verification",
                    objective="Run full static, plugin, and runtime verification suite.",
                    parent_role="VERIFIER",
                    parent_requirement_ids=req_ids,
                    dependency_ids=["REVIEWER"],
                    local_check=True,
                    verification_strategy="runtime_if_configured",
                ),
            }
            return TaskGraph(
                nodes,
                rationale=f"Complex mission ({score:.0f}/100): escalated architectural planning before distributed build.",
                decomposed_by="external",
                estimated_parallel_speedup=1.8,
            )

        # Skip-architect large brief: Builder plans work_items then splits
        nodes = {
            "BUILDER": TaskNode(
                task_id="BUILDER",
                title="Direct Modular Planning & Build",
                objective=prompt[:800],
                parent_role="BUILDER",
                parent_requirement_ids=req_ids,
                required_capabilities=["software_architecture", "code_generation"],
                complexity=assessment.complexity,
                can_split=True,
                estimated_tokens=5000,
            ),
            "REVIEWER": TaskNode(
                task_id="REVIEWER",
                title="Integrated Quality Review",
                objective="Review all modules and contracts.",
                parent_role="REVIEWER",
                parent_requirement_ids=req_ids,
                required_capabilities=_review_capabilities(assessment),
                complexity=assessment.complexity,
                dependency_ids=["BUILDER"],
            ),
            "VERIFIER": TaskNode(
                task_id="VERIFIER",
                title="Final Integrated Verification",
                objective="Run integrated verification checks.",
                parent_role="VERIFIER",
                parent_requirement_ids=req_ids,
                dependency_ids=["REVIEWER"],
                local_check=True,
            ),
        }
        return TaskGraph(nodes, rationale="Large direct brief with modular splitting.", decomposed_by="local")


def _capabilities_for_paths(paths: tuple[str, ...] | list[str], text: str, assessment: MissionAssessment) -> list[str]:
    caps = ["code_generation"]
    combined = (text + " " + " ".join(paths)).casefold()
    focus = work_focus(text, paths)
    if focus == "documentation":
        return ["general_reasoning"]
    if any(p.endswith((".glsl", ".wgsl", ".vert", ".frag")) for p in paths) or re.search(
        r"\b(?:shader|webgl|webgpu|three\.?js|liquid distortion|3d)\b", combined
    ):
        caps.extend(["webgl_shaders", "advanced_animation", "frontend_development"])
    elif any(p.endswith((".html", ".css", ".scss", ".tsx", ".jsx", ".vue", ".svelte")) for p in paths) or (not paths and assessment.visual_design_required):
        caps.extend(["frontend_development", "creative_design"])
    if any(tok in combined for tok in ("animation", "parallax", "transition", "motion", "cinematic")):
        if "advanced_animation" not in caps:
            caps.append("advanced_animation")
    if any(tok in combined for tok in ("api", "server", "database", "auth", "endpoint", "backend")):
        caps.append("backend_development")
    if re.search(r"\b(?:generated graphics|generate (?:images?|assets|textures))\b", combined):
        caps.append("image_generation")
    return list(dict.fromkeys(caps))


def _review_capabilities(assessment: MissionAssessment) -> list[str]:
    caps = ["debugging", "general_reasoning"]
    if assessment.visual_design_required or assessment.multimodal_required:
        caps.append("creative_design")
    if assessment.security_sensitive:
        caps.append("software_architecture")
    return list(dict.fromkeys(caps))
