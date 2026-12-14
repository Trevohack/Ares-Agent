"""Centralized mission-state journal service and concurrent-safe uptonow.md generator."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from ..security import clean

HIVE_JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS hive_journal(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pid TEXT NOT NULL,
    at REAL NOT NULL,
    worker_id TEXT NOT NULL,
    worker_name TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    affected_files TEXT NOT NULL DEFAULT '[]',
    actions TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '[]',
    next_steps TEXT NOT NULL DEFAULT '',
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS hive_journal_pid ON hive_journal(pid, seq);
CREATE TRIGGER IF NOT EXISTS immutable_hive_journal BEFORE UPDATE ON hive_journal
    BEGIN SELECT RAISE(ABORT, 'immutable hive journal'); END;
CREATE TRIGGER IF NOT EXISTS retain_hive_journal BEFORE DELETE ON hive_journal
    BEGIN SELECT RAISE(ABORT, 'immutable hive journal'); END;
"""


def _iso_ts(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(epoch or time.time(), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render_uptonow(
    pid: str,
    state: dict[str, Any],
    root: Path,
    prompt: str,
    journal_entries: list[dict[str, Any]] = (),  # type: ignore[assignment]
    logs: list[tuple[str, str, str]] = (),  # type: ignore[assignment]
) -> str:
    """Atomically synthesize complete human-readable uptonow.md from authoritative SQLite state."""
    from ..storage import totals_text

    hive = state.get("hive") or {}
    workers: dict[str, dict[str, Any]] = hive.get("workers") or {}
    tasks: dict[str, dict[str, Any]] = state.get("tasks") or {}
    contracts: dict[str, Any] = hive.get("interface_contracts") or {}
    assets: list[dict[str, Any]] = hive.get("assets") or []
    discoveries: list[dict[str, Any]] = hive.get("discoveries") or []
    decisions: list[dict[str, Any]] = hive.get("decisions") or []
    dep_changes: list[str] = hive.get("dependency_changes") or []
    handoffs: list[dict[str, Any]] = hive.get("handoffs") or []

    lines: list[str] = [
        f"# {state.get('title', 'ARES Mission')}",
        "",
        f"Project `{pid}` · Phase `{state.get('phase', 'ready')}` · Mode `{state.get('mode', 'AUTO')}`",
        f"Workspace: `{root}`",
        "Original request: [original.txt](original.txt)",
        "",
        "## 1. Original Project Objective",
        "",
        clean(prompt).strip()[:2000],
        "",
        "## 2. Requirement Ledger",
        "",
    ]
    for req in state.get("requirements", []):
        ev = f" · {clean(req['evidence'])}" if req.get("evidence") else ""
        lines.append(f"- `{req['id']}` [{req.get('state', 'pending')}] {clean(req['text'])}{ev}")

    lines += ["", "## 3. Architectural Decisions", ""]
    if state.get("strategy"):
        lines.append(f"- Strategy: {clean(state['strategy'])}")
    if arch_out := tasks.get("ARCHITECT", {}).get("output"):
        lines.append(f"- Architect Contract: {clean(arch_out)[:1600]}")
    for dec in decisions[-12:]:
        lines.append(f"- [{_iso_ts(dec.get('at'))}] {clean(str(dec.get('by', 'HIVE')))}: {clean(str(dec.get('summary', '')))}")
    if not state.get("strategy") and not arch_out and not decisions:
        lines.append("- Pending architectural assessment.")

    lines += ["", "## 4. Active Workers", ""]
    if workers:
        for wid, w in workers.items():
            lines.append(
                f"- **{w.get('name', wid)}** (`{wid}`) · Role `{w.get('parent_role', '')}` · "
                f"Task `{w.get('task_id', '')}` · Model `{w.get('selected_model') or 'unassigned'}` · "
                f"Complexity `{w.get('complexity_score', 0):.0f}/100` · State `{w.get('execution_state', 'QUEUED')}`"
            )
    else:
        for role, t in tasks.items():
            lines.append(f"- `{role}` · Model `{t.get('model') or 'unassigned'}` · State `{t.get('lifecycle', t.get('state', 'pending'))}`")

    lines += ["", "## 5. Task Assignments & File Ownership", ""]
    for tid, t in tasks.items():
        worker = next((w for w in workers.values() if w.get("task_id") == tid), None)
        who = f"{worker['name']} ({worker['worker_id']})" if worker else tid
        focused = ", ".join(t.get("paths") or []) or "shared/unscoped"
        scope = "references" if tid.startswith(("SPECIALIST", "ARCHITECT", "CHECK-", "REVIEW", "VERIFIER")) else "owns"
        deps = ", ".join(t.get("deps") or []) or "start"
        lines.append(
            f"- `{tid}` ({who}) [{t.get('lifecycle', t.get('state', 'pending'))}] · "
            f"after `{deps}` · {scope}: `{focused}`"
        )
        if assign := t.get("assignment"):
            lines.append(f"  - Objective: {clean(assign)[:400]}")

    lines += ["", "## 6. Completed Tasks & Current Implementation Progress", ""]
    completed = [(tid, t) for tid, t in tasks.items() if t.get("state") == "complete"]
    lines.append(f"Completed {len(completed)}/{len(tasks)} tasks · Staged files: {len(state.get('changes', {}))} · Applied files: {len(state.get('applied', {}))}.")
    for tid, t in completed:
        summary = clean(t.get("output", ""))[:400].replace("\n", " ")
        lines.append(f"- `{tid}` ({t.get('seconds', 0.0):.2f}s): {summary or 'Completed.'}")

    lines += ["", "## 7. File Ownership Map", ""]
    owner_map: dict[str, str] = {}
    for tid, t in tasks.items():
        if tid.startswith(("SPECIALIST", "ARCHITECT", "CHECK-", "REVIEW", "VERIFIER")):
            continue
        for p in t.get("paths") or []:
            owner_map[p] = tid
    for p in sorted(set(owner_map) | set(state.get("changes", {}))):
        owner = owner_map.get(p, "unassigned/shared")
        status = "applied" if p in state.get("applied", {}) else ("staged" if p in state.get("changes", {}) else "planned")
        lines.append(f"- `{p}` → `{owner}` [{status}]")
    if not owner_map and not state.get("changes"):
        lines.append("- No files assigned or staged yet.")

    lines += ["", "## 8. Interface Contracts", ""]
    if contracts:
        for name, spec in contracts.items():
            lines.append(f"- `{name}`: {clean(json.dumps(spec, ensure_ascii=False) if isinstance(spec, dict) else str(spec))[:500]}")
    else:
        lines.append("- No explicit interface contracts published yet.")

    lines += ["", "## 9. Generated Assets", ""]
    if assets:
        for asset in assets:
            lines.append(
                f"- `{asset.get('path', 'unknown')}` ({asset.get('format', '')}, {asset.get('dimensions', '')}): "
                f"{clean(str(asset.get('usage', '')))[:240]}"
            )
    else:
        lines.append("- No generated assets recorded.")

    lines += ["", "## 10. Important Discoveries", ""]
    if discoveries:
        for disc in discoveries[-15:]:
            lines.append(f"- [{_iso_ts(disc.get('at'))}] `{disc.get('worker', 'HIVE')}`: {clean(str(disc.get('text', '')))[:360]}")
    else:
        lines.append("- None recorded yet.")

    lines += ["", "## 11. Known Issues & Blockers", ""]
    issues_found = False
    if err := state.get("error"):
        lines.append(f"- Mission blocker: {clean(err)}")
        issues_found = True
    for tid, t in tasks.items():
        if fail := t.get("failure"):
            lines.append(f"- `{tid}` [{fail.get('kind', 'error')}]: {clean(fail.get('message', ''))}")
            issues_found = True
        if findings := t.get("review_findings"):
            for f in findings[:5]:
                lines.append(f"- Review finding on `{tid}`: {clean(str(f))[:260]}")
                issues_found = True
    for kind, role, body in logs:
        if kind in {"task.failed", "model.escalated", "check.failed"}:
            lines.append(f"- `{role}` · `{kind}` · {clean(body)[:240]}")
            issues_found = True
    if not issues_found:
        lines.append("- No known blockers.")

    lines += ["", "## 12. Dependency Changes", ""]
    if dep_changes:
        for dc in dep_changes[-12:]:
            lines.append(f"- {clean(dc)}")
    else:
        lines.append("- No dynamic dependency changes.")

    lines += ["", "## 13. Verification Results", ""]
    verif = state.get("verification") or {}
    if verif:
        lines.append(f"- Status: `{verif.get('status', 'unknown')}` · Level: `{verif.get('level', 'unverified')}`")
    for ev in state.get("evidence", [])[-10:]:
        lines.append(f"- {clean(str(ev))[:360]}")
    if not verif and not state.get("evidence"):
        lines.append("- Verification pending.")

    lines += ["", "## 14. Pending Work", ""]
    pending_tasks = [(tid, t) for tid, t in tasks.items() if t.get("state") != "complete"]
    if pending_tasks:
        for tid, t in pending_tasks:
            lines.append(f"- `{tid}` [{t.get('lifecycle', t.get('state', 'pending'))}] · deps: {', '.join(t.get('deps') or []) or 'none'}")
    else:
        lines.append("- All scheduled tasks completed.")

    lines += ["", "## 15. Timestamped Agent Handoffs", ""]
    combined_handoffs = list(handoffs)
    rendered = {(h.get("at"), h.get("task_id")) for h in handoffs}
    for entry in journal_entries:
        if entry.get("kind") in {"TASK_COMPLETED", "HANDOFF", "INTERFACE_DEFINED", "ASSET_READY", "REPAIR_REQUEST"} and (entry["at"], entry["task_id"]) not in rendered:
            combined_handoffs.append({
                "at": entry["at"],
                "worker": f"{entry['worker_name']} ({entry['task_id']})",
                "summary": entry["summary"],
                "files": entry.get("affected_files", []),
                "next_steps": entry.get("next_steps", ""),
            })
    if combined_handoffs:
        for h in sorted(combined_handoffs, key=lambda h: h.get("at", 0))[-20:]:
            files_str = f" · files: {', '.join(h['files'])}" if h.get("files") else ""
            next_str = f" → Next: {clean(h['next_steps'])[:180]}" if h.get("next_steps") else ""
            lines.append(f"- [{_iso_ts(h.get('at'))}] **{h.get('worker', 'Worker')}**: {clean(str(h.get('summary', '')))[:280]}{files_str}{next_str}")
    else:
        lines.append("- No handoffs recorded yet.")

    lines += [
        "",
        "## 16. Accounting & Latest Checkpoint",
        "",
        totals_text(state),
        f"Checkpoint UTC: {_iso_ts(state.get('updated'))}",
    ]
    return "\n".join(lines) + "\n"


class MissionJournalService:
    """Transactional structured journal service; single-writer regenerates uptonow.md."""

    def __init__(self, store):
        self.store = store

    def submit_update(
        self,
        pid: str,
        *,
        worker_id: str,
        worker_name: str,
        task_id: str,
        kind: str,
        summary: str,
        affected_files: list[str] | tuple[str, ...] = (),
        actions: list[str] | tuple[str, ...] = (),
        evidence: list[str] | tuple[str, ...] = (),
        next_steps: str = "",
        discoveries: list[str] | tuple[str, ...] = (),
        decisions: list[str] | tuple[str, ...] = (),
        interface_contracts: dict[str, Any] | None = None,
        assets: list[dict[str, Any]] | None = None,
        dependency_changes: list[str] | tuple[str, ...] = (),
        export_markdown: bool = True,
    ) -> int:
        now = time.time()
        clean_summary = clean(summary)[:2000]
        clean_files = [clean(str(p))[:400] for p in affected_files[:32]]
        clean_actions = [clean(str(a))[:400] for a in actions[:16]]
        clean_evidence = [clean(str(e))[:600] for e in evidence[:16]]
        clean_next = clean(next_steps)[:600]

        def apply_to_state(state: dict[str, Any]) -> None:
            hive = state.setdefault("hive", {})
            if discoveries:
                disc_list = hive.setdefault("discoveries", [])
                for d in discoveries:
                    disc_list.append({"at": now, "worker": f"{worker_name} ({task_id})", "text": clean(d)[:600]})
                del disc_list[:-50]
            if decisions:
                dec_list = hive.setdefault("decisions", [])
                for dec in decisions:
                    dec_list.append({"at": now, "by": f"{worker_name} ({task_id})", "summary": clean(dec)[:600]})
                del dec_list[:-50]
            if interface_contracts:
                contracts = hive.setdefault("interface_contracts", {})
                for k, v in interface_contracts.items():
                    contracts[clean(str(k))[:120]] = v
            if assets:
                asset_list = hive.setdefault("assets", [])
                by_path = {a.get("path"): i for i, a in enumerate(asset_list) if a.get("path")}
                for asset in assets:
                    if isinstance(asset, dict) and asset.get("path"):
                        p = clean(str(asset["path"]))
                        entry = {**asset, "path": p, "updated_at": now, "worker": worker_name}
                        if p in by_path:
                            asset_list[by_path[p]] = entry
                        else:
                            by_path[p] = len(asset_list)
                            asset_list.append(entry)
            if dependency_changes:
                dc = hive.setdefault("dependency_changes", [])
                dc.extend(clean(str(x))[:300] for x in dependency_changes)
                del dc[:-40]
            if kind in {"TASK_COMPLETED", "HANDOFF"}:
                handoffs = hive.setdefault("handoffs", [])
                handoffs.append({
                    "at": now,
                    "worker": f"{worker_name} ({task_id})",
                    "task_id": task_id,
                    "summary": clean_summary[:500],
                    "files": clean_files,
                    "next_steps": clean_next,
                })
                del handoffs[:-40]

        seq = None

        def persist(db):
            nonlocal seq
            seq = db.execute(
                """INSERT INTO hive_journal(
                    pid, at, worker_id, worker_name, task_id, kind, summary,
                    affected_files, actions, evidence, next_steps, metadata
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pid,
                    now,
                    clean(worker_id)[:64],
                    clean(worker_name)[:64],
                    clean(task_id)[:64],
                    clean(kind)[:64],
                    clean_summary,
                    json.dumps(clean_files),
                    json.dumps(clean_actions),
                    json.dumps(clean_evidence),
                    clean_next,
                    json.dumps({"has_contracts": bool(interface_contracts), "has_assets": bool(assets)}),
                ),
            ).lastrowid

        self.store.mutate(pid, f"hive.{kind.lower()}", task_id, clean_summary[:300], apply_to_state,
                          export=export_markdown, persist=persist)
        return int(seq or 0)

    def entries(self, pid: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT seq, at, worker_id, worker_name, task_id, kind, summary,
                          affected_files, actions, evidence, next_steps
                   FROM hive_journal WHERE pid=? ORDER BY seq DESC LIMIT ?""",
                (pid, limit),
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append({
                "seq": r["seq"],
                "at": r["at"],
                "worker_id": r["worker_id"],
                "worker_name": r["worker_name"],
                "task_id": r["task_id"],
                "kind": r["kind"],
                "summary": r["summary"],
                "affected_files": json.loads(r["affected_files"]),
                "actions": json.loads(r["actions"]),
                "evidence": json.loads(r["evidence"]),
                "next_steps": r["next_steps"],
            })
        return out

    def focused_view(self, pid: str, task_id: str, *, max_bytes: int = 2400) -> dict[str, Any]:
        """Return a compact, task-relevant journal slice instead of the whole growing Markdown file."""
        state, _, _ = self.store.get(pid)
        task = state.get("tasks", {}).get(task_id, {})
        deps = set(task.get("deps", ()))
        owned = set(task.get("paths", ()))
        hive = state.get("hive") or {}
        contracts = hive.get("interface_contracts") or {}
        assets = hive.get("assets") or []

        relevant_entries = []
        for entry in reversed(self.entries(pid, limit=40)):
            if (
                entry["task_id"] in deps
                or entry["task_id"] == task_id
                or entry["task_id"] == "ARCHITECT"
                or bool(owned & set(entry["affected_files"]))
            ):
                relevant_entries.append({
                    "at": _iso_ts(entry["at"]),
                    "from": f"{entry['worker_name']} ({entry['task_id']})",
                    "kind": entry["kind"],
                    "summary": entry["summary"][:280],
                    "files": entry["affected_files"][:8],
                })
            if len(relevant_entries) >= 6:
                break

        if max_bytes < 2:
            raise ValueError("Journal budget must fit an empty JSON object")
        view: dict[str, Any] = {"entries": [], "interface_contracts": {}, "assets": [], "discoveries": []}
        if len(json.dumps(view).encode()) > max_bytes:
            view.clear()
        candidates = {
            "entries": relevant_entries,
            "assets": [
                {key: a.get(key, "") for key in ("path", "format", "dimensions", "usage")}
                for a in sorted(reversed(assets), key=lambda a: a.get("path") not in owned)
                if a.get("path")
            ][:12],
            "interface_contracts": list(reversed(contracts.items())),
            "discoveries": [d["text"][:220] for d in reversed((hive.get("discoveries") or [])[-5:])],
        }
        # Rotate through sections so a long list of contracts cannot evict every asset/handoff.
        for index in range(max(map(len, candidates.values()))):
            for key, rows in candidates.items():
                if index >= len(rows):
                    continue
                value = rows[index]
                if key == "interface_contracts":
                    proposed = {**view.get(key, {}), value[0]: value[1]}
                else:
                    proposed = [*view.get(key, []), value]
                if len(json.dumps({**view, key: proposed}).encode()) <= max_bytes:
                    view[key] = proposed
        if "entries" in view:
            view["entries"].reverse()
        return view

    def full_journal(self, pid: str) -> str:
        d = self.store.directory(pid)
        path = d / "uptonow.md"
        if path.is_file():
            with FileLock(str(d / "export.lock"), timeout=5):
                return path.read_text(encoding="utf-8")
        state, root, prompt = self.store.get(pid)
        return render_uptonow(pid, state, root, prompt, self.entries(pid, limit=80), self.store.logs(pid, 50))
