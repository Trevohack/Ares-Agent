"""Coordinates interactive requests, durable workers and terminal display."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
from filelock import FileLock, Timeout
from rich.text import Text
from textual.widgets import RichLog

from . import __version__
from .apps import CATALOG as APP_CATALOG
from .apps import Apps, app_spec, describe
from .apps import linked as linked_apps
from .apps import validate as validate_app_read
from .changes import Changes, pending, review_decision
from .commands import COMMANDS
from .context import inventory
from .domain import Mode
from .efficiency import styles
from .engine import Engine, InputRequired, board, unbuilt_legacy_project
from .events import Bus, Decision, Kind
from .learning import RULES, Learning
from .local_answers import cheap_reply as local_reply
from .local_router import LocalUsageModel
from .memory import (
    continue_mission,
    current_verification,
    delivery_report,
    local_status,
    mission_status,
    project_context,
)
from .plugins import CATALOG, installed_source
from .plugins import install as install_plugin
from .plugins import lookup as lookup_plugin
from .plugins import set_enabled as set_plugin_enabled
from .plugins import status as plugin_status
from .providers import ProviderError, Transport
from .routing import assess, plan
from .security import clean
from .settings import DEFAULT_RUN_SECONDS, bounded
from .storage import requirements, totals_text
from .token_metrics import estimate_tokens
from .toolbox import TOOLS, Toolbox


class Controller:
    badge = "LIVE"

    def __init__(self, store, cfg, root, pid=None, transport=None):
        self.store, self.cfg, self.root, self.pid = store, cfg, Path(root).resolve(), pid
        self.workspace_base = self.root
        self.transport = transport
        self.app = None
        self.work = None
        self.side = None
        self.tool_run = None
        self.worker = None
        self.subtask = None
        self.pending = None
        self.confirm = None
        self.approval_task = None
        self.decision_lock = asyncio.Lock()
        self.partial = ""
        self.state = None
        self.last_refresh = 0.0
        self.visible_changes = {}
        self.displayed_state = None
        self.cached_status = ""
        self.cached_team = ""

    def attach(self, app):
        self.app = app
        self.render_dashboard()
        if self.pid:
            self.select(self.pid)
            if (
                self.state["phase"] != "complete"
                or self.state.get("auto_pending")
                or pending(self.state)
            ):
                try:
                    with self.idle_lock():
                        pass
                except ValueError:
                    pass
                else:
                    self.start(self.pid)

    def render_dashboard(self):
        recents = self.store.history(self.root)
        c = self.cfg
        active_providers = c.project_providers()
        providers = ["PROVIDERS / CONFIGURED"] + [
            ("● " if p.approved else "○ ")
            + p.name
            + (
                "  selected"
                if active_providers == [p.name]
                else "  approved"
                if p.approved
                else "  disabled"
            )
            for p in c.connections
        ]
        if not c.connections:
            providers.append("○ No providers · /connect")
        rows = [
            ("WORKSPACE", self.root.name),
            ("SESSION", "New mission"),
            ("DIRECTORY", str(self.root)),
            ("MODE", f"One model · {c.only_model}" if c.only_model else c.mode + " / team routing"),
        ]
        remaining = f"Budget \u0024{c.budget:g}" if c.budget is not None else "Cost cap unset"
        self.app.dashboard(
            rows,
            providers,
            f"v{__version__}   |   {len(c.models)} configured models   |   {len(TOOLS)} tools   |   {remaining}",
            f"RESUME    {recents[0][1]}    /resume {recents[0][0]}"
            if recents
            else "RESUME    No previous projects",
        )

    def select(self, pid):
        s, root, _ = self.store.get(pid)
        if root != self.root:
            raise ValueError("Project belongs to another workspace")
        self.pid = pid
        self.state = s
        self.visible_changes = dict(s["changes"])
        self.store.export(pid)
        self.app.write(f"{s['title']}  ·  {s['id']}  ·  {s['phase']}", "PROJECT")
        if unbuilt_legacy_project(s):
            self.app.write(
                "The previous build produced no files. Use /retry to request a fresh proposal.",
                "PREVIOUS BUILD",
            )
            return
        if s["category"] == "conversation":
            if output := s["tasks"].get("ASSISTANT", {}).get("output"):
                self.app.write(output, "ASSISTANT")
            return
        done = sum(t["state"] == "complete" for t in s["tasks"].values())
        rows = [
            f"{done}/{len(s['tasks'])} steps complete · {len(pending(s))} staged · {len(s['applied'])} applied",
        ]
        if s["error"]:
            rows.append(s["error"])
        self.app.write("\n".join(rows), "CHECKPOINT")
        if s["phase"] == "complete" and s["category"] == "development":
            self.app.write(delivery_report(s), "BUILD RESULT")
        if hasattr(self.app, "refresh_display"):
            self.app.refresh_display()

    def display(self):
        if (
            self.pid
            and (self.worker or self.state and self.state["phase"] == "running")
            and time.monotonic() - self.last_refresh > 0.6
        ):
            self.refresh()
            if self.worker and self.worker.poll() is not None:
                self.worker = None
                self.app.write(self.state["error"] or self.state["phase"], "BACKGROUND")
        s = self.state
        if not s:
            self.displayed_state = None
            return (
                f"ARES  |  {self.cfg.mode}  |  No active mission  |  0 agents  |  0 tokens  |  {self.badge}",
                "",
                "",
            )
        if self.displayed_state is s:
            return self.cached_status, self.cached_team, self.partial
        tasks = s["tasks"]
        active = (
            sum(t["state"] == "active" for t in tasks.values()) if s["phase"] == "running" else 0
        )
        calls = s["usage"]
        reported = sum(u.get("input", 0) + u.get("output", 0) for u in calls if u.get("reported"))
        status = f"ARES  │  {s['mode']}  │  {s['title'][:25]}  │  {active} active  │  {len(calls)} calls  │  {reported:,} reported tok"
        if s.get("token_optimization"):
            status += f"  │  optimize {s['token_optimization']}"
        if calls and "fixed_bytes" in calls[-1]:
            fixed, task, history = (
                estimate_tokens(calls[-1][k])
                for k in ("fixed_bytes", "task_bytes", "history_bytes")
            )
            status += f"  │  last est fixed/task/history {fixed}/{task}/{history}"
        rail = Text("TEAM / " + s["phase"].upper() + "\n", style="bold #a1a1aa")
        hive = s.get("hive") or {}
        if comp := hive.get("complexity"):
            rail.append(
                f"COMPLEXITY {comp.get('score', 0):.0f}/100 ({comp.get('band', 'basic')})\n",
                style="#8391a4",
            )
        colors = {
            "ARCHITECT": "#ffc857",
            "BUILDER": "#64d8ed",
            "BUILD": "#64d8ed",
            "SPECIALIST": "#ff9f68",
            "VERIFIER": "#39e58c",
            "REVIEWER": "#bf9aff",
            "CHECK": "#bf9aff",
        }
        workers_by_task = {
            w.get("task_id"): w for w in (hive.get("workers") or {}).values()
        }
        role_tokens = {}
        for usage in calls:
            if usage.get("reported"):
                role_tokens[usage["role"]] = (
                    role_tokens.get(usage["role"], 0)
                    + usage.get("input", 0)
                    + usage.get("output", 0)
                )
        for role, task in sorted(tasks.items(), key=lambda item: {"active": 0, "complete": 2}.get(item[1]["state"], 1)):
            label = task.get("lifecycle", task["state"]).lower()
            if any(
                task.get(key) for key in ("pending_question", "pending_workspace", "pending_repair")
            ):
                label = "needs input"
            if label in {"active", "running", "verifying", "retrying", "recovering"} and s["phase"] != "running":
                label = s["phase"]
            tokens = role_tokens.get(role, 0)
            w = workers_by_task.get(role)
            heading = f"{role} · {w['name']}" if w and w.get("name") else role
            rail.append(
                "\n▎ " + heading + "\n", style="bold " + (
                    "#8391a4" if label in {"complete", "completed"} else colors.get(role.split("-")[0], "#ff5a63")
                )
            )
            rail.append(
                "  "
                + (task["model"] or ("local checks" if role == "VERIFIER" else "unassigned"))
                + (f"  c:{w.get('complexity_score', 0):.0f}" if w and w.get("complexity_score") else "")
                + "\n",
                style="#babac1",
            )
            rail.append(
                f"  {label.upper()}  ·  {tokens:,} tok\n",
                style={"complete": "#39e58c", "completed": "#39e58c", "waiting": "#ffc857", "needs input": "#ffc857", "active": "#64d8ed", "running": "#64d8ed", "reviewing": "#bf9aff"}.get(
                    label, "#a1a1aa"
                ),
            )
        self.displayed_state, self.cached_status, self.cached_team = s, status, rail
        return status, rail, self.partial

    def refresh(self):
        if self.pid:
            self.state = self.store.get(self.pid)[0]
        self.last_refresh = time.monotonic()

    def active(self):
        return self.work and not self.work.done()

    def activity(self):
        if not self.active() and not (self.state and self.state["phase"] == "running"):
            return ""
        return next(
            (
                role
                for role, task in (self.state or {}).get("tasks", {}).items()
                if task["state"] == "active"
            ),
            "ORCHESTRATOR",
        )

    async def launch(self, prompt, title):
        pid = await asyncio.to_thread(board, self.store, self.root, prompt, title, self.cfg)
        self.pid = pid
        self.visible_changes = {}
        self.refresh()
        self.app.write(title + "  ·  " + pid, "PROJECT")
        self.start(pid)

    def start(self, pid):
        if self.active():
            raise ValueError("An execution is already running")
        self.work = asyncio.create_task(self.run(pid))

    async def run(self, pid):
        bus = Bus()
        engine = Engine(self.store, copy.deepcopy(self.cfg), self.transport, bus, self.decide)
        task = asyncio.create_task(engine.run(pid))
        self.subtask = task
        try:
            while not task.done() or not bus.queue.empty():
                try:
                    ev = await asyncio.wait_for(bus.queue.get(), 0.09)
                except TimeoutError:
                    continue
                if ev.kind != Kind.STREAM:
                    self.refresh()
                if hasattr(self.app, "mission_event"):
                    self.app.mission_event(ev)
                if ev.kind == Kind.STREAM:
                    self.partial = ev.text
                elif ev.kind == Kind.DONE:
                    self.partial = ""
                    self.app.reveal(ev.text, ev.role)
                    changes = self.state["changes"]
                    added = {
                        name: change
                        for name, change in changes.items()
                        if self.visible_changes.get(name) != change
                    }
                    if added:
                        self.app.present_changes(added)
                    self.visible_changes = dict(changes)
                elif ev.kind in {Kind.ESCALATE, Kind.RESULT, Kind.PLUGIN, Kind.RETRYING, Kind.RECOVERING, Kind.WAITING}:
                    if ev.kind != Kind.RESULT or ev.role != "VERIFIER":
                        self.app.write(ev.text, ev.role)
            await task
            state = self.store.get(pid)[0]
            if state["phase"] == "complete" and (pending(state) or state["journal"]):
                if hasattr(self.app, "decide"):
                    await self.review_changes(pid, state)
                else:
                    self.app.write(
                        "Staged changes await approval. Use /diff and /apply.", "READY TO APPLY"
                    )
            if state["phase"] == "complete" and state["category"] == "development":
                self.app.write(delivery_report(self.store.get(pid)[0]), "BUILD RESULT")
        except asyncio.CancelledError:
            pass
        except (OSError, ValueError, Timeout) as exc:
            stalled = self.store.get(pid)[0]["phase"] == "paused"
            if not stalled and hasattr(self.app, "damage"):
                self.app.damage(fatal=True)
            self.app.write(clean(str(exc)), "PAUSED" if stalled else "BLOCKED")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.partial = ""
            self.refresh()
            self.subtask = None

    async def decide(self, decision):
        if not hasattr(self.app, "decide"):
            raise InputRequired("User input is required. Resume this project in the Ares terminal.")
        async with self.decision_lock:
            return await self.app.decide(decision)

    async def review_changes(self, pid, state, selected=None):
        changes = pending(state)
        if selected and not state["journal"]:
            changes = {selected: changes[selected]}
        decision = review_decision(changes, state["journal"])
        if await self.decide(decision) != decision.choices[0]:
            self.app.write(
                "Changes remain staged. Use /diff to inspect or /apply to review again.", "STAGED"
            )
            return
        with self.idle_lock(pid):
            latest = self.store.get(pid)[0]
            if latest["journal"] != state["journal"]:
                raise ValueError("The file operation changed after review. Open a new approval.")
            operation = asyncio.create_task(
                asyncio.to_thread(
                    Changes(self.store).transfer,
                    pid,
                    "apply",
                    selected,
                    reviewed=changes,
                )
            )
            try:
                message = await asyncio.shield(operation)
            except asyncio.CancelledError:
                await asyncio.gather(operation, return_exceptions=True)
                raise
        self.app.write(message, "APPLIED")
        self.refresh()
        if hasattr(self.app, "refresh_display"):
            self.app.refresh_display()

    async def review_command(self, confirmation, message, pid):
        action, value = confirmation
        try:
            if action == "apply":
                if self.pid == pid and self.confirm is confirmation:
                    self.confirm = None
                    await self.review_changes(pid, self.store.get(pid)[0], value or None)
                return
            if action == "tool":
                name, args = value
                message += f"\n\n{name}\n{json.dumps(args, ensure_ascii=False, indent=2)}"
            if action in {"restore", "undo"} and value:
                message += "\n\n" + value
            answer = await self.decide(
                Decision("Confirm operation", message, ("Approve", "Cancel"))
            )
            if self.confirm is confirmation and self.pid == pid:
                if answer == "Approve":
                    output = await self.cmd_approve("")
                    if output:
                        self.app.write(output, "ARES")
                else:
                    self.confirm = None
        except (OSError, ValueError, Timeout) as exc:
            self.app.write(clean(str(exc)), "ATTENTION")
        finally:
            self.refresh()

    async def close(self):
        if self.active() and self.subtask is None:
            self.work.cancel()
        cancellable_tool = (
            self.tool_run if getattr(self, "tool_permission", None) != "write" else None
        )
        for task in (self.subtask, self.side, cancellable_tool):
            if task and not task.done():
                task.cancel()
        if self.work and not self.work.done() and self.subtask and self.subtask.done():
            self.work.cancel()
        if self.approval_task and not self.approval_task.done():
            self.approval_task.cancel()
            await asyncio.gather(self.approval_task, return_exceptions=True)
        if self.work:
            await asyncio.gather(self.work, return_exceptions=True)
        if self.side:
            await asyncio.gather(self.side, return_exceptions=True)
        if self.tool_run:
            await asyncio.gather(self.tool_run, return_exceptions=True)

    async def submit(self, text):
        text = clean(text)
        if text.startswith("/"):
            name, _, arg = text.partition(" ")
            handler = getattr(self, "cmd_" + name.lstrip("/"), None)
            if not handler or name not in {c.name for c in COMMANDS}:
                raise ValueError("Unknown command. Use /help.")
            if self.confirm and name not in {"/approve", "/cancel", "/status", "/diff"}:
                self.confirm = None
            output = await handler(arg.strip())
            if output:
                if (
                    self.confirm
                    and hasattr(self.app, "decide")
                    and name not in {"/status", "/diff"}
                ):
                    self.approval_task = asyncio.create_task(
                        self.review_command(self.confirm, output, self.pid)
                    )
                else:
                    self.app.write(output, name)
            self.refresh()
            return
        if status := local_status(self.store, self.root, text, self.pid):
            self.app.write(text, "YOU")
            self.app.write(status, "PROJECT STATUS")
            return
        if reply := local_reply(text):
            self.app.write(text, "YOU")
            self.app.write(reply, "ARES")
            return
        if self.pending:
            prompt, title = self.pending
            self.pending = None
            await self.launch(prompt, text or title)
            return
        if reply := local_reply(text):
            self.app.write(text, "YOU")
            self.app.write(reply, "ARES")
            return
        if mission := continue_mission(self.store, self.root, text, self.pid):
            self.app.write(text, "YOU")
            if self.active() and mission == self.pid:
                self.app.write(
                    mission_status(self.store.get(mission)[0], self.root), "PROJECT STATUS"
                )
            else:
                result = await self.cmd_resume(mission)
                if result:
                    self.app.write(result, "PROJECT")
            return
        if (
            self.state
            and self.state["category"] == "development"
            and assess(text).category == "conversation"
        ):
            self.app.write(text, "YOU")
            await self.ask_side(text, parent_project=self.pid)
            return
        if self.active():
            raise ValueError(
                "A mission is running. Use /btw for a side question or /stop to pause."
            )
        if not self.cfg.selectable_models():
            if hasattr(self.app, "restore_draft"):
                self.app.restore_draft(text)
            self.app.write(
                "No text model available. Use /connect to select a provider or /config setup for advanced settings.",
                "SETUP",
            )
            if hasattr(self.app, "decide"):
                await self.cmd_connect("")
            return
        self.app.write(text, "YOU")
        if (
            self.pid
            and self.state
            and self.state["category"] == "conversation"
            and assess(text).category == "conversation"
        ):
            await self.cmd_prompt(text)
            self.start(self.pid)
            return
        title = " ".join(text.split())[:76]
        if not self.cfg.auto_title and assess(text).category != "conversation":
            self.pending = (text, title)
        else:
            await self.launch(text, title)

    def need(self):
        if not self.pid:
            raise ValueError("Select a project first with /resume or submit a prompt")
        return self.pid

    def idle_lock(self, pid=None):
        pid = pid or self.need()
        lock = FileLock(str(self.store.directory(pid) / "worker.lock"), timeout=0)
        try:
            return lock.acquire()
        except Timeout:
            raise ValueError("Pause the active worker before changing this project") from None

    async def cmd_launch(self, arg):
        if not self.pending:
            raise ValueError("No project proposal")
        prompt, title = self.pending
        await self.launch(prompt, arg or title)
        self.pending = None

    async def cmd_cancel(self, arg):
        self.pending = self.confirm = None
        return "Pending action cleared."

    async def cmd_help(self, arg):
        return "\n".join(
            f"{c.name:11} {c.description} {c.usage}"
            for c in COMMANDS
            if arg.lower() in (c.name + " " + c.description).lower()
        )

    async def cmd_status(self, arg):
        if not self.pid:
            return local_status(self.store, self.root, "status")
        self.refresh()
        s = self.state
        return (
            f"{s['title']}  ·  {s['phase']}\n"
            + totals_text(s)
            + "\n"
            + await self.cmd_tasks("")
            + ("\n" + s["error"] if s["error"] else "")
        )

    async def cmd_time(self, arg):
        s = self.store.get(self.need())[0]
        return (
            f"Completed worker time {s['elapsed']:.2f}s\n"
            + "\n".join(f"{r}: {t['seconds']:.2f}s" for r, t in s["tasks"].items())
            + f"\nModel requests {sum(u.get('elapsed', 0) for u in s['usage']):.2f}s · rate-limit wait {sum(u.get('wait', 0) for u in s['usage']):.2f}s"
        )

    async def cmd_token(self, arg):
        from .token_config import effective_policy, save_optimization

        if arg.startswith("optimize "):
            mode = arg.removeprefix("optimize ").strip()
            save_optimization(self.root, mode)
            if self.pid:
                self.store.mutate(self.pid, "token.policy", "USER", mode,
                                  lambda s: s.update(token_optimization=mode))
        elif arg not in {"", "status"}:
            raise ValueError("Use /token status or /token optimize on|off|auto")
        state, _, prompt = self.store.get(self.pid) if self.pid else ({}, self.root, "")
        policy = effective_policy(self.root, state, assess(prompt).size)
        return (
            f"Optimization {policy.optimization} · workspace defaults + current mission override\n"
            f"Source trim {'on' if policy.trim_level else 'off'} · handoff compaction {'on' if policy.epoch_compact else 'off'}\n"
            "Applies to subsequent requests. Provider limits, explicit spending caps and permissions remain active.\n"
            "Usage is provider-reported when available; reservations and payload estimates are separate."
        )

    async def cmd_health(self, arg):
        from .routing import RouteHealth

        state = self.store.get(self.pid)[0] if self.pid else {}
        health = RouteHealth(state.get("usage", []))
        rows = [f"Provider concurrency: {self.cfg.provider_parallelism} per connection"]
        for model in self.cfg.selectable_models():
            delay = health.delay(model)
            permitted = model.connection in state.get("allowed", self.cfg.project_providers())
            rows.append(f"{model.ref} · {'approved' if permitted else 'outside mission scope'} · "
                        + (f"cooldown {delay:.0f}s" if delay else "no recorded cooldown (not a live probe)"))
        rows.append("Sandbox: " + (self.cfg.sandbox_image or "not configured; static checks only"))
        rows.append(f"Configured integrated checks: {len(self.cfg.verification_commands)}")
        return "\n".join(rows)

    async def cmd_diagnose(self, arg):
        state = self.store.get(self.need())[0]
        rows = [await self.cmd_health(""), await self.cmd_token("status")]
        for name, task in state["tasks"].items():
            rows.append(f"{name}: {task.get('lifecycle', task['state'])} · {task.get('activity', '')}")
            if failure := task.get("failure"):
                rows.append(f"  {failure['kind']}: {failure['message']}\n  {failure['action']}")
        verification = state.get("verification", {})
        rows.append("Verification level: " + verification.get("level", "not run"))
        rows.extend(verification.get("limitations", []))
        rows.append(f"Requirement coverage: {sum(r['state'] == 'verified' for r in state['requirements'])}/{len(state['requirements'])} verified; see /tasks evidence.")
        return "\n".join(rows)

    async def cmd_trace(self, arg):
        return "\n".join(f"{role} · {kind} · {body}" for kind, role, body in self.store.logs(self.need(), 60)
                         if not arg or role == arg.upper())

    async def cmd_usage(self, arg):
        s = self.store.get(self.need())[0]
        lines = [totals_text(s), s.get("strategy", "")]
        if s["usage"]:
            lines.append(
                f"{sum(u.get('payload_bytes', 0) for u in s['usage']):,} UTF-8 context bytes sent. Above token counts are provider-reported."
            )
        for role in s["tasks"]:
            rows = [u for u in s["usage"] if u["role"] == role]
            if not rows:
                continue
            lines.append(
                f"{role} · {len(rows)} calls · {sum(bool(u['retry']) for u in rows)} retries"
            )
            lines.append(
                "  "
                + " · ".join(
                    f"{key} {sum(u.get(key, 0) for u in rows):,}"
                    for key in ("input", "output", "cached", "reasoning")
                )
            )
            lines.append(
                f"  Request {sum(u.get('elapsed', 0) for u in rows):.2f}s · peak reserved context {max(u['context_fraction'] for u in rows):.0%}"
            )
        with self.store.connect() as db:
            n = db.execute(
                "SELECT COUNT(*) FROM events WHERE pid=? AND kind='tool.started'", (self.pid,)
            ).fetchone()[0]
        return "\n".join(lines + [f"{n} tool invocations"])

    async def cmd_tasks(self, arg):
        s = self.store.get(self.need())[0]
        if arg == "coverage":
            lines = []
            for req in s["requirements"]:
                review = req.get("review") or {}
                record = f"{req['id']} · {req['state']} · {req['text']}"
                if review:
                    record += f"\n  Review {review['status']} · {review['evidence']}"
                if req["evidence"]:
                    record += f"\n  {req['evidence']}"
                lines.append(record)
            return "\n".join(lines) or "No recorded requirements."
        if arg == "verify" or arg.startswith("verify "):
            match = re.fullmatch(r"verify\s+(\S+)\s+([0-9]{1,9})", arg)
            if not match:
                raise ValueError("Use /tasks verify REQ-ID number. /tasks evidence lists the checks.")
            rid, index = match.groups()
            number = int(index)
            if number < 1 or number > len(s["evidence"]):
                raise ValueError("Choose a recorded evidence number from /tasks evidence")
            evidence = s["evidence"][number - 1]
            with self.idle_lock():

                def verify(state):
                    check = current_verification(state)
                    if (state["phase"] != "complete" or check.get("status") != "passed"
                        or evidence not in check.get("evidence", [])):
                        raise ValueError("Choose evidence from successful verification of the current changes.")
                    first_line = evidence.splitlines()[0] if evidence else ""
                    if not (first_line.startswith(("Parsed ", "Checked ", "Design Studio HTML checks passed"))
                            or first_line == "Sandbox pytest exited 0"
                            or re.fullmatch(r"Integrated check \[.*\] exited 0", first_line)):
                        raise ValueError("Evidence must identify a successful deterministic check")
                    req = next((r for r in state["requirements"] if r["id"] == rid), None)
                    if not req:
                        raise ValueError("Unknown requirement")
                    req.update(
                        state="verified", evidence="User accepted evidence: " + evidence[:400]
                    )
                    check["requirements_verified"] = [
                        r["id"] for r in state["requirements"] if r["state"] == "verified"
                    ]

                self.store.mutate(self.pid, "requirement.verified", "USER", rid, verify)
            return "Requirement verification recorded."
        if arg == "evidence":
            return (
                "\n".join(f"{i}. {e}" for i, e in enumerate(s["evidence"], 1))
                or "No recorded checks."
            )
        return "\n".join(
            f"{r:12} {t.get('lifecycle', t['state']):10} after {', '.join(t['deps']) or 'start'}"
            for r, t in s["tasks"].items()
        )

    async def cmd_agents(self, arg):
        s = self.store.get(self.need())[0]
        workers_by_task = {
            w.get("task_id"): w for w in ((s.get("hive") or {}).get("workers") or {}).values()
        }
        lines = []
        for r, t in s["tasks"].items():
            w = workers_by_task.get(r)
            who = f"{r} ({w['name']} · {w['worker_id']})" if w else r
            lines.append(
                f"{who}: {t['model'] or 'unassigned / local'} · {t.get('lifecycle', t['state'])} · {t.get('activity', '')}"
            )
        return "\n".join(lines)

    async def cmd_hive(self, arg):
        from .hive.workers import WorkerRegistry

        s = self.store.get(self.need())[0]
        hive = s.get("hive") or {}
        comp = hive.get("complexity") or {}
        registry = WorkerRegistry.from_dict(hive.get("workers"))
        role_tokens = {}
        for u in s.get("usage", ()):
            if u.get("reported"):
                role_tokens[u["role"]] = role_tokens.get(u["role"], 0) + u.get("input", 0) + u.get("output", 0)
        lines = [
            f"ARES HIVE · {s['title']} · {s['phase'].upper()}",
            f"Complexity {comp.get('score', 0):.0f}/100 ({comp.get('band', 'basic')}) · "
            f"Max workers {hive.get('max_workers', 4)} · Parallelism {self.cfg.provider_parallelism}/conn",
        ]
        hierarchy = registry.hierarchy()
        if not hierarchy:
            return await self.cmd_agents("")
        for parent_role, workers in hierarchy.items():
            lines.append(f"\n[{parent_role}]")
            for w in workers:
                task = s["tasks"].get(w.task_id, {})
                state_lbl = task.get("lifecycle", task.get("state", w.execution_state))
                tok = role_tokens.get(w.task_id, 0)
                deps = ", ".join(w.required_dependencies) or "start"
                lines.append(
                    f"  {w.name} ({w.worker_id}) -> {w.task_id} · {state_lbl} · "
                    f"{w.selected_model or task.get('model') or 'local'} · "
                    f"c:{w.complexity_score:.0f} · {tok:,} tok · after {deps}"
                )
        return "\n".join(lines)

    async def cmd_workers(self, arg):
        return await self.cmd_hive(arg)

    async def cmd_worker(self, arg):
        from .hive.workers import WorkerRegistry

        if not arg:
            return "Usage: /worker <name or ID>\n" + await self.cmd_workers("")
        s = self.store.get(self.need())[0]
        hive = s.get("hive") or {}
        registry = WorkerRegistry.from_dict(hive.get("workers"))
        w = registry.by_name(arg)
        if not w:
            raise ValueError(f"Unknown worker '{arg}'. Use /workers to list mission workers.")
        task = s["tasks"].get(w.task_id, {})
        tokens = sum(
            u.get("input", 0) + u.get("output", 0)
            for u in s.get("usage", ())
            if u.get("role") == w.task_id and u.get("reported")
        )
        lines = [
            f"{w.name} ({w.worker_id}) · Role {w.parent_role} · Task {w.task_id}",
            f"State: {task.get('lifecycle', task.get('state', w.execution_state))} · Model: {w.selected_model or task.get('model') or 'local'}",
            f"Complexity: {w.complexity_score:.0f}/100 · Tokens: {tokens:,} / {w.token_budget:,} budget",
            f"Dependencies: {', '.join(w.required_dependencies) or 'none'}",
            f"Owned files: {', '.join(w.owned_files) or 'shared / unscoped'}",
            f"Responsibilities: {'; '.join(w.responsibilities)}",
        ]
        if w.acceptance_criteria:
            lines.append("Acceptance criteria: " + "; ".join(w.acceptance_criteria))
        if rd := (hive.get("routing_decisions") or {}).get(w.task_id):
            lines.append("Routing: " + rd.get("explanation", ""))
        if out := task.get("output"):
            lines.append("\nLatest output:\n" + clean(out)[:1000])
        return "\n".join(lines)

    async def cmd_map(self, arg):
        if arg:
            raise ValueError("Use /map or F8 to toggle the agent map.")
        self.app.action_agent_map()

    async def cmd_graph(self, arg):
        from graphlib import TopologicalSorter

        s = self.store.get(self.need())[0]
        tasks = s["tasks"]
        try:
            order = list(TopologicalSorter({k: v.get("deps", ()) for k, v in tasks.items()}).static_order())
        except Exception:
            order = list(tasks)
        workers_by_task = {
            w.get("task_id"): w for w in ((s.get("hive") or {}).get("workers") or {}).values()
        }
        lines = ["TASK DEPENDENCY GRAPH"]
        for tid in order:
            t = tasks[tid]
            w = workers_by_task.get(tid)
            who = f" ({w['name']})" if w else ""
            deps = ", ".join(t.get("deps", ())) or "ROOT"
            lines.append(f"  {tid}{who:12} [{t.get('lifecycle', t.get('state'))}]  <-  {deps}")
        return "\n".join(lines)

    async def cmd_routing(self, arg):
        if arg and arg != "explain":
            raise ValueError("Use /routing explain")
        s = self.store.get(self.need())[0]
        decisions = (s.get("hive") or {}).get("routing_decisions") or {}
        if not decisions:
            return "\n".join(
                f"{r}: {t.get('model') or 'unassigned / local'} ({t.get('routing_focus', 'default')})"
                for r, t in s["tasks"].items()
            )
        lines = ["ROUTING EXPLANATIONS"]
        for tid, d in decisions.items():
            alts = ", ".join(d.get("alternatives") or ()) or "none"
            lines.append(
                f"{tid} -> {d.get('selected_model')} ({d.get('tier', '')})\n"
                f"  {d.get('explanation', '')}\n"
                f"  Alternatives: {alts}"
            )
        return "\n".join(lines)

    async def cmd_journal(self, arg):
        from .hive.journal import MissionJournalService

        pid = self.need()
        body = MissionJournalService(self.store).full_journal(pid)
        if hasattr(self.app, "inspect_text"):
            self.app.inspect_text("uptonow.md", clean(body), "markdown")
            return None
        return body

    async def cmd_parallel(self, arg):
        if not arg:
            current = (self.state or {}).get("hive", {}).get("max_workers", 4) if self.pid else 4
            return f"Worker concurrency: {current} max workers · provider parallelism {self.cfg.provider_parallelism}/connection"
        try:
            n = int(arg)
        except ValueError:
            raise ValueError("Use /parallel <1-12>") from None
        if not 1 <= n <= 12:
            raise ValueError("Worker concurrency must be between 1 and 12")
        await asyncio.to_thread(
            self.store.mutate, self.need(), "hive.parallel", "USER", str(n),
            lambda st: st.setdefault("hive", {}).update(max_workers=n, parallel_override=True),
        )
        return f"Mission max concurrent workers set to {n}."

    async def cmd_mission(self, arg):
        sub = arg.strip().lower()
        if sub == "pause":
            return await self.cmd_stop("")
        if sub == "resume":
            return await self.cmd_resume("")
        if sub == "replay":
            from .hive.journal import MissionJournalService

            pid = self.need()
            logs = self.store.logs(pid, 80)
            entries = MissionJournalService(self.store).entries(pid, limit=40)
            lines = [f"MISSION REPLAY · {pid}", f"Events: {len(logs)} · Journal updates: {len(entries)}"]
            for kind, role, body in logs[-25:]:
                lines.append(f"  {role:14} {kind:18} {body[:120]}")
            return "\n".join(lines)
        raise ValueError("Use /mission pause | resume | replay")

    async def cmd_new(self, arg):
        if self.active():
            raise ValueError("Pause the current execution first")
        self.pid = self.state = self.confirm = self.pending = None
        return "Ready for a new prompt."

    async def cmd_project(self, arg):
        if not arg:
            return str(self.root)
        if self.active():
            raise ValueError("Pause this mission before switching workspaces")
        if not re.fullmatch(r"[\w][\w -]{0,79}", arg) or re.fullmatch(
            r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", arg
        ):
            raise ValueError(
                "Use a single project name with letters, numbers, spaces, underscores or dashes"
            )
        target = self.workspace_base / arg
        if target.exists() or target.is_symlink():
            raise ValueError("That project folder already exists")
        target.mkdir()
        self.pid = self.state = self.pending = self.confirm = None
        self.worker = None
        self.root = target
        self.visible_changes = {}
        self.render_dashboard()
        self.app.query_one("#feed", RichLog).clear()
        return f"Project folder created\n{target}\nWhat are we building?"

    async def cmd_connect(self, arg):
        from .quick_connect import provider_choices

        if arg and arg not in provider_choices(self.cfg).values():
            raise ValueError("Use /connect [provider]. Never paste credentials into the prompt.")
        if self.active():
            raise ValueError("Pause the mission before setting up a provider.")
        if self.decision_lock.locked() or any(
            t and not t.done() for t in (self.approval_task, self.tool_run)
        ):
            raise ValueError("Finish the current terminal operation first.")
        self.approval_task = asyncio.create_task(self.choose_connection(arg))

    async def choose_connection(self, name):
        from textual.app import SuspendNotSupported

        from .quick_connect import choose_model, offered_models, provider_choices, save_choice
        from .settings import GOOGLE_PROTOCOLS, PRESETS, Connection
        from .setup import wizard

        try:
            if not name:
                options = provider_choices(self.cfg)
                selected = await self.decide(Decision(
                    "Connect a model", "Choose a saved connection, sign in, or add a provider.",
                    (*options, "Cancel"), choose_any=True, start_first=True,
                ))
                name = options.get(selected)
                if not name:
                    return
            conn = next((c for c in self.cfg.connections if c.name == name), None)
            if conn and not conn.approved:
                raise ValueError("This connection is disabled. Review the provider in /config setup.")
            registered = {m.id: m for m in self.cfg.selectable_models() if m.connection == name}
            login = (
                "codex" if conn and conn.protocol == "codex" else
                "google" if conn and conn.protocol in GOOGLE_PROTOCOLS else
                name if not conn and name in {"codex", "google"} else None
            )
            if registered:
                action = await self.decide(Decision(
                    name, "Saved models can be selected offline.",
                    ("Choose saved model", "Sign in again" if login else "Browse live catalog", "Cancel"),
                    choose_any=True,
                ))
                if action == "Choose saved model":
                    model = await choose_model(self.decide, name, registered)
                    if model:
                        save_choice(self.cfg, self.store.home, conn, model)
                        self.render_dashboard()
                        self.app.write(f"Selected {model.ref} for new missions.", "/connect")
                    return
                if action not in {"Sign in again", "Browse live catalog"}:
                    return
            if login:
                selected = await self.decide(Decision(
                    "Connect account", f"Use {name} for new missions and share project context with this provider?",
                    ("Continue", "Cancel"),
                ))
                if selected == "Continue":
                    result = await self.cmd_config(login)
                    self.app.write(result, "/connect")
                    self.app.open_models()
                return
            if not conn:
                protocol, url, env = PRESETS[name]
                if not url or (env and not os.getenv(env)):
                    hint = f"Set {env} before starting Ares or use the terminal wizard for keyring storage." if env else "Configure a custom API URL and credentials in the terminal wizard."
                    if await self.decide(Decision(name, hint, ("Open setup", "Cancel"))) == "Open setup":
                        with self.app.suspend():
                            await wizard(self.cfg, self.store.home, self.transport, preset=name)
                        self.render_dashboard()
                        self.app.open_models()
                    return
                conn = Connection(name, protocol, url, key_env=env, approved=True)
            auth = f" using {conn.key_env}" if conn.key_env else ""
            if await self.decide(Decision(
                f"Connect {name}",
                f"List models at {conn.endpoint}{auth}? Selecting a model allows sharing prompts and project files with this provider.",
                ("List models", "Cancel"),
            )) != "List models":
                return
            self.app.write(f"Reading {name} model catalog…", "/connect")
            async with asyncio.timeout(30):
                records = await (self.transport or Transport()).discover(conn)
            offers = await asyncio.to_thread(offered_models, conn, records)
            model = await choose_model(self.decide, name, offers)
            if model:
                save_choice(self.cfg, self.store.home, conn, model)
                self.render_dashboard()
                self.app.write(f"Connected {model.ref} for new missions. /model auto restores team routing.", "/connect")
        except SuspendNotSupported:
            self.app.write("Run ares setup in a terminal to finish connecting.", "/connect")
        except (httpx.TransportError, OSError, EOFError) as exc:
            self.app.write(f"Connection failed ({type(exc).__name__}). Check the endpoint and retry /connect.", "/connect")
        except (ValueError, ProviderError) as exc:
            self.app.write(clean(str(exc)), "/connect")
        except (KeyError, TypeError, AttributeError):
            self.app.write("Unsupported provider catalog. Check the endpoint in /config setup.", "/connect")

    async def cmd_models(self, arg):
        if arg.startswith("refresh "):
            provider = arg.removeprefix("refresh ").strip()
            if not any(c.name == provider and c.approved for c in self.cfg.connections):
                raise ValueError("Choose an approved provider to refresh")
            if self.tool_run and not self.tool_run.done():
                raise ValueError("Wait for the current terminal operation")
            self.tool_run = asyncio.create_task(self.refresh_catalog(provider))
            return f"Refreshing {provider} model catalog…"
        if arg:
            return self.select_base_model(arg)
        if not self.cfg.selectable_models():
            return await self.cmd_connect("")
        self.app.open_models()

    async def cmd_plugins(self, arg):
        action, _, name = arg.partition(" ")
        if action == "list":
            return "\n".join(
                f"{p.name}  ·  {plugin_status(self.store, p)}  ·  {p.description}"
                for p in CATALOG.values()
            )
        if not action:
            if (self.approval_task and not self.approval_task.done()) or self.decision_lock.locked():
                raise ValueError("Finish the current terminal choice first")
            self.approval_task = asyncio.create_task(self.choose_plugin())
            return None
        if action == "source":
            plugin_name, _, legacy_number = name.strip().partition(" ")
            if not plugin_name or legacy_number not in {"", "1"}:
                raise ValueError("Use /plugins source <name>")
            plugin = lookup_plugin(plugin_name)
            source = await asyncio.to_thread(installed_source, self.store, plugin)
            self.app.inspect_text(plugin.filename, clean(source), "json")
            return None
        if action not in {"show", "install", "enable", "disable"} or not name.strip():
            raise ValueError("Use /plugins list, /plugins show <name>, or /help plugins")
        plugin = lookup_plugin(name.strip())
        if action == "show":
            return self.plugin_details(plugin)
        if self.tool_run and not self.tool_run.done():
            raise ValueError("Wait for the current terminal operation")
        if action == "install":
            self.tool_permission = "read"
            self.tool_run = asyncio.create_task(self.install_plugin(plugin))
            action = "Downloading" if plugin.revision or plugin.upstream else "Loading"
            return f"{action} {plugin.title} v{plugin.version}…"
        await asyncio.to_thread(set_plugin_enabled, self.store, plugin, action == "enable")
        return f"{plugin.title} {action}d for future runs."

    def plugin_details(self, plugin):
        state = plugin_status(self.store, plugin)
        return "\n".join(
            [
                f"{plugin.title}  ·  {plugin.name}  ·  v{plugin.version}  ·  {state}",
                plugin.description,
                plugin.source,
            ]
        )

    async def choose_plugin(self):
        options = {}
        for plugin in CATALOG.values():
            state = plugin_status(self.store, plugin)
            action = {"enabled": "disable", "disabled": "enable"}.get(state, "install")
            options[f"{action.title()} {plugin.title}"] = f"{action} {plugin.name}"
        decision = Decision(
            "Plugins", await self.cmd_plugins("list"), (*options, "Close"), choose_any=True
        )
        selected = await self.decide(decision)
        if selected in options:
            try:
                output = await self.cmd_plugins(options[selected])
                self.app.write(output, "/plugins")
            except (OSError, ValueError) as exc:
                self.app.write(clean(str(exc)), "/plugins")

    async def install_plugin(self, plugin):
        try:
            await install_plugin(self.store, plugin)
            self.app.write(
                f"Installed {plugin.title} v{plugin.version} · enabled for matching runs.\n"
                f"/plugins show {plugin.name} opens the source details.",
                "/plugins",
            )
        except (OSError, ValueError) as exc:
            self.app.write(clean(str(exc)), "/plugins")

    async def refresh_catalog(self, provider):
        try:
            from .quick_connect import offered_models

            conn = self.cfg.connection(provider)
            async with asyncio.timeout(30):
                records = await (self.transport or Transport()).discover(conn)
            catalog = await asyncio.to_thread(offered_models, conn, records)
            if not catalog:
                raise ValueError("Provider returned no supported text models. Kept the saved catalog.")
            existing = {m.id for m in self.cfg.models if m.connection == provider}
            updated = [
                replace(m, available=m.id in catalog) if m.connection == provider else m
                for m in self.cfg.models
            ]
            updated.extend(model for name, model in catalog.items() if name not in existing)
            replace(self.cfg, models=updated).save(self.store.home)
            self.cfg.models = updated
            self.app.write(f"Refreshed {provider} model catalog", "/models")
            self.app.open_models()
        except httpx.TransportError as exc:
            self.app.write(f"Provider connection failed ({type(exc).__name__})", "/models")
        except (OSError, ValueError, ProviderError) as exc:
            self.app.write(clean(str(exc)), "/models")
        except (KeyError, TypeError, AttributeError):
            self.app.write("Unsupported catalog. Kept the saved models.", "/models")

    def select_base_model(self, ref, *, only=False):
        model = self.cfg.resolve_model(ref) if ref.casefold() != "auto" else None
        if not only:
            self.cfg.select_provider("auto")
        self.cfg.base_model = model.ref if model else ""
        self.cfg.only_model = model.ref if model and only else ""
        if model is None or only:
            self.cfg.mode = "AUTO"
        self.cfg.save(self.store.home)
        label = "One model" if self.cfg.only_model else "Base routing"
        self.render_dashboard()
        return f"{label} · {self.cfg.base_model or 'automatic'} · new missions"

    async def cmd_apps(self, arg):
        action, _, rest = arg.partition(" ")
        action = action.casefold()
        if action == "list":
            links = linked_apps(self.store)
            return "\n".join(
                f"{spec.label} · " + (clean(links[name]["account"]) if name in links else "available")
                for name, spec in APP_CATALOG.items()
            )
        if not action:
            if (self.approval_task and not self.approval_task.done()) or self.decision_lock.locked():
                raise ValueError("Finish the current terminal choice first")
            self.approval_task = asyncio.create_task(self.choose_app())
            return None
        name, _, target = rest.strip().partition(" ")
        if action in {"connect", "disconnect", "ask"}:
            name = name.casefold()
            label = app_spec(name).label
            target = target.strip()
            if action == "ask":
                if not target:
                    raise ValueError("Use /apps ask <app> <question>")
                if name not in linked_apps(self.store):
                    raise ValueError(f"Connect {label} first with /apps connect {name}.")
                self.app.write(target, "YOU")
                await self.ask_side(target, parent_project=None, apps=(name,))
                return None
            if action == "disconnect" and target:
                raise ValueError("Use /apps disconnect <app>")
            return self.schedule_app(name, action, target.strip('"'))
        app_spec(action)
        if not name:
            return describe(action)
        name = name.casefold()
        target = target.strip()
        validate_app_read(action, name, target)
        return self.schedule_app(action, name, target)

    def schedule_app(self, name, action, target):
        if self.tool_run and not self.tool_run.done():
            raise ValueError("Wait for the current terminal operation")
        if action not in {"connect", "disconnect"} and name not in linked_apps(self.store):
            raise ValueError(f"Connect the app first with /apps connect {name}.")
        self.tool_permission = "read"
        self.tool_run = asyncio.create_task(self.run_app_operation(name, action, target))
        label = app_spec(name).label
        return f"{label} · " + ("Connecting…" if action == "connect" else "Working…")

    async def run_app_operation(self, name, action, target):
        service = Apps(self.store)
        label = app_spec(name).label
        try:
            async with asyncio.timeout(205 if action == "connect" else 45):
                if action == "connect":
                    account = await service.connect(name, target)
                    output = f"Connected {account} · read-only access.\n{describe(name)}"
                elif action == "disconnect":
                    removed = await service.disconnect(name)
                    output = f"{label} disconnected."
                    if not removed:
                        output += " Remove the old credential in your OS keyring."
                else:
                    output = await service.run(name, action, target)
            self.app.write(output, label.upper())
        except TimeoutError:
            self.app.write("App operation timed out. Try again.", label.upper())
        except (OSError, ValueError) as exc:
            self.app.write(clean(str(exc)), label.upper())

    async def choose_app(self):
        labels = {spec.label: name for name, spec in APP_CATALOG.items()}
        selection = await self.decide(
            Decision("Apps", await self.cmd_apps("list"), (*labels, "Close"), choose_any=True)
        )
        if selection not in labels:
            return
        name = labels[selection]
        try:
            if name not in linked_apps(self.store):
                options = ("Connect", "Close")
                picked = await self.decide(Decision(selection, f"Connect read-only access to {selection}.", options))
                if picked == "Connect":
                    path = ""
                    if name == "gmail" and not (os.getenv("ARES_GMAIL_CLIENT_FILE") or os.getenv("ARES_GMAIL_ACCESS_TOKEN")):
                        path = await self.decide(Decision(selection, "Enter the Google OAuth Desktop client JSON path.", freeform=True))
                        if not path:
                            return
                    self.app.write(await self.cmd_apps(f"connect {name} {path}"), "/apps")
                return
            commands = {*app_spec(name).operations, "disconnect"}
            choices = (*app_spec(name).operations, "disconnect", "Close")
            action = await self.decide(Decision(selection, describe(name), choices, choose_any=True))
            if action not in commands:
                return
            if action == "disconnect":
                command = f"disconnect {name}"
            else:
                target = app_spec(name).operations[action]
                supplied = await self.decide(Decision(selection, f"Enter {target}.", freeform=True)) if target else ""
                if supplied is None:
                    return
                command = f"{name} {action} {supplied}"
            self.app.write(await self.cmd_apps(command), "/apps")
        except (OSError, ValueError) as exc:
            self.app.write(clean(str(exc)), "/apps")

    async def cmd_access(self, arg):
        if arg:
            return self.set_access(arg)

        async def choose():
            option = await self.decide(
                Decision(
                    "Workspace access",
                    "Review asks before overwrites and deletions. Full publishes verified edits, overwrites and deletions in this workspace and resolves public npm dependencies.",
                    ("Review", "Full"),
                    True,
                )
            )
            if option in {"Review", "Full"}:
                try:
                    self.app.write(self.set_access(option.casefold()), "/access")
                except ValueError as exc:
                    self.app.write(str(exc), "/access")

        if not self.approval_task or self.approval_task.done():
            self.approval_task = asyncio.create_task(choose())

    def set_access(self, mode):
        if mode not in {"review", "full"}:
            raise ValueError("Choose review or full")
        if self.active():
            raise ValueError("Pause this mission before changing workspace access")
        if self.pid:
            with self.idle_lock():

                def change_access(state):
                    state["access_mode"] = mode
                    if state["phase"] == "complete":
                        state["auto_pending"] = mode == "full" and bool(pending(state))

                self.store.mutate(
                    self.pid,
                    "access.configured",
                    "USER",
                    mode,
                    change_access,
                )
            self.refresh()
            if self.state.get("auto_pending"):
                self.start(self.pid)
        else:
            self.cfg.access_mode = mode
            self.cfg.save(self.store.home)
        return f"Workspace access · {mode} · " + ("current mission" if self.pid else "new missions")

    async def cmd_museum(self, arg):
        rows = Learning(self.store).cases(self.root, arg)
        return "\n".join(rows) or "No matching failure cases in this workspace."

    async def cmd_blocks(self, arg):
        learned = Learning(self.store)
        if not arg:
            rows = learned.blocks(self.root)
            return (
                "\n".join(
                    f"{key} · {'approved' if approved else 'proposal'} · {hits} runs · {argv}"
                    for key, argv, hits, approved in rows
                )
                or "Ares proposes a Block after three successful runs of the same sandbox command."
            )
        action, _, key = arg.partition(" ")
        if action != "approve" or not key:
            raise ValueError("Use /blocks or /blocks approve <id>")
        root = self.root
        argv = learned.block(root, key, require_approved=False)

        async def review():
            details = (
                "+ "
                + json.dumps({"id": key, "argv": argv}, ensure_ascii=False)
                + "\nRuns in the configured workspace sandbox."
            )
            if (
                await self.decide(
                    Decision("Save reusable Block?", details, ("Save Block", "Keep proposal"))
                )
                == "Save Block"
            ):
                try:
                    learned.approve(root, key, argv)
                    self.app.write(f"Approved {key}", "/blocks")
                except ValueError as exc:
                    self.app.write(str(exc), "/blocks")

        if not self.approval_task or self.approval_task.done():
            self.approval_task = asyncio.create_task(review())

    async def cmd_skills(self, arg):
        from .skills import Skills

        skills = Skills(self.store)
        action, _, key = arg.partition(" ")
        if action in {"", "list"} and not key:
            rows = await asyncio.to_thread(skills.list)
            return "\n".join(skill.summary() for skill in rows) or (
                "No skills yet. Ares proposes a skill after two similar verified builds."
            )
        if action not in {"show", "approve", "disable"} or not key:
            raise ValueError("Use /skills [list | show <name> | approve <name> | disable <name>]")
        if action == "disable":
            await asyncio.to_thread(skills.disable, key)
            return f"Disabled {key} for future runs."
        skill = await asyncio.to_thread(skills.show, key)
        details = f"{skill.summary()}\n{skills.path(key)}\n\n{skill.body}"
        if action == "show":
            return details
        if (self.approval_task and not self.approval_task.done()) or self.decision_lock.locked():
            raise ValueError("Finish the current approval first")

        async def review():
            answer = await self.decide(
                Decision("Activate this workflow skill?", details, ("Activate skill", "Keep draft"))
            )
            if answer == "Activate skill":
                try:
                    await asyncio.to_thread(skills.approve, skill)
                    self.app.write(f"Activated {key} for matching future runs.", "/skills")
                except (OSError, ValueError) as exc:
                    self.app.write(clean(str(exc)), "/skills")

        self.approval_task = asyncio.create_task(review())

    async def cmd_rules(self, arg):
        rows = Learning(self.store).rules(self.root)
        return (
            "\n".join(
                f"{quarter} · {rule} · {misses}/{total} ignored · "
                + (
                    f"review candidate (~{estimate_tokens(len(RULES[rule].encode()))} tokens per instruction)"
                    if misses >= 3 and misses * 2 >= total
                    else "observed"
                )
                for quarter, rule, total, misses in rows
                if not arg or quarter.casefold() == arg.casefold()
            )
            or "No rule observations for this workspace and quarter."
        )

    async def cmd_concise(self, arg):
        arg = arg.strip().lower()
        if arg not in {"", "status"}:
            if arg not in styles():
                raise ValueError("Use /concise " + ", ".join(styles()))
            self.cfg.response_style = arg
            self.cfg.save(self.store.home)
            if self.pid:
                self.store.mutate(
                    self.pid, "style.updated", "USER", arg, lambda s: s.update(response_style=arg)
                )
                self.refresh()
        current = (self.state or {}).get("response_style", self.cfg.response_style)
        return f"Response style · {current}"

    async def cmd_caveman(self, arg):
        mode = {"": "terse", "on": "terse", "off": "normal"}.get(arg.lower(), arg.lower())
        return await self.cmd_concise(mode)

    async def cmd_ultracave(self, arg):
        return await self.cmd_caveman(arg or "ultra")

    async def cmd_reset(self, arg):
        self.confirm = ("reset", "")
        return "Detach this session and clear the transcript? /approve or /cancel."

    async def cmd_clear(self, arg):
        self.app.query_one("#feed", RichLog).clear()

    async def cmd_history(self, arg):
        return (
            "\n".join("  ".join(row) for row in self.store.history(self.root, arg))
            or "No matching projects."
        )

    async def cmd_save(self, arg):
        return "Checkpoint " + self.store.snapshot(self.need())

    async def cmd_snap(self, arg):
        if arg.startswith("restore "):
            self.confirm = ("restore", arg[8:].strip())
            return "Restore this project checkpoint? /approve or /cancel."
        return await self.cmd_save(arg)

    async def cmd_title(self, arg):
        if not arg:
            return self.store.get(self.need())[0]["title"]
        if self.pending:
            self.pending = (self.pending[0], arg[:100])
        else:
            self.store.mutate(
                self.need(), "project.renamed", "USER", arg, lambda s: s.update(title=arg[:100])
            )
        return arg[:100]

    async def cmd_retry(self, arg):
        pid = self.need()
        with self.idle_lock():
            s = self.store.get(pid)[0]
            if not arg and unbuilt_legacy_project(s):
                arg = "BUILDER"
            if arg:
                name = arg.upper()
                if name not in s["tasks"]:
                    raise ValueError("Unknown role")
                if s["applied"]:
                    raise ValueError("Undo applied changes before rebuilding a task graph")

                def reset(st):
                    affected = {name}
                    for _ in st["tasks"]:
                        affected.update(
                            r for r, t in st["tasks"].items() if affected.intersection(t["deps"])
                        )
                    for r in affected:
                        st["tasks"][r].update(state="pending", output="")
                    if "BUILDER" in affected:
                        st["changes"] = {}
                    st["phase"] = "ready"

                self.store.mutate(pid, "task.requeued", "USER", name, reset)
            elif s["phase"] == "complete":
                raise ValueError("Choose a task to retry")
        self.start(pid)

    async def cmd_prompt(self, arg):
        pid = self.need()
        s, _, original = self.store.get(pid)
        if not arg:
            return original + "\n" + "\n".join(x["text"] for x in s["revisions"])
        with self.idle_lock():

            def revise(s):
                if s["applied"]:
                    raise ValueError("Start a new project for changes after application")
                last = s["tasks"].get("ASSISTANT", {}).get("output", "")
                s["revisions"].append(
                    {"at": time.time(), "text": arg, "previous_answer": last[:4000],
                     "previous_coverage": [{"id": r["id"], "state": r["state"], "evidence": r["evidence"]} for r in s["requirements"]]}
                )
                for requirement in s["requirements"]:
                    requirement.update(state="pending", evidence="")
                    requirement.pop("review", None)
                s.pop("verification", None)
                s["requirements"].extend(requirements(arg, len(s["requirements"])))
                for t in s["tasks"].values():
                    t.update(state="pending", output="")
                s.update(changes={}, phase="ready", error="")

            self.store.mutate(pid, "prompt.revised", "USER", arg, revise)
        return "Instruction revision saved."

    async def cmd_apply(self, arg):
        state = self.store.get(self.need())[0]
        if unbuilt_legacy_project(state):
            raise ValueError("The previous build produced no files. Run /retry first.")
        if not state["journal"] and (state["phase"] != "complete" or not pending(state)):
            raise ValueError("There is no completed file proposal to apply")
        if arg and not state["journal"] and arg not in pending(state):
            raise ValueError("No staged change for this file")
        self.confirm = ("apply", arg)
        return (
            "Apply the reviewed proposal to the workspace? Inspect /diff, then /approve or /cancel."
        )

    async def cmd_undo(self, arg):
        self.confirm = ("undo", arg)
        return "Reverse the selected Ares changes? /approve or /cancel."

    async def cmd_approve(self, arg):
        if not self.confirm:
            raise ValueError("No pending operation")
        action, value = self.confirm
        self.confirm = None
        if action == "reset":
            await self.cmd_new("")
            await self.cmd_clear("")
            return "Session reset."
        if action == "tool":
            return self.schedule_tool(value, True)
        with self.idle_lock():
            if action == "restore":
                Changes(self.store).restore(self.pid, value)
                return "Restored checkpoint."
            return await asyncio.to_thread(
                Changes(self.store).transfer, self.pid, action, value or None
            )

    async def cmd_compose(self, arg):
        workflow = arg.upper().split()
        if not arg:
            return (
                "Sequence: "
                + (" → ".join(self.cfg.workflow) or "adaptive")
                + "\n/compose ARCHITECT BUILDER REVIEWER VERIFIER or /compose auto"
            )
        if workflow == ["AUTO"]:
            workflow = []
        plan(assess("Build a service"), self.cfg.mode, workflow)
        self.cfg.workflow = workflow
        self.cfg.save(self.store.home)
        return "Workflow saved for new projects."

    async def cmd_worktree(self, arg):
        if arg:
            self.confirm = ("tool", ("worktree.create", {"name": arg}))
            return "Create an isolated detached worktree? /approve or /cancel."
        return await self.execute_tool(("worktree.list", {}), False)

    async def cmd_stop(self, arg):
        if arg.casefold() == "tool":
            if not self.tool_run or self.tool_run.done():
                raise ValueError("No tool running")
            if self.tool_permission == "write":
                raise ValueError("A workspace write is finishing its checkpoint")
            self.tool_run.cancel()
            return "Tool cancellation requested."
        pid = self.need()
        role = arg.upper()

        def request(state):
            if not role:
                state["stop"] = True
            elif role not in state["tasks"] or state["tasks"][role]["state"] == "complete":
                raise ValueError("Select an unfinished role from /tasks")
            elif role not in state.setdefault("holds", []):
                state["holds"].append(role)

        await asyncio.to_thread(
            self.store.mutate, pid, "stop.requested", "USER", role or "Workflow", request
        )
        return f"Pause requested for {role or 'workflow'}."

    async def cmd_bg(self, arg):
        pid = self.need()
        if self.active():
            await self.cmd_stop("")
            await self.work
        with self.idle_lock():
            if self.store.get(pid)[0]["phase"] == "complete":
                raise ValueError("Project is already complete")
        kwargs = (
            {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        self.worker = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ares_agent",
                "--home",
                str(self.store.home),
                "--workspace",
                str(self.root),
                "worker",
                pid,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
        return f"Local worker launched · process {self.worker.pid} · {pid}"

    async def cmd_btw(self, arg):
        if not arg:
            raise ValueError("Use /btw <question>")
        if status := local_status(self.store, self.root, arg, self.pid):
            return status
        if reply := local_reply(arg):
            return reply
        parent = self.pid if self.state and self.state["category"] == "development" else None
        await self.ask_side(arg, parent_project=parent)

    async def ask_side(self, question, *, parent_project, apps=()):
        if self.side and not self.side.done():
            raise ValueError("A side question is already running")
        if not self.cfg.models:
            raise ValueError("Connect a model with /config setup.")
        workspace = self.root
        cfg = copy.deepcopy(self.cfg)
        cfg.workflow = []

        async def ask():
            try:
                # An isolated chat carries its parent checkpoint without holding
                # the development worker lock or replacing the visible mission.
                pid = await asyncio.to_thread(
                    board,
                    self.store,
                    workspace,
                    question,
                    "Project question",
                    cfg,
                    parent_project=parent_project,
                    conversation=True,
                    apps=apps,
                )
                await Engine(self.store, cfg, self.transport, decide=self.decide if apps else None).run(pid)
                s = self.store.get(pid)[0]
                label = "APP QUESTION" if apps else "SIDE QUESTION"
                self.app.write(next(reversed(s["tasks"].values()))["output"], label)
            except Exception as exc:
                self.app.write(clean(str(exc)), "SIDE QUESTION")

        self.side = asyncio.create_task(ask())

    async def cmd_remember(self, arg):
        if not arg:
            raise ValueError("Use /remember <workspace decision or preference>")
        if len(arg) > 1200:
            raise ValueError("Workspace notes can contain up to 1,200 characters.")
        note = uuid4().hex[:8]
        with self.store.connect() as db:
            db.execute("INSERT INTO lessons VALUES(?,?,?,1)", (note, str(self.root), clean(arg)))
        return f"Saved workspace note {note}. Use /memory to review it."

    async def cmd_memory(self, arg):
        parent = self.pid if self.state and self.state["category"] == "development" else None
        brief = project_context(self.store, self.root, parent)
        notes = self.store.approved_notes(self.root)
        if arg:
            if len(arg) > 1200:
                raise ValueError("Search text can contain up to 1,200 characters.")
            results = [
                f"Note {note}  {body}" for note, body in notes if arg.casefold() in body.casefold()
            ]
            if brief:
                results.extend(
                    f"{role}  {body}"
                    for role, body in self.store.search_mission(brief["mission"], arg)
                )
            return "\n\n".join(results) or "No matching notes or mission events."
        lines = [f"Workspace memory · {self.root.name}"]
        if brief:
            lines.extend(
                (f"{brief['objective']} · {brief['status']}", f"Mission {brief['mission']}")
            )
            if brief.get("waiting_for"):
                lines.append(brief["waiting_for"])
        lines.extend(f"{note}  {body}" for note, body in notes)
        return "\n".join(lines)

    async def cmd_learning(self, arg):
        action, _, body = arg.partition(" ")
        root = str(self.root)
        with self.store.connect() as db:
            if not action:
                return (
                    "\n".join(
                        f"{r[0]}  {'enabled' if r[2] else 'draft / disabled'}  {r[1]}"
                        for r in db.execute(
                            "SELECT id,body,enabled FROM lessons WHERE workspace=?", (root,)
                        )
                    )
                    or "No lessons. /learning add <convention>"
                )
            if action == "add" and body:
                lid = uuid4().hex[:8]
                db.execute("INSERT INTO lessons VALUES(?,?,?,0)", (lid, root, clean(body)[:1200]))
                return f"Draft {lid}. Use /learning approve {lid}."
            lid, _, new = body.partition(" ")
            if action == "edit" and new:
                cur = db.execute(
                    "UPDATE lessons SET body=?,enabled=0 WHERE id=? AND workspace=?",
                    (new[:1200], lid, root),
                )
            elif action in {"approve", "disable"}:
                cur = db.execute(
                    "UPDATE lessons SET enabled=? WHERE id=? AND workspace=?",
                    (int(action == "approve"), lid, root),
                )
            elif action == "remove":
                cur = db.execute("DELETE FROM lessons WHERE id=? AND workspace=?", (lid, root))
            else:
                raise ValueError("Use add, edit, approve, disable or remove")
            return "Lesson updated." if cur.rowcount else "Lesson not found."

    async def cmd_budget(self, arg):
        if not arg:
            s = self.store.get(self.pid)[0] if self.pid else vars(self.cfg)
            token_line = "Adaptive tokens" if s["tokens"] is None else f"Token cap {s['tokens']:,}"
            if self.pid:
                _, _, prompt = self.store.get(self.pid)
                fitted = LocalUsageModel(self.store.training_samples(self.pid))
                estimate = fitted.remaining(s, assess(prompt).size)
                token_line += f" · estimated {estimate:,} tokens for unfinished work"
            scope = s.get("time_scope") or (
                "run" if s["seconds"] == DEFAULT_RUN_SECONDS else "mission"
            )
            lines = [f"{token_line}\nCost cap USD {s['budget']} · {s['seconds']} seconds per {scope}"]
            if self.pid and s.get("usage"):
                by_role = {}
                for u in s["usage"]:
                    r = u.get("role", "UNKNOWN")
                    tok = (u.get("input", 0) + u.get("output", 0)) if u.get("reported") else u.get("charged_tokens", 0)
                    by_role[r] = by_role.get(r, 0) + tok
                lines.append("Allocation: " + ", ".join(f"{r}={v:,} tok" for r, v in by_role.items()))
            return "\n".join(lines)
        parts = arg.split()
        key, val = ("budget", parts[0]) if len(parts) == 1 else parts
        if key not in {"budget", "tokens", "seconds"}:
            raise ValueError("Use /budget [tokens|seconds] amount, or /budget off")
        value = (
            None
            if key == "budget" and val == "off" or key == "tokens" and val in {"auto", "off"}
            else bounded(float(val) if key == "budget" else int(val), 0 if key == "budget" else 1)
        )
        if self.pid:
            with self.idle_lock():
                effects = {key: value}
                if key == "seconds":
                    effects["time_scope"] = "mission"
                self.store.mutate(
                    self.pid, "budget.updated", "USER", key, lambda s: s.update(effects)
                )
        else:
            setattr(self.cfg, key, value)
            self.cfg.save(self.store.home)
        return await self.cmd_budget("")

    async def cmd_resume(self, arg):
        if self.active():
            raise ValueError("Pause current work first")
        if arg:
            _, root, _ = self.store.get(arg)
            self.root = root
            pid = arg
        else:
            history = self.store.development_history(self.root) or self.store.history(self.root)
            if not history:
                return "No saved projects."
            pid = history[0][0]
        self.confirm = self.pending = None
        self.select(pid)
        if (
            self.state["phase"] != "complete"
            or self.state.get("auto_pending")
            or pending(self.state)
        ):
            try:
                with self.idle_lock(pid):
                    pass
            except ValueError:
                return "Attached to the running mission."
            self.start(pid)

    async def cmd_diff(self, arg):
        s = self.store.get(self.need())[0]
        body = "\n".join(v["diff"] for k, v in s["changes"].items() if not arg or k == arg)
        if body and hasattr(self.app, "inspect_text"):
            self.app.inspect_text("Proposed changes" + (" / " + arg if arg else ""), body, "diff")
            return None
        return body or "No proposed changes."

    async def cmd_files(self, arg):
        names = sorted(set(await asyncio.to_thread(inventory, self.root)), key=str.casefold)
        if not names:
            return "No supported workspace files."
        self.app.open_files(self.root, names, arg)

    async def cmd_copy(self, arg):
        pid = self.need()
        row = self.store.last_response(pid)
        if row is None:
            return "No agent response to copy."
        role, preview = row
        state = self.store.get(pid)[0]
        body = state["tasks"].get(role, {}).get("output") or preview
        self.app.copy_to_clipboard(clean(body))
        return f"Copied {role.lower()} response."

    async def cmd_recall(self, arg):
        handle = arg.strip()
        if handle.startswith(("W-", "T-", "B-")):
            body = self.store.recall_worklog(self.need(), handle)
        else:
            body = self.store.recall_tool_result(self.need(), handle)
        self.app.inspect_text("Original tool output", body, "text")

    async def cmd_logs(self, arg):
        return "\n".join("  ".join(row) for row in self.store.logs(self.need()))

    async def cmd_rewind(self, arg):
        self.need()
        self.app.action_rewind()

    async def cmd_png(self, arg):
        return f"PNG saved to {await self.app.capture_png(self.store.home / 'screenshots', arg)}"

    async def cmd_model(self, arg):
        if not arg:
            return await self.cmd_models("")
        args = arg.split()
        if args[0].casefold() == "auto" and len(args) == 1:
            return self.select_base_model("auto")
        if len(args) == 2 and args[1].casefold() == "only":
            return self.select_base_model(args[0], only=True)
        if len(args) == 1:
            if args[0].upper() not in {mode.value for mode in Mode}:
                return self.select_base_model(args[0])
            self.cfg.mode = Mode(args[0].upper()).value
            self.cfg.only_model = ""
        else:
            role, ref, *eff = args
            role = role.upper()
            if role not in {
                "ARCHITECT",
                "BUILDER",
                "REVIEWER",
                "SPECIALIST",
                "REPAIR",
                "ASSISTANT",
            }:
                raise ValueError("Unknown model role")
            if ref == "auto":
                self.cfg.roles.pop(role, None)
                self.cfg.efforts.pop(role, None)
            else:
                model = next((m for m in self.cfg.models if m.ref == ref), None)
                if not model or eff and eff[0] not in model.efforts:
                    raise ValueError("Unknown model or unsupported effort")
                self.cfg.roles[role] = ref
                self.cfg.efforts[role] = eff[0] if eff else ""
        self.cfg.save(self.store.home)
        if self.pid and not self.active():
            with self.idle_lock():
                self.store.mutate(
                    self.pid,
                    "model.configured",
                    "USER",
                    arg,
                    lambda s: s.update(mode=self.cfg.mode),
                )
        return "Routing saved. Running workers retain their current configuration."

    async def cmd_config(self, arg):
        if arg in {"setup", "codex", "codex device", "google"}:
            if self.active():
                raise ValueError("Pause before opening the interactive setup wizard")
            from .setup import google_wizard, setup_codex, wizard

            if arg in {"setup", "google"}:
                from textual.app import SuspendNotSupported

                try:
                    with self.app.suspend():
                        await (google_wizard if arg == "google" else wizard)(self.cfg, self.store.home)
                except SuspendNotSupported:
                    raise ValueError(f"Run ares setup{' google' if arg == 'google' else ''} in your terminal.") from None
            else:
                from textual.app import SuspendNotSupported

                from .codex_provider import CodexSignInRequired

                try:
                    await setup_codex(self.cfg, self.store.home, login_if_needed=False)
                except CodexSignInRequired:
                    try:
                        with self.app.suspend():
                            await setup_codex(
                                self.cfg, self.store.home, device=arg.endswith("device")
                            )
                    except SuspendNotSupported:
                        raise ValueError(
                            "Run ares setup codex in your terminal to complete sign-in."
                        ) from None
            self.render_dashboard()
            return "Provider configuration saved."
        if arg.startswith("provider "):
            self.cfg.select_provider(arg.removeprefix("provider ").strip())
            self.cfg.save(self.store.home)
            self.render_dashboard()
            return "Provider selection saved for new projects."
        if arg in {"auto-title on", "auto-title off"}:
            self.cfg.auto_title = arg.endswith("on")
            self.cfg.save(self.store.home)
        if arg in {"auto-apply on", "auto-apply off"}:
            self.cfg.auto_apply_new = arg.endswith("on")
            self.cfg.save(self.store.home)
            return "Automatic creation of verified new files " + (
                "on" if self.cfg.auto_apply_new else "off"
            )
        if arg in {"motion on", "motion off"}:
            self.cfg.reduced_motion = arg.endswith("off")
            self.cfg.save(self.store.home)
            return "Motion " + ("off" if self.cfg.reduced_motion else "on")
        return (
            f"{self.store.home / 'runtime.json'}\nProvider for new projects: {self.cfg.preferred_provider or 'auto'}\n"
            f"Automatic creation: {'on' if self.cfg.auto_apply_new else 'off'}\n"
            "/config setup · /config codex · /config google · /config provider <name|auto> · /config auto-apply <on|off>\n"
            + "\n".join(p.name + " · " + p.endpoint for p in self.cfg.connections)
        )

    async def cmd_tool(self, arg):
        name, _, params = arg.partition(" ")
        if not name:
            return "\n".join(
                f"{k}: {', '.join(t.arguments)} [{t.permission}]" for k, t in TOOLS.items()
            )
        if name not in TOOLS:
            raise ValueError("Unknown tool")
        payload = (name, json.loads(params or "{}"))
        if TOOLS[name].permission == "read":
            return self.schedule_tool(payload, False)
        self.confirm = ("tool", payload)
        return f"Run {name} [{TOOLS[name].permission}]? /approve or /cancel."

    async def execute_tool(self, payload, approved):
        name, args = payload
        result = await Toolbox(self.store, self.cfg, self.need(), self.root).run(
            name, args, approved
        )
        return result["result"]

    def schedule_tool(self, payload, approved):
        if self.tool_run and not self.tool_run.done():
            raise ValueError("Wait for the running tool or use /stop tool")
        name, args = payload
        pid = self.need()
        self.tool_permission = TOOLS[name].permission

        async def execute():
            lock = None
            try:
                if approved:
                    lock = self.idle_lock(pid)
                result = await Toolbox(self.store, copy.deepcopy(self.cfg), pid, self.root).run(
                    name, args, approved
                )
                self.app.write(result["result"], name)
            except Exception as exc:
                self.app.write(clean(str(exc)), name)
            finally:
                if lock:
                    lock.__exit__(None, None, None)

        self.tool_run = asyncio.create_task(execute())
        return "Running " + name + "."
