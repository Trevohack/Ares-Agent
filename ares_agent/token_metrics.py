"""Account for Ares payloads independently of the provider's token report."""

from __future__ import annotations

import json
from math import ceil

from .efficiency import compact_json

HISTORY_KEYS = {
    "approved_conventions",
    "handoffs",
    "previous_review",
    "project_memory",
    "repair_findings",
    "resume_worklog",
    "test_results",
    "tool_results",
    "user_clarifications",
}


def estimate_tokens(byte_count):
    return ceil(byte_count / 4)


def payload_parts(system, context, schema=None):
    payload = json.loads(context)
    task = {k: v for k, v in payload.items() if k not in HISTORY_KEYS}
    fresh_bytes = len(compact_json(task).encode())
    return {
        "fixed_bytes": len(system.encode()) + (len(compact_json(schema).encode()) if schema else 0),
        "task_bytes": fresh_bytes,
        "history_bytes": max(0, len(context.encode()) - fresh_bytes),
        "staged_reads": len(payload.get("staged_sources", {})),
        "diffs": len(payload.get("proposed_changes", {})),
    }


def usage_summary(rows):
    measured = [row for row in rows if row.get("reported")]
    return {
        "calls": len(rows),
        "reported_calls": len(measured),
        "provider_input": sum(row.get("input", 0) for row in measured),
        "provider_output": sum(row.get("output", 0) for row in measured),
        "provider_cached": sum(row.get("cached", 0) for row in measured),
        "provider_cache_write": sum(row.get("cache_write", 0) for row in measured),
        "payloads_measured": sum("fixed_bytes" in row for row in rows),
        **{
            key: sum(row.get(key, 0) for row in rows)
            for key in ("fixed_bytes", "task_bytes", "history_bytes")
        },
    }


def workspace_usage(store, root, pid=None):
    if pid:
        state, workspace, _ = store.get(pid)
        if workspace != root.resolve():
            raise ValueError("Project belongs to another workspace")
        return state["usage"]
    with store.connect() as db:
        states = db.execute("SELECT state FROM projects WHERE workspace=?", (str(root.resolve()),))
        return [row for (s,) in states for row in json.loads(s)["usage"]]
