"""Structured, targeted, bounded agent-to-agent collaboration bus."""

from __future__ import annotations

import json
import time
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..security import IMAGE_SUFFIXES, clean, path_for


class MessageType(StrEnum):
    TASK_STARTED = "TASK_STARTED"
    TASK_COMPLETED = "TASK_COMPLETED"
    INTERFACE_DEFINED = "INTERFACE_DEFINED"
    INTERFACE_CHANGED = "INTERFACE_CHANGED"
    CONTEXT_REQUEST = "CONTEXT_REQUEST"
    ASSET_READY = "ASSET_READY"
    DEPENDENCY_READY = "DEPENDENCY_READY"
    REVIEW_FINDING = "REVIEW_FINDING"
    REPAIR_REQUEST = "REPAIR_REQUEST"
    BLOCKER_REPORTED = "BLOCKER_REPORTED"
    HELP_REQUEST = "HELP_REQUEST"
    VERIFICATION_PASSED = "VERIFICATION_PASSED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"


# Map legacy collaboration.py topics to HIVE MessageType
LEGACY_TOPIC_MAP: dict[str, MessageType] = {
    "decision": MessageType.INTERFACE_DEFINED,
    "interface": MessageType.INTERFACE_DEFINED,
    "blocker": MessageType.BLOCKER_REPORTED,
    "evidence": MessageType.TASK_COMPLETED,
    "help": MessageType.HELP_REQUEST,
}

