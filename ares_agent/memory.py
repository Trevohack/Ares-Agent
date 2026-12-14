"""Local project recall from saved checkpoints and explicit workspace notes."""

from __future__ import annotations

import re
from pathlib import Path

from .changes import pending
from .security import clean

STATUS = re.compile(
    r"(?:"
    r"(?:is|are|has|have|did)\s+(?P<subject>.+?)\s+(?:been\s+)?(?:finished|done|complete|completed|ready|paused|blocked|built|finish|build)(?:\s+yet)?"
    r"|(?:what(?:'s| is)\s+)?(?:the\s+)?(?:current\s+)?(?:status|progress)(?:\s+(?:of|for|on)\s+(?P<topic>.+))?"
    r"|how(?:'s| is)\s+(?P<active>.+?)\s+(?:going|progressing)"
    r"|(?:are we done|what(?:'s| is) left|any progress|are we finished|what have you done(?: so far)?)"
    r")",
    re.I,
)
CONTINUE = re.compile(
    r"(?:please\s+)?(?:continue|resume|keep going)(?:\s+(?:working on\s+)?(?P<subject>.+?))?(?:\s+please)?",
    re.I,
)
CURRENT = {"it", "this", "that", "app", "build", "mission", "project", "work", "we", "website"}


def _phrase(text):
    return " ".join(text.strip().rstrip("?!.,").split())


def _key(text):
    return re.sub(r"[^\w]", "", text.lower())


def _target(store, root, pid, name):
    name = re.sub(r"^(?:the|my|this|that)\s+", "", name.lower())
    keys = {_key(name), _key(re.sub(r"\s+(?:app|build|project|mission|website)$", "", name))}
    if pid:
        state, workspace, original = store.get(pid)
        if (
            state["category"] == "development"
            and workspace == root
            and (
                not name
                or name in CURRENT
                or keys.intersection({_key(state["title"]), _key(workspace.name)})
            )
        ):
            return state, workspace, original
    if not name or name in CURRENT:
        rows = store.development_history(root)
        return store.get(rows[0][0]) if rows else None
    for saved_pid, title, workspace in store.development_history(root, include_nested=True):
        if keys.intersection({_key(title), _key(Path(workspace).name)}):
            return store.get(saved_pid)
    return None


def continue_mission(store, root, text, pid=None):
    if len(text) > 300:
        return None
    match = CONTINUE.fullmatch(_phrase(text))
    if not match:
        return None
    selected = _target(store, root, pid, match["subject"] or "")
    return selected[0]["id"] if selected else None


def _waiting(state):
    if state.get("error"):
        return state["error"]
    for role, task in state["tasks"].items():
        if task.get("pending_npm"):
            return f"{role} needs approval to generate {task['pending_npm']}."
        if question := task.get("pending_question"):
            return f"{role} asks: {question['prompt']}"
        if issue := task.get("pending_workspace"):
            return issue["reason"]
        if task.get("pending_repair"):
            return f"{role} requests another repair."
    return ""


def current_verification(state):
    """Only use evidence for the current staged snapshot, even after a revision."""
    check = state.get("verification") or {}
    if not check or check.get("files") != {
        path: change.get("hash") for path, change in state.get("changes", {}).items()
    }:
        return {}
    return check


