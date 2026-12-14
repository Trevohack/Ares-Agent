"""Single-writer change proposals with durable write-ahead intent and conflict checks."""

from __future__ import annotations

import difflib

from filelock import FileLock

from .events import Decision
from .security import (
    NPM_LOCK_LIMIT,
    WorkspaceIssue,
    check_text,
    digest,
    path_for,
    read_text,
    review_new_path,
)
from .storage import atomic_text


class SourceReadRequired(WorkspaceIssue):
    def __init__(self, names):
        self.names = tuple(names)
        super().__init__(", ".join(self.names), "Read current file versions before editing them")


def current(root, name):
    path = path_for(root, name)
    return read_text(root, name) if path.exists() else (None, None)


def expand_patches(root, patches, prior):
    """Exact source hash plus unique old span; all edits stage or none do."""
    if not isinstance(patches, list) or len(patches) > 32:
        raise WorkspaceIssue("patches", "Provide at most 32 exact patches")
    outputs, hashes = {}, {}
    for patch in patches:
        if not isinstance(patch, dict) or set(patch) != {"path", "sha256", "old", "new"} or not all(
            isinstance(v, str) for v in patch.values()
        ):
            raise WorkspaceIssue("patches", "Each patch needs path, sha256, old and new strings")
        name = patch["path"].replace("\\", "/").removeprefix("./")
        base, disk_hash = current(root, name)
        body = prior[name]["after"] if name in prior else base
        if body is None or digest(body.encode()) != patch["sha256"]:
            raise WorkspaceIssue(name, "Patch source changed; read its current version")
        hashes[name] = disk_hash
        body = outputs.get(name, body)
        if not patch["old"] or body.count(patch["old"]) != 1:
            raise WorkspaceIssue(name, "Patch old text must match exactly once")
        outputs[name] = body.replace(patch["old"], patch["new"], 1)
    return [{"path": name, "content": body} for name, body in outputs.items()], hashes


def proposal(root, raw, hashes, prior, *, generated_lock=False):
    if not isinstance(raw, list) or len(raw) > 32:
        raise ValueError("Expected at most 32 file proposals")
    changes = dict(prior)
    seen = set()
    unread = []
    for item in raw:
        name, after = item["path"], item["content"]
        limit = (
            NPM_LOCK_LIMIT
            if generated_lock and len(raw) == 1 and name.split("/")[-1] == "package-lock.json"
            else 150_000
        )
        if after is not None and (not isinstance(after, str) or len(after.encode()) > limit):
            raise WorkspaceIssue(name, f"Use a UTF-8 text file under {limit:,} bytes")
        if after is not None:
            check_text(name, after)
        if name.casefold() in seen:
            raise WorkspaceIssue(name, "Duplicate proposed path")
        seen.add(name.casefold())
        before, oldhash = current(root, name)
        if (
            before is not None
            and hashes.get(name) != oldhash
            and not (name in prior and prior[name]["base"] == oldhash)
        ):
            unread.append(name)
            continue
        if before == after:
            changes.pop(name, None)
            continue
        diff = "".join(
            difflib.unified_diff(
                (before or "").splitlines(keepends=True),
                (after or "").splitlines(keepends=True),
                "a/" + name if before is not None else "/dev/null",
                "b/" + name if after is not None else "/dev/null",
            )
        )
        changes[name] = {
            "before": before,
            "base": oldhash,
            "after": after,
            "hash": digest(after.encode()) if after is not None else None,
            "diff": diff,
        }
    if unread:
        raise SourceReadRequired(unread)
    return changes


def pending(state):
    return {
        name: change
        for name, change in state["changes"].items()
        if state["applied"].get(name) != change
    }


def review_decision(changes, journal):
    if journal:
        return Decision(
            "Recover file operation", "\n".join(journal["files"]), ("Recover", "Keep staged")
        )
    rows = [
        f"{'Delete' if c['after'] is None else 'Create' if c['before'] is None else 'Overwrite'}  {name}"
        for name, c in sorted(changes.items())
    ]
    diff = "\n".join(c["diff"] for _, c in sorted(changes.items()))
    show = diff[:30000]
    if len(show) < len(diff):
        show += "\n\nFull diff is available with /diff."
    return Decision(
        "Apply reviewed changes?", "\n".join(rows) + "\n\n" + show, ("Apply changes", "Keep staged")
    )


