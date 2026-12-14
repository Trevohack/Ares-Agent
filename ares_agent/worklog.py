"""Bounded resume snapshots and the append-only workspace worklog projection."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .security import clean, digest, private_path

HOT_LIMIT = 300
CARD_LIMIT = 60
HOT_SLOT = 384
END = re.compile(rb"(?m)^<!-- ares-worklog-end:(\d+) -->\n")
MAX_ENTRY = 4096
REFERENCE = re.compile(r"(?:W-[1-9][0-9]{0,18}|[BT]-[A-Z][A-Z0-9-]{0,48})")


def one_line(text):
    return " ".join(clean(str(text)).split())


def prefix(text, limit):
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: max(0, limit - 1)].decode("utf-8", errors="ignore").rstrip() + "~"


def task_assignment(state, role):
    task = state["tasks"].get(role, {})
    return task.get("assignment") or role


def current_blocker(state, role):
    if role == "MISSION":
        return state.get("error", "")
    task = state["tasks"].get(role, {})
    if path := task.get("pending_npm"):
        return f"Generate {path}"
    if issue := task.get("pending_workspace"):
        return issue.get("reason", "")
    if question := task.get("pending_question"):
        return question.get("prompt", "")
    return "\n".join(task.get("pending_repair", []))


def next_role(state):
    tasks = state["tasks"]
    if state["phase"] == "complete":
        return "Review results and acceptance"
    for role, task in tasks.items():
        if task["state"] != "complete" and all(
            tasks.get(dep, {}).get("state") == "complete" for dep in task["deps"]
        ):
            if role not in state.get("holds", ()):
                return role
    return next((role for role, task in tasks.items() if task["state"] != "complete"), "Verify")


def hot_summary(state, entries):
    from .memory import current_verification

    role = next_role(state)
    assignment = task_assignment(state, role)
    completed = sum(task["state"] == "complete" for task in state["tasks"].values())
    check = current_verification(state)
    works = f"{completed}/{len(state['tasks'])} tasks complete"
    if check.get("status") == "passed" and check.get("level") in {"static", "runtime"}:
        works += f", {check['level']} checks passed"
    elif check.get("status") == "failed":
        works += ", checks failed"
    elif state["phase"] == "complete":
        works += ", unverified"
    pointers = [f"{r}=W-{seq}" for seq, r, _ in entries[:3]]
    blockers = [f"B-{r}" for r in (*state["tasks"], "MISSION") if current_blocker(state, r)]
    title = prefix(one_line(state["title"]), 68)
    lines = [
        f"Goal: {title} | {state['phase']}",
        f"Works: {works}",
        f"Next: {role}",
        f"Open: {', '.join(blockers[:3]) or 'none'}"
        + (f" (+{len(blockers) - 3})" if len(blockers) > 3 else ""),
        f"Work: {', '.join(pointers) or 'none'}",
    ]
    if assignment != role:
        lines[2] = f"Next: {assignment}" if "\n" not in assignment else f"Next: {role} (T-{role})"
        if len(json.dumps("\n".join(lines), ensure_ascii=False).encode()) > HOT_LIMIT:
            lines[2] = f"Next: {role} (T-{role})"
    # Encoded UTF-8 bytes are a conservative ceiling for byte-pair tokenizers.
    while len(json.dumps("\n".join(lines), ensure_ascii=False).encode()) > HOT_LIMIT:
        if pointers:
            pointers.pop()
            lines[4] = f"Work: {', '.join(pointers) or 'none'}"
        elif len(blockers) > 1:
            blockers.pop()
            lines[3] = f"Open: {blockers[0]} (others on disk)"
        else:
            lines[0] = f"Goal: {state['phase']}"
            break
    return "\n".join(lines)


def cold_entry(seq, role, state, body, changed):
    handle = f"W-{seq}"
    task = state["tasks"][role]
    original = clean(body)
    summary = prefix(one_line(original), 640)
    card = prefix(f"{role} {summary} [{handle}]", CARD_LIMIT)
    suffix = f" [{handle}]"
    if not card.endswith(suffix):
        card = prefix(f"{role} {summary}", CARD_LIMIT - len(suffix)) + suffix
    assignment = prefix(one_line(task_assignment(state, role)), 440)
    # A resumed task can have earlier staged batches outside this commit's diff.
    paths = (task.get("handoff") or {}).get("files") or changed or task.get("paths", ())
    files = prefix(", ".join(one_line(path) for path in paths), 600)
    tested = role == "VERIFIER" and task.get("state") == "complete"
    lines = [
        f"### [{handle}] {role} · {assignment}",
        summary or "Task completed.",
        f"Files: {files}" if files else "Files: none recorded.",
        "Verification: "
        + (prefix(one_line(original), 440) if tested else "See verifier checkpoint."),
        f"Full log: `ares_retrieve {handle}`.",
    ]
    if tested and "Sandbox pytest exited" in original:
        lines.insert(
            -1, "Reverify: `python -m pytest -q -p no:cacheprovider` in the configured sandbox."
        )
    return "\n".join(lines), card, original


def project_file(root, home):
    """Yield only the standard generated file name in the recorded workspace."""
    path = Path(root) / "UPTONOW.md"
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        return None
    if private_path(path.resolve()):
        return None
    # Case-sensitive platforms can have an existing lowercase authored file.
    alternate = path.with_name("uptonow.md")
    if not path.exists() and (alternate.exists() or alternate.is_symlink()):
        return None
    return (
        path,
        f"# UPTONOW.md\n<!-- ares-worklog:{digest(str(home).encode())[:16]} -->\n\n".encode(),
    )


def write_project_file(root, home, hot, entries_after):
    """Append complete records before updating the fixed-size hot slot in place."""
    from .storage import atomic_text

    target = project_file(root, home)
    if target is None:
        return
    path, header = target
    slot = hot.encode().ljust(HOT_SLOT, b" ")
    if not path.exists():
        initial = header + b" " * HOT_SLOT + b"\n\n## Cold worklog\n\n<!-- ares-worklog-end:0 -->\n"
        try:
            atomic_text(path, initial.decode(), create_only=True)
        except FileExistsError:
            pass
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        return
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "r+b") as file:
        opened = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
            or file.read(len(header)) != header
        ):
            return
        existing_slot = file.read(HOT_SLOT)
        if len(existing_slot) != HOT_SLOT or file.read(19) != b"\n\n## Cold worklog\n\n":
            return
        file.seek(max(0, opened.st_size - MAX_ENTRY))
        offset = file.tell()
        tail = file.read(MAX_ENTRY)
        matches = list(END.finditer(tail))
        if not matches:
            return
        last = matches[-1]
        file.seek(offset + last.end())
        changed = False
        if file.tell() != opened.st_size:
            remainder = tail[last.end() :]
            prefix = b"\n### [W-"
            if not (remainder.startswith(prefix) or prefix.startswith(remainder)):
                return
            file.truncate()  # Recover an interrupted append, preserving complete records.
            changed = True
        for seq, entry in entries_after(int(last[1])):
            block = f"\n{entry}\n\n<!-- ares-worklog-end:{seq} -->\n".encode()
            if len(block) > MAX_ENTRY:
                raise ValueError("Worklog entry exceeded its stored size bound")
            file.write(block)
            changed = True
        if changed:
            file.flush()
            os.fsync(file.fileno())
        if existing_slot != slot:
            file.seek(len(header))
            file.write(slot)
            file.flush()
            os.fsync(file.fileno())
