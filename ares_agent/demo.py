"""Opt-in, offline presentation of the original scripted prototype."""

import asyncio

from rich.text import Text

from . import __version__
from .components import ROLE_COLORS
from .domain import Mode
from .runtime import DEMO_DIFF, SimulatedRuntime
from .security import clean


class Demo:
    badge = "SIMULATION"

    def __init__(self, root):
        self.root = root
        self.task = None
        self.partial = ""
        self.tokens = 0
        self.agents = {}
        self.mode = Mode.AUTO
        self.title = "No active mission"
        self.diff = ""
        self.log = []

    def attach(self, app):
        self.app = app
        app.dashboard(
            [
                ("WORKSPACE", self.root.name),
                ("SESSION", "New demonstration"),
                ("DIRECTORY", str(self.root)),
                ("MODE", "AUTO / adaptive routing"),
            ],
            [
                "PROVIDERS / SIMULATED",
                "● OpenAI      demo ready",
                "● Anthropic   demo ready",
                "● Local       demo ready",
            ],
            f"v{__version__}   |   4 demo models   |   scripted tools   |   Budget \u00245.00 simulated",
            "RESUME    Offline demonstration",
        )

    def display(self):
        rail = Text("TEAM / SIMULATION\n", style="bold #a1a1aa")
        for role, agent in self.agents.items():
            rail.append("\n▎ " + role + "\n", style="bold " + ROLE_COLORS[role])
            rail.append(f"  {agent.get('model', 'unassigned')}\n")
            rail.append(
                f"  {agent['state'].upper()}  ·  {agent.get('progress', 0)}%\n",
                style="#39e58c" if agent["state"] == "complete" else "#a1a1aa",
            )
        return (
            f"ARES  |  {self.mode.value}  |  {self.title}  |  {self.tokens:,} simulated tokens  |  SIMULATION",
            rail if self.agents else "",
            self.partial,
        )

    async def submit(self, text):
        if text == "/map":
            self.app.action_agent_map()
            return
        if text == "/png" or text.startswith("/png "):
            from .settings import home

            path = await self.app.capture_png(home() / "screenshots", text[4:].strip())
            self.app.write(f"PNG saved to {path}", "SIMULATION")
            return
        if text == "/stop":
            await self.close()
            return
        if text in {"/status", "/agents", "/tasks"}:
            status, rail, partial = self.display()
            self.app.write(f"{status}\n{rail}\n{partial}".strip(), "SIMULATION")
            return
        if text == "/diff":
            self.app.write(self.diff or "No simulated diff yet.", "SIMULATED DIFF")
            return
        if text == "/logs":
            self.app.write("\n".join(self.log) or "No simulated events yet.", "SIMULATED LOG")
            return
        if text.startswith("/model "):
            self.mode = Mode(text.split()[1].upper())
            return
        if text.startswith("/"):
            self.app.write(
                "Demo commands: /status, /agents, /tasks, /model MODE, /stop, /diff, /logs.",
                "SIMULATION",
            )
            return
        if self.task and not self.task.done():
            return
        self.title = clean(text)[:35]
        self.app.write(clean(text), "YOU")
        self.task = asyncio.create_task(self.run(text))

    async def run(self, text):
        self.tokens = 0
        self.agents.clear()
        self.diff = ""
        self.log.clear()
        async for e in SimulatedRuntime(0.45).events(text, self.mode):
            if self.partial and e.kind != "text":
                self.app.write(self.partial.strip(), "SIMULATION", markdown=True)
                self.partial = ""
            if e.kind == "agent":
                self.agents.setdefault(e.role, {}).update(e.data)
            if e.kind == "usage":
                self.tokens += e.data["tokens"]
            if e.kind == "text":
                self.partial += e.data["text"]
            if e.kind == "tool":
                row = f"▸ {e.data['name']}  ·  {e.data['detail']}"
                self.log.append(e.role + "  " + row)
                self.app.write(row, e.role)
            if e.kind == "diff":
                self.diff = DEMO_DIFF

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.partial = ""
