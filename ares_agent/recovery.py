"""Failure taxonomy and observable task lifecycle, independent of provider SDKs."""

import random
import time
from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4


class Lifecycle(StrEnum):
    QUEUED = "QUEUED"
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    REVIEWING = "REVIEWING"
    VERIFYING = "VERIFYING"
    VERIFIED = "VERIFIED"
    COMPLETED = "COMPLETED"
    RETRYING = "RETRYING"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    RECOVERING = "RECOVERING"


@dataclass(frozen=True)
class Failure:
    kind: str
    action: str
    retryable: bool = False


def classify(exc):
    kind = getattr(exc, "kind", "")
    if kind:
        action = {
            "auth": "Reconnect the provider account.",
            "quota": "Restore account quota or use an already approved route.",
            "policy": "Review the request; safety refusals are not rerouted.",
            "context": "Retrieve narrower source pages or select a larger context model.",
            "capability": "Use a compatible response format or supported tool.",
            "invalid_result": "Inspect the saved model response diagnostic and resume the task; no file permission is needed.",
        }.get(kind, "Retry from the saved checkpoint when the route is available.")
        return Failure(kind, action, getattr(exc, "retryable", False))
    if isinstance(exc, TimeoutError):
        return Failure("timeout", "Retry the timed-out operation from its checkpoint.", True)
    name = type(exc).__name__
    if name == "InputRequired":
        return Failure("approval", "Answer the pending decision in the terminal.")
    if name == "ProviderOutputLimit":
        return Failure("output_limit", "Grow the allowance or checkpoint smaller file groups.", True)
    if name in {"ProviderError", "ProviderCapacityError"}:
        return Failure("provider", "Inspect provider status and retry the saved task.", getattr(exc, "retryable", False))
    if name == "WorkspaceIssue":
        return Failure("workspace", "Inspect the rejected path and revise the proposal.")
    if "Concurrent proposal conflict" in str(exc):
        return Failure("conflict", "Read the current staged version and submit a targeted patch.")
    if isinstance(exc, (TypeError, ValueError)):
        return Failure("invalid_result", "Correct the structured response using the recorded diagnostic.")
    return Failure("internal", "Inspect /diagnose and /trace; successful sibling work is preserved.")


def retry_delay(attempt, retry_after=0.0):
    """Honor Retry-After and add bounded jitter to exponential backoff."""
    ceiling = min(8.0, 0.5 * 2 ** min(attempt, 5))
    return max(retry_after, ceiling / 2 + random.random() * ceiling / 2)


def sync_lifecycle(state, kind="", role="", body=""):
    """Keep legacy state names loadable while exposing an explicit lifecycle."""
    for name, task in state["tasks"].items():
        old = task.get("state", "pending")
        if old == "complete":
            stage = Lifecycle.COMPLETED
        elif old == "failed":
            stage = Lifecycle.FAILED
        elif task.get("failure"):
            stage = Lifecycle.BLOCKED
        elif old == "active":
            if name == "VERIFIER" or task.get("local_check"):
                stage = Lifecycle.VERIFYING
            elif name == "REVIEWER" or name.startswith(("CHECK-", "REVIEW-")):
                stage = Lifecycle.REVIEWING
            else:
                stage = Lifecycle.RUNNING
        elif any(state["tasks"].get(dep, {}).get("state") != "complete" for dep in task["deps"]):
            stage = Lifecycle.WAITING
        else:
            stage = Lifecycle.READY if state["phase"] == "running" else Lifecycle.QUEUED
        if old == "pending" and state["phase"] != "running" and task.get("lifecycle") == Lifecycle.CANCELLED:
            stage = Lifecycle.CANCELLED
        if old == "active" and name != role and task.get("lifecycle") in {
            Lifecycle.RETRYING, Lifecycle.RECOVERING, Lifecycle.WAITING,
        }:
            stage = task["lifecycle"]
        if any(task.get(k) for k in ("pending_question", "pending_workspace", "pending_repair", "pending_npm")):
            stage = Lifecycle.WAITING
        if name == role:
            if kind == "task.paused":
                stage = Lifecycle.CANCELLED
            elif kind == "task.retrying":
                stage = Lifecycle.RETRYING
            elif kind == "task.recovering":
                stage = Lifecycle.RECOVERING
            elif kind == "task.waiting":
                stage = Lifecycle.WAITING
        if task.get("lifecycle") != stage:
            task["lifecycle"] = str(stage)
        if name == role and kind.startswith(("task.", "model.", "tool.")):
            task["activity"] = body[:500]


def validate_graph(tasks):
    from graphlib import CycleError, TopologicalSorter

    for name, task in tasks.items():
        missing = set(task["deps"]) - tasks.keys()
        if missing:
            raise ValueError(f"{name} has missing dependencies: {', '.join(sorted(missing))}")
    try:
        tuple(TopologicalSorter({n: t["deps"] for n, t in tasks.items()}).static_order())
    except CycleError:
        raise ValueError("Dependency graph contains a cycle; saved work is preserved.") from None


def acquire_lease(task: dict, worker_id: str, *, ttl: float = 120.0) -> str:
    """Attach a persistent lease with heartbeat timestamp without holding DB locks across calls."""
    lease_id = uuid4().hex[:12]
    now = time.time()
    task["lease"] = {
        "lease_id": lease_id,
        "worker_id": worker_id,
        "acquired_at": now,
        "heartbeat_at": now,
        "ttl": ttl,
    }
    return lease_id


def renew_lease(task: dict, lease_id: str) -> bool:
    lease = task.get("lease")
    if not isinstance(lease, dict) or lease.get("lease_id") != lease_id:
        return False
    lease["heartbeat_at"] = time.time()
    return True


def release_lease(task: dict, lease_id: str | None = None) -> None:
    lease = task.get("lease")
    if lease_id is None or (isinstance(lease, dict) and lease.get("lease_id") == lease_id):
        task.pop("lease", None)


def stale_leases(tasks: dict, *, now: float | None = None) -> list[str]:
    """Identify tasks whose active lease missed its heartbeat TTL."""
    ts = now or time.time()
    stale = []
    for tid, task in tasks.items():
        if task.get("state") != "active":
            continue
        lease = task.get("lease")
        if isinstance(lease, dict):
            ttl = float(lease.get("ttl") or 120.0)
            hb = float(lease.get("heartbeat_at") or lease.get("acquired_at") or ts)
            if ts - hb > ttl:
                stale.append(tid)
    return stale
