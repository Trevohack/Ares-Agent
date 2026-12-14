"""Deterministic integration verification, ownership checks, and distributed review planning."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..security import clean
from ..verification import PLUGIN_CHECKS, parse_changes, parse_json_file
from .intelligence import MissionAssessment

SHARED_MANIFEST_FILES = frozenset({
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "tsconfig.json",
    "vite.config.ts",
    "vite.config.js",
    "index.html",
})

REVIEW_DOMAINS: tuple[str, ...] = (
    "functional_correctness",
    "security",
    "architecture",
    "visual_quality",
    "accessibility",
    "performance",
    "maintainability",
    "test_coverage",
    "requirement_completeness",
)


@dataclass
class ReviewFinding:
    domain: str
    severity: str  # critical | high | medium | low
    evidence: str
    affected_files: list[str] = field(default_factory=list)
    responsible_task: str = ""
    recommended_action: str = ""

    def format(self) -> str:
        files = f" [{', '.join(self.affected_files)}]" if self.affected_files else ""
        owner = f" (owner: {self.responsible_task})" if self.responsible_task else ""
        return f"[{self.severity.upper()} · {self.domain}]{files}{owner} {self.evidence} → {self.recommended_action}"


@dataclass
class ReviewAssignment:
    reviewer_id: str
    domain: str
    required_capabilities: list[str]
    target_paths: list[str]
    objective: str


@dataclass
class IntegrationReport:
    passed: bool
    ownership_conflicts: list[str] = field(default_factory=list)
    contract_issues: list[str] = field(default_factory=list)
    deterministic_evidence: list[str] = field(default_factory=list)
    findings: list[ReviewFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "ownership_conflicts": list(self.ownership_conflicts),
            "contract_issues": list(self.contract_issues),
            "deterministic_evidence": list(self.deterministic_evidence),
            "findings": [f.format() for f in self.findings],
        }


def distribute_reviews(
    assessment: MissionAssessment,
    changed_paths: list[str],
) -> list[ReviewAssignment]:
    """Distribute review responsibilities across specialized reviewers based on actual implementation."""
    assignments: list[ReviewAssignment] = []
    # Always verify functional correctness & requirement completeness
    assignments.append(
        ReviewAssignment(
            reviewer_id="REVIEW-FUNC",
            domain="functional_correctness",
            required_capabilities=["debugging", "general_reasoning"],
            target_paths=list(changed_paths),
            objective="Verify functional correctness, error handling, test coverage, and requirement completeness.",
        )
    )
    if assessment.security_sensitive:
        assignments.append(
            ReviewAssignment(
                reviewer_id="REVIEW-SEC",
                domain="security",
                required_capabilities=["software_architecture", "debugging"],
                target_paths=list(changed_paths),
                objective="Audit authentication, authorization, credential handling, input validation, and injection surfaces.",
            )
        )
    if assessment.visual_design_required or any(
        p.lower().endswith((".html", ".css", ".tsx", ".jsx", ".vue", ".svelte")) for p in changed_paths
    ):
        assignments.append(
            ReviewAssignment(
                reviewer_id="REVIEW-DESIGN",
                domain="visual_quality",
                required_capabilities=["creative_design", "frontend_development"],
                target_paths=[p for p in changed_paths if p.lower().endswith((".html", ".css", ".scss", ".tsx", ".jsx", ".svg", ".vue", ".svelte"))] or list(changed_paths),
                objective="Assess visual quality, typography, spacing, responsiveness, accessibility, and design consistency.",
            )
        )
    if assessment.shader_or_3d_required or any(
        p.lower().endswith((".glsl", ".wgsl", ".vert", ".frag")) for p in changed_paths
    ):
        assignments.append(
            ReviewAssignment(
                reviewer_id="REVIEW-PERF",
                domain="performance",
                required_capabilities=["webgl_shaders", "debugging"],
                target_paths=list(changed_paths),
                objective="Inspect rendering performance, frame budget, shader correctness, GPU/memory cleanup, and re-render behavior.",
            )
        )
    return assignments


class Integrator:
    """Validates ownership, merges compatible overlays, checks contracts, and routes targeted repairs."""

    @staticmethod
    def check_ownership(state: dict[str, Any]) -> list[str]:
        owners: dict[str, list[str]] = {}
        for tid, task in state.get("tasks", {}).items():
            if tid.startswith(("CHECK-", "REVIEW", "REPAIR", "SPECIALIST", "ARCHITECT")) or tid == "VERIFIER":
                continue
            for p in task.get("paths") or ():
                owners.setdefault(p, []).append(tid)
        conflicts: list[str] = []
        for path, tids in sorted(owners.items()):
            if len(tids) > 1 and Path(path).name not in SHARED_MANIFEST_FILES:
                conflicts.append(f"Overlapping ownership on {path}: {', '.join(tids)}")
        return conflicts

    @staticmethod
    def check_interface_contracts(state: dict[str, Any], root: Path | None = None) -> list[str]:
        issues: list[str] = []
        hive = state.get("hive") or {}
        contracts = hive.get("interface_contracts") or {}
        changes = state.get("changes") or {}
        for cname, spec in contracts.items():
            if not isinstance(spec, dict):
                continue
            for req_file in spec.get("files", ()) or ():
                if req_file in changes:
                    exists = changes[req_file].get("after") is not None
                else:
                    exists = req_file in state.get("applied", {})
                    if not exists and root is not None:
                        from ..security import WorkspaceIssue, path_for
                        try:
                            exists = path_for(root, req_file).is_file()
                        except (OSError, ValueError, WorkspaceIssue):
                            exists = False
                if not exists:
                    issues.append(f"Contract '{cname}' expects file '{req_file}' which has not been staged.")
        # Validate JSON manifests if staged
        for manifest in ("package.json", "tsconfig.json"):
            if manifest in changes and changes[manifest].get("after") is not None:
                try:
                    parse_json_file(manifest, changes[manifest]["after"])
                except ValueError as exc:
                    issues.append(f"Invalid JSON in shared manifest {manifest}: {exc}")
        return issues

    def integrate(self, state: dict[str, Any], active_plugins: tuple[Any, ...] = (), root: Path | None = None) -> IntegrationReport:
        conflicts = self.check_ownership(state)
        contract_issues = self.check_interface_contracts(state, root)
        changes = state.get("changes") or {}

        ok_parse, parse_evidence = parse_changes(changes)
        evidence = list(parse_evidence)
        findings: list[ReviewFinding] = []

        if not ok_parse:
            for msg in parse_evidence:
                path = msg.split(":", 1)[0] if ":" in msg else ""
                owner = self._owner_for_path(state, path)
                findings.append(
                    ReviewFinding(
                        domain="functional_correctness",
                        severity="critical",
                        evidence=clean(msg),
                        affected_files=[path] if path else [],
                        responsible_task=owner,
                        recommended_action="Fix syntax or import error in the staged file.",
                    )
                )

        ok_plugins = True
        for check_name in dict.fromkeys(c for pack in active_plugins for c in pack.checks):
            if check_name in PLUGIN_CHECKS:
                passed, pev = PLUGIN_CHECKS[check_name](changes)
                ok_plugins = ok_plugins and passed
                evidence.extend(pev)
                if not passed:
                    for item in pev:
                        path = item.split(":", 1)[0] if ":" in item else ""
                        findings.append(
                            ReviewFinding(
                                domain="accessibility",
                                severity="high",
                                evidence=clean(item),
                                affected_files=[path] if path else [],
                                responsible_task=self._owner_for_path(state, path),
                                recommended_action="Resolve HTML/accessibility check finding.",
                            )
                        )

        for c in conflicts:
            findings.append(
                ReviewFinding(
                    domain="architecture",
                    severity="high",
                    evidence=c,
                    recommended_action="Split ownership or coordinate shared manifest edits.",
                )
            )
        for ci in contract_issues:
            findings.append(
                ReviewFinding(
                    domain="architecture",
                    severity="high",
                    evidence=ci,
                    recommended_action="Align staged outputs with the published interface contract.",
                )
            )

        passed = ok_parse and ok_plugins and not conflicts and not contract_issues
        return IntegrationReport(
            passed=passed,
            ownership_conflicts=conflicts,
            contract_issues=contract_issues,
            deterministic_evidence=evidence,
            findings=findings,
        )

    @staticmethod
    def _owner_for_path(state: dict[str, Any], path: str) -> str:
        if not path:
            return ""
        for tid, task in state.get("tasks", {}).items():
            if path in (task.get("paths") or ()):
                return tid
        return ""
