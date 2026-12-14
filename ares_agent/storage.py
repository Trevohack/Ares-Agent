"""SQLite is authoritative. Each mutation and its history entry share a transaction."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout

from .apps import SCHEMA as APP_SCHEMA
from .hive.bus import HIVE_BUS_SCHEMA
from .hive.journal import HIVE_JOURNAL_SCHEMA, MissionJournalService, render_uptonow
from .hive.learning import HIVE_LEARNING_SCHEMA
from .learning import SCHEMA, brief
from .plugins import SCHEMA as PLUGIN_SCHEMA
from .plugins import migrate as migrate_plugins
from .security import PRIVATE_DIRECTORIES, clean, digest
from .settings import DEFAULT_RUN_SECONDS
from .skills import SCHEMA as SKILL_SCHEMA
from .worklog import (
    REFERENCE,
    cold_entry,
    current_blocker,
    hot_summary,
    project_file,
    task_assignment,
    write_project_file,
)


def atomic_text(path, body, retry=False, *, create_only=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if create_only:
            # Publish the fully written file without replacing a destination that appeared.
            if os.name == "nt":
                os.rename(name, path)
            else:
                os.link(name, path)
            return
        for attempt in range(5):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if not retry or attempt == 4:
                    raise
                time.sleep(0.025 * 2**attempt)
    finally:
        Path(name).unlink(missing_ok=True)


def requirements(text, offset=0):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return [
        {
            "id": f"REQ-{i + offset:03d}",
            "text": line,
            "accept": line,
            "state": "pending",
            "evidence": "",
        }
        for i, line in enumerate(lines, 1)
    ]


class Store:
    def __init__(self, home):
        self.home = Path(home).resolve()
        PRIVATE_DIRECTORIES.add(self.home)
        self.home.mkdir(exist_ok=True, parents=True)
        self.db = self.home / "projects.sqlite3"
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,workspace TEXT NOT NULL,original TEXT NOT NULL,state TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS immutable_prompt BEFORE UPDATE OF original ON projects BEGIN SELECT RAISE(ABORT,'immutable prompt'); END;
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,pid TEXT NOT NULL,at REAL NOT NULL,kind TEXT NOT NULL,role TEXT NOT NULL,body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS project_events ON events(pid,seq);
            CREATE TRIGGER IF NOT EXISTS immutable_events BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'immutable history'); END;
            CREATE TRIGGER IF NOT EXISTS retain_events BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'immutable history'); END;
            CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY,pid TEXT NOT NULL,at REAL NOT NULL,state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS lessons(id TEXT PRIMARY KEY,workspace TEXT NOT NULL,body TEXT NOT NULL,enabled INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS tool_results(pid TEXT NOT NULL, handle TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(pid,handle));
            CREATE TABLE IF NOT EXISTS worklog(seq INTEGER PRIMARY KEY,pid TEXT NOT NULL,workspace TEXT NOT NULL,role TEXT NOT NULL,entry TEXT NOT NULL,card TEXT NOT NULL,original TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS project_worklog ON worklog(pid,seq);
            CREATE INDEX IF NOT EXISTS workspace_worklog ON worklog(workspace,seq);
            CREATE TRIGGER IF NOT EXISTS immutable_worklog BEFORE UPDATE ON worklog BEGIN SELECT RAISE(ABORT,'immutable worklog'); END;
            CREATE TRIGGER IF NOT EXISTS retain_worklog BEFORE DELETE ON worklog BEGIN SELECT RAISE(ABORT,'immutable worklog'); END;
            """)
            conn.executescript(SCHEMA)
            conn.executescript(PLUGIN_SCHEMA)
            migrate_plugins(conn)
            conn.executescript(APP_SCHEMA)
            conn.executescript(SKILL_SCHEMA)
            conn.executescript(HIVE_JOURNAL_SCHEMA)
            conn.executescript(HIVE_BUS_SCHEMA)
            conn.executescript(HIVE_LEARNING_SCHEMA)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def directory(self, pid):
        if not re.fullmatch("[0-9a-f]{16}", pid):
            raise ValueError("Invalid project ID")
        return self.home / "projects" / pid

    def create(self, root, prompt, title, plan, category, cfg, strategy, *, parent_project=None, apps=(), assignments=None, hive_meta=None):
        from .memory import project_context

        root = Path(root).resolve()
        prompt = clean(prompt)
        if not prompt.strip() or len(prompt) > 150_000:
            raise ValueError("Prompt must contain 1–150000 characters")
        pid = uuid4().hex[:16]
        d = self.directory(pid)
        d.mkdir(parents=True)
        state = {
            "id": pid,
            "title": clean(title)[:100],
            "mode": cfg.mode,
            "only_model": cfg.only_model,
            "base_model": cfg.base_model,
            "access_mode": cfg.access_mode,
            "allowed": cfg.project_providers(),
            "routes": {
                c.name: [c.protocol, c.endpoint]
                for c in cfg.connections
                if c.name in cfg.project_providers()
            },
            "strategy": strategy,
            "response_style": cfg.response_style,
            "category": category,
            "phase": "ready",
            "stop": False,
            "created": time.time(),
            "updated": time.time(),
            "requirements": requirements(prompt),
            "revisions": [],
            "tasks": {
                r: {"deps": deps, "state": "pending", "output": "", "model": "", "seconds": 0.0,
                    **(assignments or {}).get(r, {})}
                for r, deps in plan
            },
            "changes": {},
            "applied": {},
            "error": "",
            "usage": [],
            "evidence": [],
            "journal": None,
            "budget": cfg.budget,
            "tokens": cfg.tokens,
            "budget_format": 2,
            "seconds": cfg.seconds,
            "time_scope": "run" if cfg.seconds == DEFAULT_RUN_SECONDS else "mission",
            "elapsed": 0.0,
            "hive": hive_meta if hive_meta is not None else {},
        }
        if parent_project:
            parent, workspace, _ = self.get(parent_project)
            if workspace != root or parent["category"] != "development":
                raise ValueError("Project conversation must share its development workspace")
            state["parent_project"] = parent_project
        if apps:
            state["apps"] = list(apps)
        if parent_project or category == "development":
            memory = project_context(self, root, parent_project)
            if memory:
                state["project_memory"] = memory
        with self.connect() as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?)",
                (pid, str(root), prompt, json.dumps(state)),
            )
            self.event(db, pid, "project.created", "ORCHESTRATOR", state["title"])
            self.event(db, pid, "strategy.selected", "ORCHESTRATOR", strategy)
        atomic_text(d / "original.txt", prompt)
        self.export(pid)
        return pid

    @staticmethod
    def event(db, pid, kind, role, body):
        return db.execute(
            "INSERT INTO events(pid,at,kind,role,body) VALUES(?,?,?,?,?)",
            (pid, time.time(), kind, role, clean(body)[:12000]),
        ).lastrowid

    @staticmethod
    def decode_state(db, pid, raw):
        state = json.loads(raw)
        if state.get("budget_format", 1) == 1:
            if (
                state["tokens"] == 120000
                and not db.execute(
                    "SELECT 1 FROM events WHERE pid=? AND kind='budget.updated' AND role='USER' AND body='tokens' LIMIT 1",
                    (pid,),
                ).fetchone()
            ):
                state["tokens"] = None
            state["budget_format"] = 2
        if "time_scope" not in state:
            explicit = db.execute(
                "SELECT 1 FROM events WHERE pid=? AND kind='budget.updated' AND role='USER' AND body='seconds' LIMIT 1",
                (pid,),
            ).fetchone()
            state["time_scope"] = (
                "run" if state["seconds"] == DEFAULT_RUN_SECONDS and not explicit else "mission"
            )
        return state

    def mutate(self, pid, kind, role, body, fn=None, export=True, *, persist=None):
        """Commit state, event and optional related database rows together."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,workspace FROM projects WHERE id=?", (pid,)).fetchone()
            if not row:
                raise ValueError("Unknown project")
            state = self.decode_state(db, pid, row[0])
            record = (
                kind == "task.completed"
                and role in state["tasks"]
                and state["category"] == "development"
            )
            previous = dict(state["changes"]) if record or export else {}
            if fn:
                fn(state)
            if persist:
                persist(db)
            from .hive.workers import sync_workers
            from .recovery import sync_lifecycle

            sync_lifecycle(state, kind, role, body)
            sync_workers(state)
            state["updated"] = time.time()
            db.execute("UPDATE projects SET state=? WHERE id=?", (json.dumps(state), pid))
            seq = self.event(db, pid, kind, role, body)
            if kind == "task.completed":
                repair_for = state["tasks"].get(role, {}).get("repair_for")
                db.execute(
                    "UPDATE failure_cases SET remedy=? WHERE pid=? AND role IN (?,?) AND remedy=''",
                    (brief(body, 180) or "Task completed", pid, role, repair_for),
                )
            if (
                state["phase"] == "complete" and kind == "checkpoint.saved"
                and state.get("verification", {}).get("status") == "passed"
                and state.get("verification", {}).get("level") == "runtime"
            ):
                db.execute("UPDATE failure_cases SET verified=1 WHERE pid=? AND remedy<>''", (pid,))
            if record and state["tasks"][role]["state"] == "complete":
                from .token_config import load_token_policy

                if load_token_policy(Path(row["workspace"])).uptonow:
                    changed = sorted(
                        path
                        for path in previous.keys() | state["changes"].keys()
                        if previous.get(path) != state["changes"].get(path)
                    )
                    entry, card, original = cold_entry(seq, role, state, body, changed)
                    db.execute(
                        "INSERT INTO worklog VALUES(?,?,?,?,?,?,?)",
                        (seq, pid, row["workspace"], role, entry, card, original),
                    )
        if export:
            self.export(pid, draft=previous != state["changes"])
        return state

    def get(self, pid):
        with self.connect() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            if not row:
                raise ValueError("Unknown project")
            return self.decode_state(db, pid, row["state"]), Path(row["workspace"]), row["original"]

    def worker_controls(self, pid):
        """Read the scheduler controls without deserializing staged files or provider history."""
        with self.connect() as db:
            row = db.execute(
                """SELECT json_extract(state,'$.stop'), json_extract(state,'$.holds'),
                          json_extract(state,'$.hive.max_workers'), json_extract(state,'$.hive.topology')
                     FROM projects WHERE id=?""", (pid,),
            ).fetchone()
        if row is None:
            raise ValueError("Unknown project")
        return bool(row[0]), tuple(json.loads(row[1] or "[]")), row[2], row[3]

    def history(self, workspace, query=""):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,json_extract(state,'$.title'),json_extract(state,'$.phase') FROM projects WHERE workspace=? AND json_extract(state,'$.parent_project') IS NULL AND instr(lower(json_extract(state,'$.title')||id),lower(?))>0 ORDER BY json_extract(state,'$.updated') DESC LIMIT 100",
                (str(Path(workspace).resolve()), query),
            )
            return [tuple(r) for r in rows]

    def development_history(self, workspace, *, include_nested=False):
        root = str(Path(workspace).resolve())
        prefix = root.rstrip(os.sep) + os.sep if include_nested else ""
        with self.connect() as db:
            return [
                tuple(row)
                for row in db.execute(
                    """SELECT id,json_extract(state,'$.title'),workspace FROM projects
                    WHERE json_extract(state,'$.category') = 'development'
                    AND (workspace = ? OR (? <> '' AND instr(workspace, ?) = 1))
                    ORDER BY json_extract(state,'$.updated') DESC LIMIT 200""",
                    (root, prefix, prefix),
                )
            ]

    def linked_messages(self, pid):
        with self.connect() as db:
            rows = db.execute(
                """SELECT original,json_extract(state,'$.tasks.ASSISTANT.output') FROM projects
                WHERE json_extract(state,'$.parent_project') = ? AND json_extract(state,'$.phase') = 'complete'
                ORDER BY json_extract(state,'$.updated') DESC LIMIT 2""",
                (pid,),
            )
            return [tuple(row) for row in rows][::-1]

    def search_mission(self, pid, query):
        with self.connect() as db:
            rows = db.execute(
                """SELECT role,body FROM events
                WHERE pid IN (SELECT id FROM projects WHERE id = ? OR json_extract(state,'$.parent_project') = ?)
                AND kind IN ('prompt.revised', 'task.completed', 'checkpoint.saved')
                AND instr(lower(body), lower(?)) > 0
                ORDER BY seq DESC LIMIT 10""",
                (pid, pid, query),
            )
            return [tuple(row) for row in rows]

    def approved_notes(self, workspace):
        with self.connect() as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT id,body FROM lessons WHERE workspace=? AND enabled=1 ORDER BY rowid DESC",
                    (str(Path(workspace).resolve()),),
                )
            ]

    def logs(self, pid, limit=50):
        with self.connect() as db:
            return [
                tuple(r)
                for r in db.execute(
                    "SELECT kind,role,body FROM events WHERE pid=? ORDER BY seq DESC LIMIT ?",
                    (pid, limit),
                )
            ][::-1]

    def last_response(self, pid):
        with self.connect() as db:
            return db.execute(
                "SELECT role,body FROM events WHERE pid=? AND kind='task.completed' "
                "AND role<>'VERIFIER' ORDER BY seq DESC LIMIT 1",
                (pid,),
            ).fetchone()

    def terminal_turns(self, pid):
        with self.connect() as db:
            return db.execute(
                "SELECT role, substr(body,1,1800) FROM events "
                "WHERE pid=? AND kind='task.completed' ORDER BY seq",
                (pid,),
            ).fetchall()

    def export(self, pid, *, draft=False):
        d = self.directory(pid)
        with FileLock(str(d / "export.lock"), timeout=15):
            s, root, prompt = self.get(pid)
            if draft or s["changes"] and not (d / "draft.json").exists():
                payload = {name: change["after"] for name, change in s["changes"].items()}
                atomic_text(
                    d / "draft.json",
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    retry=True,
                )
            if not (d / "original.txt").exists():
                atomic_text(d / "original.txt", prompt)
            journal_entries = MissionJournalService(self).entries(pid, limit=80)
            rendered = render_uptonow(pid, s, root, prompt, journal_entries, self.logs(pid, 50))
            atomic_text(d / "uptonow.md", rendered, retry=True)
            atomic_text(d / "requirements.json", json.dumps({
                "original_request": prompt,
                "revisions": s["revisions"],
                "requirements": s["requirements"],
                "decisions": s.get("clarifications", []),
                "verification": s.get("verification", {}),
            }, ensure_ascii=False, indent=2) + "\n", retry=True)
            self.export_worklog(s, root)

    def _worklog_entries(self, pid):
        with self.connect() as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT seq,role,card FROM worklog WHERE pid=? ORDER BY seq DESC LIMIT 3",
                    (pid,),
                )
            ]

    def worklog_context(self, pid, state=None, *, mode="hot", max_tokens=1500):
        """Return a small orientation without opening the root Markdown file."""
        state = self.get(pid)[0] if state is None else state
        records = self._worklog_entries(pid)
        context = {"hot": hot_summary(state, records)}
        if (
            len(json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode())
            > max_tokens
        ):
            return {}
        if mode == "full" and records:
            for _, _, card in reversed(records):
                extended = {**context, "recent": [*context.get("recent", ()), card]}
                if (
                    len(json.dumps(extended, ensure_ascii=False, separators=(",", ":")).encode())
                    > max_tokens
                ):
                    break
                context = extended
        return context

    def recall_worklog(self, pid, handle):
        if not isinstance(handle, str) or not REFERENCE.fullmatch(handle):
            raise ValueError("Unknown worklog reference")
        kind, _, key = handle.partition("-")
        if kind == "W":
            seq = int(key)
            if seq > 2**63 - 1:
                raise ValueError("Unknown worklog reference")
            with self.connect() as db:
                row = db.execute(
                    "SELECT original FROM worklog WHERE pid=? AND seq=?",
                    (pid, seq),
                ).fetchone()
            if row:
                return row[0]
        else:
            state = self.get(pid)[0]
            if kind == "T" and key in state["tasks"]:
                return task_assignment(state, key)
            if kind == "B" and (body := current_blocker(state, key)):
                return body
        raise ValueError("Unknown worklog reference for this mission")

    def export_worklog(self, state, root):
        from .token_config import load_token_policy

        if state["category"] != "development":
            return
        policy = load_token_policy(root)
        if not (policy.uptonow and policy.configured):
            return
        lock = self.home / f"worklog-{digest(os.path.normcase(str(root)).encode())}.lock"

        def after(seq):
            with self.connect() as db:
                yield from db.execute(
                    "SELECT seq,entry FROM worklog WHERE workspace=? AND seq>? ORDER BY seq",
                    (str(root), seq),
                )

        # UPTONOW is a projection. A read-only or locked folder cannot block a mission.
        try:
            if project_file(root, self.home):
                with FileLock(str(lock), timeout=1):
                    hot = hot_summary(state, self._worklog_entries(state["id"]))
                    write_project_file(root, self.home, hot, after)
        except (OSError, Timeout):
            pass

    def snapshot(self, pid):
        sid = uuid4().hex[:12]
        with self.connect() as db:
            db.execute(
                "INSERT INTO snapshots SELECT ?,id,?,state FROM projects WHERE id=?",
                (sid, time.time(), pid),
            )
        self.mutate(pid, "checkpoint.saved", "USER", sid)
        return sid

    def stats(self):
        with self.connect() as db:
            rows = db.execute("""SELECT json_extract(j.value,'$.model') model, COUNT(*) calls,
                SUM(CASE WHEN json_extract(j.value,'$.status')='interrupted' THEN 1 ELSE 0 END) failed,
                AVG(json_extract(j.value,'$.elapsed')) latency FROM projects,json_each(projects.state,'$.usage') j GROUP BY model""")
            stats = {r["model"]: dict(r) for r in rows}
            outcomes = db.execute("""SELECT json_extract(j.value,'$.model') model,
                json_extract(j.value,'$.role_family') family, COUNT(*) samples,
                SUM(json_extract(j.value,'$.accepted')=0) rejected
                FROM projects,json_each(projects.state,'$.usage') j
                WHERE json_extract(j.value,'$.accepted') IS NOT NULL GROUP BY model, family""")
            for row in outcomes:
                stats[row["model"]].setdefault("roles", {})[row["family"]] = (
                    row["samples"],
                    row["rejected"],
                )
            return stats

    def save_tool_result(self, pid, body):
        handle = digest(body.encode())
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO tool_results VALUES(?,?,?)", (pid, handle, body))
        return handle

    def recall_tool_result(self, pid, handle):
        with self.connect() as db:
            row = db.execute(
                "SELECT body FROM tool_results WHERE pid=? AND handle=?", (pid, handle)
            ).fetchone()
        if not row or digest(row[0].encode()) != handle:
            raise ValueError("No matching tool output in this project")
        return row[0]

    def training_samples(self, exclude):
        # Only numeric telemetry and routing labels enter the fitted model.
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT j.value FROM projects p,json_each(p.state,'$.usage') j
                WHERE p.id != ? AND json_extract(j.value,'$.reported') = 1
                  AND json_extract(j.value,'$.status') = 'ok'
                ORDER BY json_extract(j.value,'$.at') DESC LIMIT 512
            """,
                (exclude,),
            )
            return [json.loads(row[0]) for row in rows][::-1]


def totals_text(s):
    usage = s["usage"]
    actual = sum(u.get("input", 0) + u.get("output", 0) for u in usage if u.get("reported"))
    unreported = sum(not u.get("reported", False) for u in usage)
    total = f"{len(usage)} calls | {actual:,} reported tokens | {unreported} unreported | "
    if usage and all(u.get("billing") == "codex" for u in usage):
        return total + "Codex account usage"
    cost = sum(u.get("cost") or 0 for u in usage)
    unknown = any(u.get("cost") is None for u in usage)
    return total + (
        f"\u2265 \u0024{cost:.4f} estimated (incomplete)"
        if unknown
        else f"\u0024{cost:.4f} estimated"
    )
