"""Reusable terminal components. Widgets render state; they do not run agents."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING, cast

from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Collapsible, Input, Label, Select, Static, TextArea
from textual.widgets.text_area import TextAreaTheme

from .animation import Formation
from .config import PALETTE
from .domain import MODE_DETAILS, MODELS, Agent, Mode

if TYPE_CHECKING:
    from .console import Terminal

ROLE_COLORS = {
    "ORCHESTRATOR": PALETTE["crimson"],
    "ARCHITECT": PALETTE["gold"],
    "BUILDER": PALETTE["cyan"],
    "REVIEWER": PALETTE["purple"],
    "VERIFIER": PALETTE["success"],
}


def duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02d}:{seconds:02d}"


class Brand(Static):
    def __init__(self, formation: Formation):
        super().__init__(id="brand")
        self.formation = formation

    def render(self) -> Text:
        return self.formation.render(compact=self.size.width < 76)


class PromptEditor(TextArea):
    BINDINGS = [
        Binding("enter,ctrl+enter", "send", "Send", priority=True),
        Binding("shift+enter,ctrl+j", "newline", "New line", priority=True),
        Binding("tab", "complete", "Complete", priority=True),
        Binding("up", "previous", "Previous"),
        Binding("down", "next", "Next"),
        Binding("escape", "dismiss_suggestions", "Dismiss"),
        Binding("ctrl+p", "previous_history", "Previous prompt"),
        Binding("ctrl+n", "next_history", "Next prompt"),
        Binding("ctrl+e", "expand_pastes", "Expand pasted text", priority=True),
    ]

    def __init__(self):
        super().__init__(
            id="prompt",
            show_line_numbers=False,
            highlight_cursor_line=False,
            placeholder="Describe what you want to build...  / commands  @ files",
        )
        self.register_theme(
            TextAreaTheme(
                "ares",
                base_style=Style(color="#f4f4f5", bgcolor="#0d0d0f"),
                cursor_style=Style(color="#0d0d0f", bgcolor="#f4f4f5"),
            )
        )
        self.theme = "ares"
        self.pastes: dict[str, str] = {}
        self.paste_number = 0

    def expanded_text(self) -> str:
        import re

        return re.sub(
            r"⟪Paste \d+ · [\d,]+ lines?⟫",
            lambda match: self.pastes.get(match[0], match[0]),
            self.text,
        )

    def action_expand_pastes(self) -> None:
        body = self.expanded_text()
        if body != self.text:
            self.load_text(body)
            self.move_cursor(self.document.end)

    async def _on_paste(self, event: events.Paste) -> None:
        if self.read_only:
            return
        lines = event.text.count("\n") + 1
        if len(event.text) < 650 and lines < 8:
            return
        event.prevent_default()
        if len(event.text) + sum(map(len, self.pastes.values())) > 300_000:
            self.app.notify(
                "Paste is too large for this draft. Split the text into smaller submissions.",
                severity="warning",
            )
            event.stop()
            return
        self.paste_number += 1
        label = f"⟪Paste {self.paste_number} · {lines:,} line{'s' if lines != 1 else ''}⟫"
        self.pastes[label] = event.text
        result = self.replace(label, *self.selection, maintain_selection_offset=False)
        self.move_cursor(result.end_location)
        event.stop()

    @property
    def terminal(self) -> Terminal:
        return cast("Terminal", self.app)

    async def action_send(self) -> None:
        await self.terminal.submit_editor()

    def action_newline(self) -> None:
        self.insert("\n")

    def action_complete(self) -> None:
        if not self.terminal.accept_suggestion():
            self.app.action_focus_next()

    def action_previous(self) -> None:
        if not self.terminal.move_suggestion(-1):
            if self.wrapped_document.location_to_offset(self.cursor_location).y == 0 and self.selection.is_empty and self.terminal.sent:
                self.terminal.cycle_history(-1)
            else:
                self.action_cursor_up()

    def action_next(self) -> None:
        if not self.terminal.move_suggestion(1):
            row = self.wrapped_document.location_to_offset(self.cursor_location).y
            if row == self.wrapped_document.height - 1 and self.selection.is_empty and self.terminal.pos < len(self.terminal.sent):
                self.terminal.cycle_history(1)
            else:
                self.action_cursor_down()

    def action_dismiss_suggestions(self) -> None:
        self.terminal.hide_suggestions()
        self.terminal.action_skip_intro()

    def action_previous_history(self) -> None:
        self.terminal.cycle_history(-1)

    def action_next_history(self) -> None:
        self.terminal.cycle_history(1)


class AgentCard(Collapsible):
    def __init__(self, agent: Agent, ascii_only: bool = False):
        self.agent = agent
        self.ascii_only = ascii_only
        self.details = Static(classes="agent-detail")
        super().__init__(
            self.details,
            title=agent.role,
            collapsed=True,
            id=f"agent-{agent.role.lower()}",
            classes="agent-card",
            collapsed_symbol=">" if ascii_only else "▸",
            expanded_symbol="v" if ascii_only else "▾",
        )
        self.styles.border_left = ("solid", ROLE_COLORS[agent.role])

    def refresh_state(self) -> None:
        agent = self.agent
        symbol = {"active": ">", "complete": "+", "queued": "-", "error": "!", "stopped": "!"}.get(
            agent.state, "."
        )
        self.title = f"{symbol} {agent.role}  {agent.progress:>3}%  {agent.state}"
        elapsed = monotonic() - agent.started if agent.started else agent.elapsed
        color = ROLE_COLORS[agent.role]
        text = Text()
        text.append(f"{agent.model}\n", style=f"bold {color}")
        text.append(f"{MODELS.get(agent.model, 'Demo adapter')}\n", style=PALETTE["secondary"])
        text.append(f"{agent.task}\n\n", style=PALETTE["text"])
        filled = agent.progress // 10
        full, empty = ("#", ".") if self.ascii_only else ("━", "─")
        text.append(full * filled + empty * (10 - filled), style=color)
        text.append(f"  {duration(elapsed)}  /  {agent.tokens:,} tok\n", style=PALETTE["muted"])
        text.append(agent.activity, style=PALETTE["muted"])
        if agent.tools:
            text.append("\n\nRECENT TOOLS\n", style=PALETTE["secondary"])
            text.append("\n".join(agent.tools[-3:]), style=PALETTE["muted"])
        self.details.update(text)


class ProjectProposal(Vertical):
    class Launch(Message):
        def __init__(self, title: str, mode: Mode):
            super().__init__()
            self.title, self.mode = title, mode

    class Cancel(Message):
        pass

    def __init__(self, title: str, mode: Mode, live: bool = False):
        super().__init__(id="proposal")
        self.proposed_title = title
        self.mode = mode
        self.live = live

    def compose(self) -> ComposeResult:
        yield Label(
            "MISSION PROPOSAL  /  REVIEW BEFORE LAUNCH"
            if self.live
            else "MISSION PROPOSAL  /  SIMULATED EXECUTION",
            classes="eyebrow crimson",
        )
        yield Input(
            self.proposed_title, placeholder="Name your mission", id="project-title", max_length=80
        )
        with Horizontal(classes="proposal-controls"):
            yield Select(
                [(m.value, m.value) for m in Mode],
                value=self.mode.value,
                allow_blank=False,
                id="proposal-mode",
            )
            if not self.live:
                yield Button("Inspect models", id="inspect-models")
            yield Button("Launch mission", id="launch", variant="primary")
            yield Button("Cancel", id="cancel-proposal")
        yield Static(
            cast("Terminal", self.app).strategy(self.mode)
            if self.live
            else MODE_DETAILS[self.mode],
            id="strategy",
            markup=False,
        )
        if not self.live:
            yield Static(
                "Fixture tools only. No API requests or project file changes.", classes="muted"
            )

    @on(Select.Changed, "#proposal-mode")
    def mode_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, str):
            self.mode = Mode(event.value)
            self.query_one("#strategy", Static).update(
                cast("Terminal", self.app).strategy(self.mode)
                if self.live
                else MODE_DETAILS[self.mode]
            )

    @on(Button.Pressed, "#launch")
    def launch(self) -> None:
        title = self.query_one("#project-title", Input).value.strip()
        if not title:
            self.query_one("#project-title", Input).focus()
            self.app.notify("Give this mission a title.")
            return
        self.post_message(self.Launch(title, self.mode))

    @on(Input.Submitted, "#project-title")
    def title_submitted(self) -> None:
        self.launch()

    @on(Button.Pressed, "#cancel-proposal")
    def cancel(self) -> None:
        self.post_message(self.Cancel())


class StatusBar(Static):
    """Two deliberate lines rather than one impossibly wide status row."""

    def __init__(self):
        super().__init__(id="status-bar")

    def set_state(
        self,
        session,
        agents: list[Agent],
        budget: float,
        active: bool,
        background: bool,
        providers_ready: int,
        ascii_only: bool,
    ) -> None:
        running = sum(a.state == "active" for a in agents)
        context = min(100, round(session.tokens / 32000 * 100))
        utilization = min(100, session.cost / budget * 100)
        color = PALETTE["crimson"] if utilization > 90 else PALETTE["gold"]
        separator = " | " if ascii_only else "  ·  "
        text = Text(" ARES ", style=f"bold {PALETTE['text']} on #782034")
        text.append(f" {session.mode} ", style=PALETTE["gold"])
        title_limit = max(8, min(24, self.size.width - 63))
        text.append(session.title[:title_limit], style=PALETTE["text"])
        text.append(
            separator + f"{running} agents" + separator + f"{session.tokens:,} tok" + separator,
            style=PALETTE["muted"],
        )
        text.append(f"${session.cost:.3f}", style=color)
        text.append(separator + f"{duration(session.elapsed)}\n", style=PALETTE["muted"])
        text.append(
            f" SIM  ctx {context}% / 32k  |  budget {utilization:.1f}%  |  ",
            style=PALETTE["secondary"],
        )
        text.append(f"{providers_ready}/3 demo links", style=PALETTE["success"])
        if active:
            text.append(
                "  |  " + ("1 background job" if background else "executing"),
                style=PALETTE["crimson"],
            )
        else:
            text.append("  |  ready", style=PALETTE["muted"])
        self.update(text)