def delivery_report(state):
    """Describe the current build from saved files, checks and requirement records."""
    staged = pending(state)
    applied = {
        name: change for name, change in state["applied"].items()
        if name not in staged
    }
    lines = []
    for label, files in (("Applied", applied), ("Awaiting file review", staged)):
        if files:
            names = [name if files[name]["after"] is not None else f"{name} (removed)" for name in sorted(files)]
            suffix = f" and {len(names) - 6} more" if len(names) > 6 else ""
            lines.append(f"{label} ({len(names)}) · " + ", ".join(names[:6]) + suffix)
    if not lines:
        lines.append("No file changes recorded.")
    check = current_verification(state)
    level = check.get("level")
    if check.get("status") == "passed" and level == "runtime":
        lines.append("Runtime checks passed.")
    elif check.get("status") == "passed" and level == "static":
        lines.append("Static checks passed. Runtime acceptance remains unverified.")
    else:
        lines.append("No successful acceptance check recorded.")
    requirements = state.get("requirements") or []
    if requirements:
        accepted = sum(r["state"] == "verified" for r in requirements)
        reviewed = sum(
            r["state"] != "verified" and (r.get("review") or {}).get("status") == "satisfied"
            for r in requirements
        )
        lines.append(f"Prompt requirements · {accepted}/{len(requirements)} verified · {reviewed} more assessed as satisfied by reviewers.")
        open_items = [
            r for r in requirements if r["state"] != "verified"
            and (r.get("review") or {}).get("status") != "satisfied"
        ]
        for r in open_items[:3]:
            lines.append(f"Open acceptance · {r['id']} · {_excerpt(r['text'], 96)}")
        if len(open_items) > 3:
            lines.append(f"{len(open_items) - 3} more open. /tasks coverage shows the full list.")
    return clean("\n".join(lines))


def mission_status(state, workspace):
    ready = sum(t["state"] == "complete" for t in state["tasks"].values())
    staged = len(pending(state))
    phase = state["phase"]
    if phase == "complete":
        check = current_verification(state)
        runtime = check.get("level") == "runtime" and check.get("status") == "passed"
        phase = "Complete" if runtime else "Workflow finished · runtime acceptance unverified"
        if staged or state.get("journal"):
            phase += " · file review pending"
    lines = [
        f"{state['title']} · {workspace.name} · {phase}",
        f"{ready}/{len(state['tasks'])} steps complete · {staged} {'file' if staged == 1 else 'files'} staged · {len(state['applied'])} applied",
    ]
    if wait := _waiting(state):
        lines.append(wait)
    if phase in {"paused", "blocked", "ready"}:
        lines.append(f"Resume with /resume {state['id']}.")
    calls = state.get("usage", [])
    if calls:
        tokens = sum(
            call.get("input", 0) + call.get("output", 0) for call in calls if call.get("reported")
        )
        lines.append(f"{len(calls)} model calls · {tokens:,} reported tokens")
    return clean("\n".join(lines))


def local_status(store, root, text, pid=None):
    if len(text) > 300:
        return None
    match = STATUS.fullmatch(_phrase(text))
    if not match:
        return None
    target = next((name for name in match.groups() if name), "")
    selected = _target(store, root, pid, target)
    if selected:
        state, workspace, _ = selected
        return mission_status(state, workspace)
    return "No saved build for " + target + "." if target else "No saved builds in this workspace."


def _excerpt(body, limit):
    text = clean(" ".join(body.split()))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def project_context(store, root, parent=None):
    """Bound model context. The authoritative tasks, files and events stay in SQLite."""
    selected = _target(store, root, parent, "") if parent else _target(store, root, None, "")
    if not selected:
        return {}
    state, workspace, original = selected
    result = {
        "workspace": workspace.name,
        "mission": state["id"],
        "objective": _excerpt(original, 320),
        "status": state["phase"],
    }
    if state["changes"]:
        paths = list(state["changes"])
        result.update(staged=len(pending(state)), applied=len(state["applied"]), files=paths[:8])
        if len(paths) > 8:
            result["other_files"] = len(paths) - 8
    if wait := _waiting(state):
        result["waiting_for"] = _excerpt(wait, 360)
    check = current_verification(state)
    if check:
        evidence = check.get("evidence") or []
        detail = evidence[-1] if evidence else ""
        result["verification"] = _excerpt(
            f"{check.get('level', 'unverified')} {check.get('status', 'unknown')} · {detail}", 240
        )
    if state.get("clarifications"):
        result["decisions"] = [
            [_excerpt(item["question"], 140), _excerpt(item["answer"], 140)]
            for item in state["clarifications"][-2:]
        ]
    if parent:
        recent = store.linked_messages(parent)
        if recent:
            result["recent_questions"] = [[_excerpt(q, 180), _excerpt(a, 220)] for q, a in recent]
        notes = store.approved_notes(root)
        if notes:
            result["workspace_notes"] = [_excerpt(row[1], 160) for row in notes[:4]]
    return result