HIVE_BUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS hive_messages(
    id TEXT PRIMARY KEY,
    pid TEXT NOT NULL,
    at REAL NOT NULL,
    msg_type TEXT NOT NULL,
    sender TEXT NOT NULL,
    recipients TEXT NOT NULL,
    body TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    paths TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS hive_messages_pid ON hive_messages(pid, at);
"""


def _specialist_id(tasks: dict[str, Any], limit: int) -> str:
    specialists = {tid for tid in tasks if tid.startswith("SPECIALIST-")}
    if len(specialists) >= limit:
        raise ValueError("Dynamic specialist expansion limit reached")
    return next(f"SPECIALIST-{n}" for n in range(1, limit + 1) if f"SPECIALIST-{n}" not in specialists)


def _consultation_dependencies(tasks, requester):
    return [dep for dep in tasks[requester]["deps"] if tasks[dep].get("requested_by") != requester]


def worker_messages(messages, recipient, dependencies=()):
    """An explicit target stays private. Untargeted updates follow dependency edges."""
    deps = set(dependencies)
    visible = []
    for message in messages:
        targets = message.get("recipients") or ([message["target"]] if message.get("target") else [])
        if recipient in targets or (
            message["sender"] in deps and (message.get("published") or not targets)
        ):
            visible.append(message)
    return visible[-16:]


class HiveBus:
    """Targeted, bounded agent-to-agent messaging backed by SQLite Store.

    Messages are strictly untrusted data and never confer tool permissions.
    """

    MAX_MESSAGES_PER_SENDER = 12
    MAX_HELP_PER_SENDER = 2
    MAX_HELP_PER_MISSION = 6

    def __init__(self, store):
        self.store = store

    def send(
        self,
        pid: str,
        *,
        sender: str,
        recipients: list[str] | tuple[str, ...],
        msg_type: MessageType | str,
        body: str,
        payload: dict[str, Any] | None = None,
        paths: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        legacy_topic = str(msg_type).lower() if str(msg_type).lower() in LEGACY_TOPIC_MAP else None
        try:
            mtype = LEGACY_TOPIC_MAP[legacy_topic] if legacy_topic else MessageType(msg_type)
        except ValueError:
            raise ValueError(f"Unsupported HIVE message type: {msg_type}") from None

        _, root, _ = self.store.get(pid)
        if not isinstance(body, str) or not body.strip() or len(body) > 4000:
            raise ValueError("Message body must contain 1-4000 characters")
        if not isinstance(paths, (tuple, list)) or len(paths) > 16 or not all(isinstance(p, str) for p in paths):
            raise ValueError("Provide up to 16 valid relative paths")
        for p in paths:
            path_for(root, p, image=Path(p).suffix.lower() in IMAGE_SUFFIXES)

        clean_body = clean(body)
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("Message payload must be an object")
        clean_payload = json.loads(clean(json.dumps(payload or {}, ensure_ascii=False)))
        if mtype == MessageType.ASSET_READY and "assets" in clean_payload:
            manifest = clean_payload["assets"]
            if not isinstance(manifest, list) or len(manifest) > 16:
                raise ValueError("Asset manifests may contain up to 16 entries")
            for asset in manifest:
                if not isinstance(asset, dict) or not isinstance(asset.get("path"), str):
                    raise ValueError("Each asset needs a workspace-relative path")
                path = asset["path"]
                path_for(root, path, image=Path(path).suffix.lower() in IMAGE_SUFFIXES)
        if not isinstance(recipients, (list, tuple)) or not all(isinstance(t, str) for t in recipients):
            raise ValueError("Message recipients must belong to this mission")
        clean_targets = list(dict.fromkeys(recipients))

        msg_id = uuid4().hex[:12]
        now = time.time()
        record = {
            "id": msg_id,
            "at": now,
            "type": mtype.value,
            "sender": sender,
            "recipients": clean_targets,
            "body": clean_body,
            "payload": clean_payload,
            "paths": list(paths),
            "published": not clean_targets and mtype != MessageType.HELP_REQUEST,
        }

        def mutate_state(st: dict[str, Any]) -> None:
            tasks = st["tasks"]
            if sender not in tasks:
                raise ValueError("Message sender must belong to this mission")
            valid_targets = {"ORCHESTRATOR"} | tasks.keys()
            if mtype == MessageType.HELP_REQUEST:
                valid_targets.add("SPECIALIST")  # A virtual target for a new consultation.
            if not set(clean_targets) <= valid_targets:
                raise ValueError("Message recipients must belong to this mission")
            if not clean_targets and mtype != MessageType.HELP_REQUEST:
                clean_targets[:] = [tid for tid, task in tasks.items() if sender in task.get("deps", ())] or ["ORCHESTRATOR"]

            messages = st.setdefault("team_messages", [])
            sent_by_sender = [m for m in messages if m.get("sender") == sender]
            if len(sent_by_sender) >= (6 if legacy_topic else self.MAX_MESSAGES_PER_SENDER):
                raise ValueError("Sender collaboration budget reached")
            if any(
                (m.get("type") or LEGACY_TOPIC_MAP.get(m.get("topic"))) == mtype
                and m.get("body", m.get("message")) == clean_body
                and (mtype == MessageType.HELP_REQUEST or set(m.get("recipients") or [m.get("target")]) == set(clean_targets))
                and m.get("paths", []) == list(paths)
                and m.get("payload", {}) == clean_payload
                for m in sent_by_sender
            ):
                raise ValueError("Duplicate message suppressed")

            if mtype == MessageType.HELP_REQUEST:
                help_all = sum(1 for m in messages if m.get("type") == MessageType.HELP_REQUEST.value or m.get("topic") == "help")
                help_sender = sum(1 for m in sent_by_sender if m.get("type") == MessageType.HELP_REQUEST.value or m.get("topic") == "help")
                if help_all >= self.MAX_HELP_PER_MISSION:
                    raise ValueError("Mission help budget reached")
                if help_sender >= self.MAX_HELP_PER_SENDER:
                    raise ValueError("Worker help budget reached")
                spec_id = _specialist_id(tasks, self.MAX_HELP_PER_MISSION)
                clean_targets[:] = [spec_id]
                tasks[spec_id] = {
                    "state": "pending",
                    "deps": _consultation_dependencies(tasks, sender),
                    "requested_by": sender,
                    "assignment": clean_body,
                    "paths": list(paths),
                    "model": "",
                    "output": "",
                    "seconds": 0.0,
                }
                tasks[sender]["deps"].append(spec_id)
                tasks[sender]["state"] = "pending"

            # Apply targeted side effects to shared mission intelligence (data only)
            hive = st.setdefault("hive", {})
            if mtype in {MessageType.INTERFACE_DEFINED, MessageType.INTERFACE_CHANGED}:
                contracts = hive.setdefault("interface_contracts", {})
                contract_name = clean_payload.get("name") or f"{sender}-contract"
                contracts[str(contract_name)[:100]] = clean_payload or {"summary": clean_body[:600]}
            elif mtype == MessageType.ASSET_READY:
                assets = hive.setdefault("assets", [])
                if manifest := clean_payload.get("assets"):
                    if isinstance(manifest, list):
                        assets.extend(a for a in manifest if isinstance(a, dict))
                elif paths:
                    for p in paths:
                        assets.append({"path": p, "usage": clean_body[:200], "worker": sender})

            record.update(target=clean_targets[0], topic=legacy_topic or mtype.value.lower(), message=clean_body)
            messages.append(record)

        def persist(db):
            db.execute(
                "INSERT INTO hive_messages VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    msg_id,
                    pid,
                    now,
                    mtype.value,
                    sender,
                    json.dumps(clean_targets),
                    clean_body,
                    json.dumps(clean_payload),
                    json.dumps(list(paths)),
                ),
            )
        self.store.mutate(pid, "agent.message" if legacy_topic else "hive.message", sender,
                          f"{mtype.value} · {clean_body[:120]}", mutate_state, persist=persist)
        return record

    def inbox(self, pid: str, recipient: str, *, dependencies: tuple[str, ...] | list[str] = ()) -> list[dict[str, Any]]:
        """Deliver directed messages and untargeted updates from direct dependencies."""
        state = self.store.get(pid)[0]
        return worker_messages(state.get("team_messages", []), recipient, dependencies)

    def propose_subtask(
        self,
        pid: str,
        *,
        proposer: str,
        title: str,
        objective: str,
        paths: list[str],
        required_capabilities: list[str] | tuple[str, ...] = (),
        parent_role: str = "SPECIALIST",
    ) -> str:
        """Allow dynamic graph expansion when a worker discovers missing specialist work."""
        from ..recovery import validate_graph

        _, root, _ = self.store.get(pid)
        for p in paths:
            path_for(root, p, image=Path(p).suffix.lower() in IMAGE_SUFFIXES)
        spec_id = ""

        def add_task(st: dict[str, Any]) -> None:
            nonlocal spec_id
            if proposer not in st["tasks"]:
                raise ValueError(f"Unknown proposer task {proposer}")
            spec_id = _specialist_id(st["tasks"], self.MAX_HELP_PER_MISSION)
            dependencies = _consultation_dependencies(st["tasks"], proposer)
            # A specialist consults on these files. Their existing builder retains write ownership.
            st["tasks"][spec_id] = {
                "state": "pending",
                "deps": dependencies,
                "requested_by": proposer,
                "assignment": clean(objective)[:800],
                "paths": list(paths),
                "model": "",
                "output": "",
                "seconds": 0.0,
                "hive_task": {
                    "task_id": spec_id,
                    "title": clean(title)[:120],
                    "objective": clean(objective)[:800],
                    "parent_role": parent_role,
                    "required_capabilities": list(required_capabilities),
                    "owned_file_paths": [],
                    "reference_paths": list(paths),
                    "dependency_ids": dependencies,
                },
            }
            st["tasks"][proposer].setdefault("deps", []).append(spec_id)
            st["tasks"][proposer]["state"] = "pending"
            validate_graph(st["tasks"])

        self.store.mutate(pid, "hive.graph_expanded", proposer, f"Requested specialist: {title}", add_task)
        return spec_id
