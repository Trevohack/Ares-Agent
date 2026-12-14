"""Dynamic worker hierarchy, identity generation, team scaling, and worker reuse."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from .intelligence import (
    LocalIntelligence,
    MissionAssessment,
    TaskGraph,
    TaskNode,
    _capabilities_for_paths,
)

ROLE_NAME_POOLS: dict[str, tuple[str, ...]] = {
    "ARCHITECT": ("Atlas", "Athena", "Daedalus", "Minerva", "Solon", "Themis"),
    "BUILDER": ("Sam", "Paul", "Garry", "Elena", "Marcus", "Tessa", "Liam", "Aria"),
    "SPECIALIST": ("Iris", "Nova", "Orion", "Vega", "Lyra", "Cyrus", "Kael", "Sora"),
    "REVIEWER": ("Max", "Lucia", "Fox", "Clara", "Julian", "Nadia", "Vera", "Dante"),
    "VERIFIER": ("Rex", "Echo", "Aegis", "Sentinel", "Pulse", "Argus"),
    "REPAIR": ("Hephaestus", "Patch", "Forge", "Mender", "Rhea", "Kieran"),
    "ASSISTANT": ("Hermes", "Mentor", "Muse", "Scribe"),
}


def generate_worker_name(role: str, task_id: str, used: set[str], seed: str = "") -> str:
    """Deterministically generate a unique, recognizable worker name per mission."""
    pool = ROLE_NAME_POOLS.get(role, ROLE_NAME_POOLS["BUILDER"])
    digest = hashlib.sha256(f"{seed}:{role}:{task_id}".encode()).digest()
    start = digest[0] % len(pool)
    for offset in range(len(pool)):
        candidate = pool[(start + offset) % len(pool)]
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
    suffix = 2
    base = pool[start]
    while f"{base}-{suffix}".casefold() in used:
        suffix += 1
    name = f"{base}-{suffix}"
    used.add(name.casefold())
    return name


@dataclass
class WorkerIdentity:
    worker_id: str
    name: str
    parent_role: str
    task_id: str
    assigned_task: str
    selected_model: str = ""
    provider: str = ""
    capability_profile: dict[str, float] = field(default_factory=dict)
    complexity_score: float = 30.0
    responsibilities: list[str] = field(default_factory=list)
    owned_files: list[str] = field(default_factory=list)
    required_dependencies: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    context_budget: int = 8000
    token_budget: int = 4000
    execution_state: str = "QUEUED"
    progress: int = 0
    verification_records: list[str] = field(default_factory=list)
    reassigned_from: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkerIdentity":
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in fields})


class WorkerRegistry:
    """Manages worker identities, role hierarchy, retirement, and task reassignment."""

    def __init__(self, workers: dict[str, WorkerIdentity] | None = None):
        self.workers: dict[str, WorkerIdentity] = dict(workers or {})

    def used_names(self) -> set[str]:
        return {w.name.casefold() for w in self.workers.values()}

    def register_for_task(
        self,
        node: TaskNode,
        *,
        seed: str = "",
        selected_model: str = "",
        provider: str = "",
        capability_profile: dict[str, float] | None = None,
    ) -> WorkerIdentity:
        if existing := self.by_task(node.task_id):
            return existing
        used = self.used_names()
        name = generate_worker_name(node.parent_role, node.task_id, used, seed=seed)
        worker_id = f"W-{node.parent_role[:3].lower()}-{len(self.workers) + 1:02d}"
        identity = WorkerIdentity(
            worker_id=worker_id,
            name=name,
            parent_role=node.parent_role,
            task_id=node.task_id,
            assigned_task=node.title,
            selected_model=selected_model,
            provider=provider,
            capability_profile=dict(capability_profile or {}),
            complexity_score=round(node.complexity.score, 2) if node.complexity else 30.0,
            responsibilities=[node.objective] if node.objective else [node.title],
            owned_files=list(node.owned_file_paths),
            required_dependencies=list(node.dependency_ids),
            acceptance_criteria=list(node.acceptance_criteria),
            context_budget=max(2000, node.estimated_tokens * 2),
            token_budget=max(1000, node.estimated_tokens),
        )
        self.workers[worker_id] = identity
        return identity

    def by_task(self, task_id: str) -> WorkerIdentity | None:
        return next((w for w in self.workers.values() if w.task_id == task_id), None)

    def by_name(self, query: str) -> WorkerIdentity | None:
        q = query.strip().casefold()
        for w in self.workers.values():
            if w.name.casefold() == q or w.worker_id.casefold() == q or w.task_id.casefold() == q:
                return w
        return None

    def hierarchy(self) -> dict[str, list[WorkerIdentity]]:
        groups: dict[str, list[WorkerIdentity]] = {}
        for w in self.workers.values():
            groups.setdefault(w.parent_role, []).append(w)
        return groups

    def reusable_worker(self, task: TaskNode) -> WorkerIdentity | None:
        """Find a completed worker in the same parent role that can take a compatible new task."""
        for w in self.workers.values():
            if w.parent_role == task.parent_role and w.execution_state in {"COMPLETED", "complete"}:
                return w
        return None

    def reassign(self, worker: WorkerIdentity, new_task: TaskNode) -> WorkerIdentity:
        worker.reassigned_from = worker.task_id
        worker.task_id = new_task.task_id
        worker.assigned_task = new_task.title
        worker.owned_files = list(new_task.owned_file_paths)
        worker.required_dependencies = list(new_task.dependency_ids)
        worker.acceptance_criteria = list(new_task.acceptance_criteria)
        worker.responsibilities = [new_task.objective] if new_task.objective else [new_task.title]
        worker.execution_state = "READY"
        worker.progress = 0
        return worker

    def to_dict(self) -> dict[str, dict[str, Any]]:
        return {wid: w.to_dict() for wid, w in self.workers.items()}

    @classmethod
    def from_dict(cls, raw: dict[str, dict[str, Any]] | None) -> "WorkerRegistry":
        if not raw:
            return cls()
        return cls({wid: WorkerIdentity.from_dict(data) for wid, data in raw.items()})


def sync_workers(state: dict[str, Any]) -> None:
    """Reconcile new/repaired tasks and UI identities in the same state transaction."""
    hive = state.get("hive")
    if hive is None:
        return
    registry = WorkerRegistry.from_dict(hive.get("workers"))
    for tid, task in state["tasks"].items():
        meta = task.get("hive_task")
        if not meta:
            parent = {"BUILD": "BUILDER", "CHECK": "REVIEWER"}.get(tid.split("-", 1)[0], tid.split("-", 1)[0])
            if task.get("local_check") or tid == "VERIFIER":
                parent = "VERIFIER"
            title = task.get("assignment") or tid
            paths = list(task.get("paths", ()))
            assessment = LocalIntelligence().analyze(title)
            caps = (_capabilities_for_paths(paths, title, assessment) if parent in {"BUILDER", "REPAIR"}
                    else ["debugging", "general_reasoning"] if parent == "REVIEWER"
                    else [] if parent == "VERIFIER" else ["general_reasoning"])
            node = TaskNode(
                task_id=tid, title=title[:120], objective=title[:600], parent_role=parent,
                required_capabilities=caps, complexity=assessment.complexity,
                dependency_ids=list(task["deps"]), owned_file_paths=paths,
                local_check=bool(task.get("local_check")),
            )
            task["hive_task"] = meta = node.to_dict()
            registry.register_for_task(node, seed=state.get("id", ""))
        worker = registry.by_task(tid)
        if worker is None:
            worker = registry.register_for_task(TaskNode(
                task_id=tid, title=meta.get("title", tid), objective=meta.get("objective", tid),
                parent_role=meta.get("parent_role", tid.split("-", 1)[0]),
                owned_file_paths=list(task.get("paths", ())),
            ), seed=state.get("id", ""))
        if tid.startswith("CHECK-"):
            # Correct older identities that labelled every review as a local
            # verifier. Keep the worker ID stable for its mail and journal.
            worker.parent_role = "VERIFIER" if task.get("local_check") else "REVIEWER"
            meta["parent_role"] = worker.parent_role
        worker.execution_state = task.get("lifecycle", "QUEUED")
        worker.required_dependencies = list(task["deps"])
        paths = list(task.get("paths", ()))
        if tid.startswith("SPECIALIST-"):
            meta["reference_paths"] = paths
            worker.owned_files = []
        else:
            worker.owned_files = paths
        worker.selected_model = task.get("model", "")
        worker.provider = worker.selected_model.partition("/")[0] if "/" in worker.selected_model else ""
        worker.complexity_score = meta.get("complexity_score", worker.complexity_score)
        worker.progress = 100 if task["state"] == "complete" else 0
        meta.update(dependency_ids=list(task["deps"]), owned_file_paths=worker.owned_files)
        if task["state"] != "active":
            task.pop("lease", None)
    hive["workers"] = registry.to_dict()
    topology = [(tid, tuple(task["deps"])) for tid, task in state["tasks"].items()]
    signature = hashlib.sha256(repr(topology).encode()).hexdigest()
    if hive.get("topology") != signature and not hive.get("parallel_override"):
        assessment_data = hive.get("assessment") or {}
        tokens = state.get("tokens")
        budget = state.get("budget")
        hive["max_workers"] = TeamScaler().target_for_tasks(
            state["tasks"], category=state["category"],
            complexity=(hive.get("complexity") or {}).get("score", 50),
            parallel_opportunities=max(2, assessment_data.get("parallel_opportunities", 2)),
            provider_capacity=hive.get("provider_capacity", 4),
            committed=True,
            remaining_tokens=None if tokens is None else tokens - sum(u.get("charged_tokens", 0) for u in state["usage"]),
            remaining_budget=None if budget is None else budget - sum(u.get("cost") or 0 for u in state["usage"]),
        )
    hive["topology"] = signature


class TeamScaler:
    """Dynamically calculate concurrency and team size based on DAG, capacity, and overhead."""

    def __init__(self, *, max_workers: int = 6, min_workers: int = 1):
        self.max_workers = max(1, min(12, max_workers))
        self.min_workers = max(1, min(self.max_workers, min_workers))

    def target_concurrency(
        self,
        graph: TaskGraph,
        assessment: MissionAssessment,
        *,
        provider_capacity: int = 4,
        remaining_budget: float | None = None,
        remaining_tokens: int | None = None,
    ) -> int:
        return self.target_for_tasks(
            {tid: {"deps": node.dependency_ids} for tid, node in graph.nodes.items()},
            category=assessment.base.category, complexity=assessment.complexity.score,
            parallel_opportunities=assessment.parallel_opportunities, provider_capacity=provider_capacity,
            remaining_budget=remaining_budget, remaining_tokens=remaining_tokens,
        )

    def target_for_tasks(
        self, tasks, *, category, complexity, parallel_opportunities,
        provider_capacity=4, remaining_budget=None, remaining_tokens=None, committed=False,
    ):
        if category == "conversation":
            return 1
        # Count maximum independent frontier width in the DAG
        deps_map = {tid: set(task["deps"]) for tid, task in tasks.items()}
        completed: set[str] = set()
        max_width = 1
        while len(completed) < len(deps_map):
            ready = [
                tid for tid, deps in deps_map.items()
                if tid not in completed and deps.issubset(completed)
            ]
            if not ready:
                break
            max_width = max(max_width, len(ready))
            completed.update(ready)

        if complexity <= 25:
            desired = 1
        elif complexity <= 50:
            desired = min(max_width, 2)
        else:
            desired = min(max_width, max(2, parallel_opportunities))

        # Validated assignments already exist: serializing these calls does not
        # reduce decomposition overhead or tokens. Let independent owners overlap.
        if committed:
            desired = max_width

        if remaining_tokens is not None and remaining_tokens < 8000:
            desired = 1
        if remaining_budget is not None and remaining_budget < 0.05:
            desired = min(desired, 2)

        return max(self.min_workers, min(self.max_workers, provider_capacity, desired))

    def should_expand(
        self,
        ready_count: int,
        active_count: int,
        target: int,
        *,
        context_overhead_ratio: float = 0.15,
    ) -> int:
        if active_count >= target or ready_count <= 0:
            return 0
        if context_overhead_ratio > 0.45 and active_count >= 2:
            return 0
        return min(ready_count, target - active_count)