class Changes:
    def __init__(self, store):
        self.store = store

    def transfer(self, pid, action, selected=None, *, reviewed=None):
        _, root, _ = self.store.get(pid)
        lock = self.store.home / ("workspace-" + digest(str(root).casefold().encode()) + ".lock")
        applying = action in {"apply", "auto", "publish"}
        with FileLock(str(lock), timeout=5):
            s, _, _ = self.store.get(pid)
            if action == "publish" and s.get("access_mode") != "full":
                raise ValueError("Full workspace access is required to publish all changes")
            if s["journal"]:
                if action in {"auto", "publish"} and s["journal"]["action"] != action:
                    raise ValueError("A manual file operation needs recovery")
                self._finish(pid, root, s["journal"], recovering=True)
                return (
                    "Recovered interrupted file operation. Inspect /diff before another operation."
                )
            if applying and s["phase"] != "complete":
                raise ValueError("Verification must complete before applying changes")
            source = pending(s) if applying else s["applied"]
            if action == "auto":
                source = {
                    n: c
                    for n, c in source.items()
                    if c["base"] is None and c["after"] is not None and not review_new_path(n)
                }
            names = [selected] if selected else list(source)
            if reviewed is not None and reviewed != {n: source.get(n) for n in names}:
                raise ValueError("The proposal changed after review. Open a new approval.")
            operations = {}
            conflicts = []
            for name in names:
                if name not in source:
                    raise ValueError("Unknown changed file")
                c = source[name]
                before, after = (c["base"], c["after"]) if applying else (c["hash"], c["before"])
                if action == "auto":
                    try:
                        if path_for(root, name).exists():
                            continue
                    except ValueError:
                        continue
                elif current(root, name)[1] != before:
                    if action == "publish":
                        conflicts.append(name)
                        continue
                    raise ValueError(f"Conflict: {name} has changed")
                operations[name] = {"expected": before, "body": after, "change": c}
            if not operations:
                return (
                    "Workspace conflicts need review: " + ", ".join(conflicts)
                    if conflicts
                    else "No changes selected."
                )
            journal = {"action": action, "files": operations}
            self.store.mutate(
                pid,
                "tool.started",
                "ARES" if action in {"auto", "publish"} else "USER",
                action,
                lambda s: s.update(journal=journal),
            )
            count = self._finish(pid, root, journal)
            if action == "auto":
                return f"Automatically applied {count} new file(s)."
            if action == "publish":
                message = f"Published {count} verified file change(s) with full workspace access."
                if conflicts or count != len(operations):
                    message += " Remaining workspace conflicts need review."
                return message
            return f"{action.title()} completed for {count} file(s)."

    def _finish(self, pid, root, journal, *, recovering=False):
        automatic = journal["action"] == "auto"
        background = automatic or journal["action"] == "publish"
        finished = {}
        for name, op in journal["files"].items():
            if automatic and review_new_path(name):
                continue
            try:
                path = path_for(root, name)
                if automatic and not recovering and path.exists():
                    continue
                h = current(root, name)[1]
            except ValueError:
                if background:
                    continue
                raise
            target = digest(op["body"].encode()) if op["body"] is not None else None
            if h == target:
                finished[name] = op
                continue
            if h != op["expected"]:
                if background:
                    continue
                raise ValueError(f"Conflict while recovering {name}. Original bytes preserved.")
            if op["body"] is None:
                path.unlink()
            else:
                try:
                    atomic_text(path, op["body"], create_only=op["expected"] is None)
                except FileExistsError:
                    if background:
                        continue
                    raise
            finished[name] = op

        def finalize(s):
            for name, op in finished.items():
                if journal["action"] in {"apply", "auto", "publish"}:
                    s["applied"][name] = op["change"]
                else:
                    s["applied"].pop(name, None)
            s["journal"] = None

        self.store.mutate(
            pid,
            "tool.completed",
            "ARES" if automatic or journal["action"] == "publish" else "USER",
            journal["action"],
            finalize,
        )
        return len(finished)

    def restore(self, pid, sid):
        import json

        with self.store.connect() as db:
            row = db.execute(
                "SELECT state FROM snapshots WHERE pid=? AND id=?", (pid, sid)
            ).fetchone()
        if not row:
            raise ValueError("Snapshot not found")
        old = json.loads(row[0])
        s, _, _ = self.store.get(pid)
        if s["journal"] or old["applied"] != s["applied"]:
            raise ValueError("Undo intervening workspace changes before restoring this snapshot")

        def reset(state):
            preserved = {
                k: state[k]
                for k in (
                    "usage",
                    "elapsed",
                    "budget",
                    "tokens",
                    "seconds",
                    "time_scope",
                    "allowed",
                )
            }
            state.update(old, **preserved)
            state.update(stop=False, phase="paused")

        self.store.mutate(pid, "checkpoint.restored", "USER", sid, reset)
