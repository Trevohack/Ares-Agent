from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum


class Kind(StrEnum):
    PROJECT = "project.created"
    START = "task.started"
    DONE = "task.completed"
    FAILED = "task.failed"
    SPAWN = "agent.spawned"
    STREAM = "agent.streaming"
    HANDOFF = "agent.handoff"
    MODEL = "model.selected"
    ESCALATE = "model.escalated"
    TOOL = "tool.started"
    RESULT = "tool.completed"
    CONTEXT = "context.updated"
    CHECKPOINT = "checkpoint.saved"
    BUDGET = "budget.updated"
    REVIEW = "review.completed"
    PLUGIN = "plugin.active"
    CHECK_FAILED = "check.failed"
    RETRYING = "task.retrying"
    RECOVERING = "task.recovering"
    WAITING = "task.waiting"


@dataclass(frozen=True)
class Event:
    kind: Kind
    role: str
    text: str


@dataclass(frozen=True)
class Decision:
    title: str
    text: str
    choices: tuple[str, ...] = ()
    freeform: bool = False
    choose_any: bool = False
    # Only navigation menus may opt in. Approvals keep Cancel selected.
    start_first: bool = False


class Bus:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=128)
        self.dropped = 0

    async def send(self, kind: Kind, role: str, text: str):
        # State and durable events live in Store. Rendering must never stall inference.
        if self.queue.full():
            self.dropped += 1
            if kind == Kind.STREAM:
                return
            self.queue.get_nowait()
            self.queue.task_done()
        self.queue.put_nowait(Event(kind, role, text))
