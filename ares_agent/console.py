"""Character-cell dashboard shared by the live and demonstration controllers."""

import asyncio
import json
import re
from collections import Counter, deque
from copy import copy
from pathlib import Path
from time import monotonic
from uuid import uuid4

from rich import box
from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, OptionList, RichLog, Static, TextArea
from textual.widgets.option_list import Option

from . import terminal_fx as fx
from .agent_map import AgentMap
from .apps import CATALOG as APPS
from .changes import pending
from .commands import arguments, fuzzy, suggest
from .components import ROLE_COLORS, ProjectProposal, PromptEditor
from .context import inventory
from .events import Kind
from .mission_widgets import Constellation, RewindBar
from .plugins import CATALOG as PLUGINS
from .screens import Inspector, MissionFiles, Picker
from .security import IMAGE_SUFFIXES, clean, path_for, read_text
from .token_metrics import estimate_tokens

FONT = {
    "A": [" ### ", "## ##", "#####", "## ##", "## ##"],
    "R": ["#### ", "## ##", "#### ", "## ##", "##  #"],
    "E": ["#####", "##   ", "#### ", "##   ", "#####"],
    "S": [" ####", "##   ", " ### ", "   ##", "#### "],
    "-": ["   ", "   ", "###", "   ", "   "],
    "G": [" ####", "##   ", "## ##", "##  #", " ####"],
    "N": ["##  #", "### #", "## ##", "##  #", "##  #"],
    "T": ["#####", "  #  ", "  #  ", "  #  ", "  #  "],
}
HELMET = Path(__file__).with_name("helmet.txt").read_text(encoding="utf-8").splitlines()
INPUT_HINT = "Enter send · Tab complete · @ files · F5 rewind · F7 sidebar · Ctrl+Q quit"
EMPTY_STATE: dict = {}
PULSES = {
    "ARCHITECT": ("λ ", "/λ", "λ/", " λ"),
    "BUILDER": ("╵", "♨", "╽", "♨"),
    "REVIEWER": ("⛨", "◇", "◆", "◇"),
    "VERIFIER": ("⛨", "◈", "◆", "◈"),
    "REPAIR": ("╵", "♨", "✦", "♨"),
}


class Emblem(Static):
    glitch = -1

    def render(self):
        w = self.size.width
        if w < 77 or self.app.size.height < 29:
            return Text("ARES AGENT", style="bold #ffc857")
        rows = Text(no_wrap=True)
        for i, helmet in enumerate(HELMET):
            row = helmet.ljust(27)
            if 4 <= i < 9:
                glyphs = " ".join(FONT[c][i - 4] for c in "ARES-AGENT")
                width = min(90, max(len(glyphs), w - 34))
                word = "".join(glyphs[j * len(glyphs) // width] for j in range(width))
                row += " " * (2 - (i - 4) // 2) + word
            color = f"#ff{int(194 - 87 * i / 13):02x}{int(60 + 26 * i / 13):02x}"
            if self.glitch >= 0 and (i + self.glitch) % 4 == 0:
                shift = (self.glitch % 3) - 1
                row = (" " + row)[1 - shift:] if shift <= 0 else " " + row
                color = "#ff538c" if i % 2 else "#6de0f1"
            rows.append(row[:27], style=color)
            rows.append(row[27:], style=f"bold {color}")
            if i < 13:
                rows.append("\n")
        return rows


class Terminal(App):
    CSS_PATH = "console.tcss"
    TITLE = "ARES AGENT"
    COMMAND_PALETTE_BINDING = "ctrl+shift+p"
    BINDINGS = [
        ("ctrl+q", "quit", "Quit"),
        ("ctrl+k", "commands", "Commands"),
        ("f2", "sessions", "Saved sessions"),
        ("f3", "mission_files", "Mission files"),
        ("f4", "mission_agents", "Agents"),
        ("f5", "rewind", "Rewind"),
        Binding("f7", "toggle_rail", "Toggle agent sidebar", priority=True),
        Binding("f8", "agent_map", "Agent map", priority=True),
        Binding("escape", "escape_picker", "Close picker", priority=True),
    ]

    def __init__(self, controller):
        super().__init__()
        self.control = controller
        self.options = []
        self.sent = []
        self.pos = 0
        self.history_draft = None
        self.sending_draft = None
        self.rail_collapsed = False
        self.map_open = False
        self.map_focus = None
        self.last_display = None
        self.model_options = []
        self.reveals = deque()
        self.reveal_start = 0.0
        self.last_mission = None
        self.mission_totals = None
        self.mission_command = ""
        self.decision_request = None
        self.decision_reply = None
        self.model_only = False
        self.started = self.last_input = self.last_signal = monotonic()
        self.intro = True
        self.last_pulse = -100.0
        self.fx_frame = None
        self.fx_state = None
        self.fx_pid = None
        self.last_role = ""
        self.touched = {}
        self.repairs = Counter()
        self.last_fx_phase = ""
        self.diff_animation = None
        self.celebrated = None
        self.victory_at = -100.0
        self.last_usage_key = None
        self.cached_call = None
        self.budget_warned = False
        self.turns = []
        self.turns_key = None
        self.file_cache = (None, 0.0, [])
        self.file_refresh = None
        self.file_cost = {}
        self.pending_tab = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="head"):
            yield Static("ARES AGENT", id="brandname")
            yield Static(id="product", markup=False)
            yield Button("Connect", id="connect-provider")
            yield Button("F2 Sessions", id="session-picker")
            yield Button("F8 Map", id="map-tab")
            yield Static(self.control.badge, id="badge")
        with Horizontal(id="mission-strip"):
            yield Static(id="mission-progress", markup=False)
            yield Button("F3 Files", id="mission-files")
            yield Button("F4 Agents", id="mission-agents")
            yield Button("Review access", id="mission-access")
            yield Button("", id="mission-action")
        yield RewindBar()
        with Horizontal(id="main"):
            with Vertical(id="left"):
                with VerticalScroll(id="welcome"):
                    yield Emblem(id="emblem")
                    yield Static(id="forge", markup=False)
                    yield Static(id="dash")
                    yield Static(id="resume-row", markup=False)
                yield RichLog(
                    id="feed", wrap=True, markup=False, max_lines=2500, highlight=False, min_width=1
                )
                yield Static(id="partial", markup=False)
                yield Static(id="diff-sweep", markup=False)
                yield Static(id="turn-preview", markup=False)
            with VerticalScroll(id="rail"):
                yield Static(id="radar", markup=False)
                yield Static(id="waterfall", markup=False)
                yield Static(id="team", markup=False)
        with Vertical(id="input-area"):
            with Vertical(id="models-menu"):
                with Horizontal(id="models-header"):
                    yield Static("MODELS", id="models-heading")
                    yield Button("Team", id="model-scope")
                yield Input(placeholder="Filter by model or tier", id="models-search")
                yield OptionList(id="models-options", markup=False)
            with Vertical(id="decision-menu"):
                with Horizontal(id="decision-header"):
                    yield Static("", id="decision-title", markup=False)
                    yield Button("Details", id="decision-toggle")
                yield Static("", id="decision-preview", markup=False)
                with VerticalScroll(id="decision-scroll"):
                    yield Static("", id="decision-details-inline", markup=False)
                yield OptionList(id="decision-options", markup=False)
                yield Input(placeholder="Type a reply and press Enter", id="decision-answer")
            yield OptionList(id="choices", markup=False)
            yield Static(id="activity", markup=False)
            with Horizontal(id="composer"):
                yield PromptEditor()
                yield Static(id="budget-arc", markup=False)
            yield Static(id="paste-hint", markup=False)
            yield Static(INPUT_HINT, id="hints")
        yield Static(id="embers", markup=False)
        with Horizontal(id="status-line"):
            yield Static(id="heartbeat", markup=False)
            yield Static(id="foot", markup=False)
        yield AgentMap()

    def on_mount(self):
        self.query_one("#feed").display = False
        self.query_one("#rail").display = False
        self.query_one("#partial").display = False
        self.query_one("#activity").display = False
        self.query_one("#paste-hint").display = False
        self.query_one("#models-menu").display = False
        self.query_one("#decision-menu").display = False
        for widget in ("rewind-bar", "turn-preview", "diff-sweep", "radar", "waterfall", "budget-arc", "embers", "forge"):
            self.query_one(f"#{widget}").display = False
        self.query_one("#budget-arc").tooltip = "Remaining mission allowance, including reservations"
        self.query_one("#session-picker").display = hasattr(self.control, "store")
        self.query_one("#map-tab").tooltip = (
            "Live handoffs · Tab or click to focus · Space resets · F8 or Esc returns"
        )
        self.query_one("#prompt", PromptEditor).placeholder = "What are we building?"
        self.query_one("#prompt").focus()
        self.control.attach(self)
        self.set_interval(0.05, self.refresh_display)
        self.refresh_display()

    def dashboard(self, rows, providers, meta, previous):
        cfg = getattr(self.control, "cfg", None)
        self.query_one("#connect-provider").display = bool(cfg and not cfg.selectable_models())
        table = Table.grid(expand=True)
        for ratio in (1, 4, 3):
            table.add_column(ratio=ratio, overflow="ellipsis")
        for i, (label, value) in enumerate(rows):
            provider = providers[i] if i < len(providers) else ""
            table.add_row(
                Text(label, style="#92929a"),
                Text(str(value)),
                Text(provider, style="#88c8a0" if i else "#92929a"),
            )
        self.query_one("#dash", Static).update(
            Panel(
                table,
                title=meta,
                title_align="left",
                border_style="#8f673b",
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )
        self.query_one("#resume-row", Static).update(previous)

    def write(self, text, role="ARES", *, markdown=False):
        if not self.query("#feed"):
            return
        self.query_one("#welcome").display = False
        feed = self.query_one("#feed", RichLog)
        feed.display = True
        family = role.split("-")[0]
        color = ROLE_COLORS.get(
            {"BUILD": "BUILDER", "CHECK": "REVIEWER"}.get(family, family),
            "#ebebed" if role == "YOU" else "#ff685d",
        )
        body = str(text)
        if role == "YOU" and (len(body) > 650 or body.count("\n") > 8):
            count = body.count("\n") + 1
            body = body[:240].rstrip() + f"\n… {count:,} lines · /prompt opens the saved text"
        if role == "/diff" and body.startswith("--- "):
            rendered = Syntax(
                body, "diff", theme="monokai", word_wrap=True, background_color="#17171b"
            )
        else:
            rendered = Markdown(body, code_theme="monokai") if markdown else Text(body)
        if role in {"YOU", "ASSISTANT"}:
            feed.write(
                Panel(
                    rendered,
                    title="You" if role == "YOU" else "Ares",
                    title_align="left",
                    border_style="#9d713a" if role == "YOU" else "#727079",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )
        else:
            feed.write(
                Group(Text("▸ " + role, style="bold " + color), Padding(rendered, (0, 0, 1, 2)))
            )

    def reveal(self, text, role):
        cfg = getattr(self.control, "cfg", None)
        if getattr(cfg, "reduced_motion", False) or len(text) < 12 or len(self.reveals) >= 6:
            self.write(text, role, markdown=role != "VERIFIER")
            return
        self.reveals.append((text, role))
        if not self.reveal_start:
            self.reveal_start = monotonic()

    def reveal_preview(self):
        if not self.reveals:
            return ""
        text, role = self.reveals[0]
        duration = min(0.85, max(0.16, len(text) / 420))
        progress = (monotonic() - self.reveal_start) / duration
        if progress >= 1:
            self.reveals.popleft()
            self.write(text, role, markdown=role != "VERIFIER")
            self.reveal_start = monotonic() if self.reveals else 0.0
            return ""
        return text[: max(1, int(len(text) * progress))][-460:] + " ▌"

    def present_changes(self, changes):
        if not self.query("#feed"):
            return
        rows = Text()
        now = monotonic()
        self.touched.update(dict.fromkeys(changes, now))
        if not self.reduced_motion():
            diff_lines = []
            for change in list(changes.values())[:4]:
                for line in change.get("diff", "").splitlines()[2:25]:
                    if line.startswith(("+", "-")):
                        diff_lines.append(line[:110])
                        break
            self.diff_animation = (now, diff_lines[:3]) if diff_lines else None
        for name, change in sorted(changes.items())[:6]:
            marker, color = (
                ("- ", "#ff6578")
                if change["after"] is None
                else ("+ ", "#39e58c")
                if change["before"] is None
                else ("~ ", "#ffc857")
            )
            rows.append(
                marker + name + "\n",
                style=color,
            )
        if len(changes) > 6:
            rows.append(f"and {len(changes) - 6} more\n", style="#a1a1aa")
        self.query_one("#feed", RichLog).write(
            Panel(
                rows,
                title="STAGED FOR VERIFICATION",
                subtitle="F3 inspect files",
                title_align="left",
                subtitle_align="right",
                border_style="#49535b",
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )

    async def decide(self, decision):
        if self.map_open:
            self.action_agent_map()
        reply = asyncio.get_running_loop().create_future()
        self.action_escape_picker()
        self.decision_request, self.decision_reply = decision, reply
        if not decision.choose_any:
            self.notify(decision.title, title="Input needed", timeout=4)
        menu = self.query_one("#decision-menu")
        details = clean(decision.text)
        first = " ".join(details.strip().splitlines()[:2])
        self.query_one("#decision-title", Static).update(decision.title)
        self.query_one("#decision-preview", Static).update(
            first[:177] + ("…" if len(first) > 177 else "")
        )
        self.query_one("#decision-details-inline", Static).update(details)
        self.query_one("#decision-scroll").display = False
        self.query_one("#decision-toggle", Button).label = "Details"
        answer = self.query_one("#decision-answer", Input)
        answer.value = ""
        answer.display = decision.freeform
        choices = list(decision.choices) + (
            ["Defer"] if decision.freeform or not decision.choices else []
        )
        picker = self.query_one("#decision-options", OptionList)
        picker.clear_options()
        picker.add_options(Option(Text(choice), id=str(i)) for i, choice in enumerate(choices))
        picker.highlighted = 0 if decision.choose_any and decision.start_first else len(choices) - 1
        menu.display = True
        self.query_one("#hints", Static).update(
            "↓ choices    Enter choose    Esc defer    Details shows full request"
        )
        if not getattr(self.control.cfg, "reduced_motion", False):
            menu.styles.opacity = 0.7
            menu.styles.animate("opacity", 1.0, duration=0.16)
        (answer if decision.freeform else picker).focus()
        try:
            return await reply
        finally:
            self.decision_request = self.decision_reply = None
            menu.display = False
            self.query_one("#hints", Static).update(INPUT_HINT)
            self.query_one(PromptEditor).focus()

    def settle_decision(self, value=None):
        if self.decision_reply and not self.decision_reply.done():
            self.decision_reply.set_result(value)

    @on(OptionList.OptionSelected, "#decision-options")
    def select_decision(self, event):
        decision = self.decision_request
        if decision:
            i = event.option_index
            value = decision.choices[i] if i < len(decision.choices) else None
            self.settle_decision(value if decision.freeform or decision.choose_any or i == 0 else None)

    @on(Input.Submitted, "#decision-answer")
    def type_decision(self, event):
        if self.decision_request and self.decision_request.freeform and event.value.strip():
            self.settle_decision(event.value.strip())

    @on(Button.Pressed, "#decision-toggle")
    def toggle_decision_details(self, event):
        details = self.query_one("#decision-scroll")
        details.display = not details.display
        event.button.label = "Hide" if details.display else "Details"

    def inspect_text(self, title, text, lexer):
        self.push_screen(Inspector(title, text, lexer))

    def open_files(self, root, names, query):
        async def open_selected(path):
            if path is None:
                return
            try:
                content, _ = await asyncio.to_thread(read_text, root, path)
            except (OSError, ValueError) as exc:
                self.write(clean(str(exc)), "FILES")
                return
            self.inspect_text(path, clean(content), Syntax.guess_lexer(path, content))

        self.push_screen(Picker("Workspace files", [(n, n) for n in names], query), open_selected)

    def refresh_display(self):
        if not self.is_running or not self.is_mounted or not self.query("#foot"):
            return
        status, team, partial = self.control.display()
        revealed = self.reveal_preview()
        if self.map_open:
            self.query_one(AgentMap).paint()
            return
        preview = partial or revealed
        role = getattr(self.control, "activity", lambda: "")()
        reduce = self.reduced_motion()
        self.update_mission_strip(reduce)
        family = {"BUILD": "BUILDER", "CHECK": "REVIEWER"}.get(
            role.split("-")[0], role.split("-")[0]
        )
        frames = PULSES.get(family, ("·", "•", "●", "•"))
        spinner = frames[0 if reduce else int(monotonic() * 5) % len(frames)]
        action = {
            "ASSISTANT": "(•‿•)  thinking",
            "ARCHITECT": "(•̀ᴗ•́)  sketching the plan",
            "BUILDER": "(●'◡'●)  building",
            "REVIEWER": "(^_~)  locking in",
            "VERIFIER": "(⌐■_■)  running checks",
            "REPAIR": "(•̀ᴗ•́)  making repairs",
        }.get(
            {"BUILD": "BUILDER", "CHECK": "REVIEWER"}.get(role.split("-")[0], role.split("-")[0]),
            "(•_•)  routing",
        )
        torch = ""
        state = getattr(self.control, "state", None) or EMPTY_STATE
        if role and state.get("category") == "development":
            tasks = state.get("tasks", {})
            done = sum(task["state"] == "complete" for task in tasks.values())
            torch = "  │ " + "▏▂▄▆█"[min(4, round(4 * done / max(1, len(tasks))))] + "♨"
            if not reduce and monotonic() - self.last_signal >= 30 and not self.decision_request:
                torch += ("  ~", "  ˚~", "  ~°")[int(monotonic()) % 3] + " quiet 30s+"
        activity = f" {spinner}  {action}…   {role}{torch}   ·   /stop pause" if role else ""
        self.update_chrome(state, role, reduce)
        title = self.session_title()
        display_state = (
            status,
            team,
            preview,
            activity,
            title,
            self.size,
            self.query_one("#feed").display,
        )
        if display_state == self.last_display:
            return
        self.last_display = display_state
        self.query_one("#foot", Static).update(status)
        self.query_one("#product", Static).update(Text(title, no_wrap=True, overflow="ellipsis"))
        rail = self.query_one("#rail")
        rail.display = not self.rail_collapsed and bool(team) and self.size.width >= 95 and self.query_one("#feed").display
        self.query_one("#team", Static).update(team)
        live = self.query_one("#partial", Static)
        live.display = bool(preview)
        live.update(preview[-1400:])
        status_line = self.query_one("#activity", Static)
        status_line.display = bool(activity)
        status_line.update(activity)

    def reduced_motion(self):
        return bool(getattr(getattr(self.control, "cfg", None), "reduced_motion", False))

    def update_chrome(self, state, role, reduced):
        now = monotonic()
        step = int(now * 6)
        frame = (0 if reduced else step, reduced, self.size)
        if self.fx_frame == frame and self.fx_state is state and self.last_role == role:
            return
        fresh = self.fx_state is not state
        self.fx_state, self.fx_frame = state, frame
        pid = state.get("id")
        if pid != self.fx_pid:
            self.fx_pid = pid
            self.touched.clear()
            self.repairs.clear()
            self.turns, self.turns_key = [], None
            self.query_one(RewindBar).count = 0
            self.preview_turn(0)
            self.budget_warned = False
            self.last_usage_key = None
            self.cached_call = None
            self.last_fx_phase = ""
            fresh = True
        if role != self.last_role:
            self.last_signal = now
            if role and not reduced:
                team = self.query_one("#team", Static)
                team.styles.opacity = 0.60
                team.styles.offset = (2, 0)
                team.styles.animate("opacity", 1.0, duration=0.28)
                self.set_timer(.09, lambda: setattr(team.styles, "offset", (1, 0)))
                self.set_timer(.18, lambda: setattr(team.styles, "offset", (0, 0)))
            self.last_role = role
        self.render_startup(now, reduced)
        mission = bool(pid and state.get("category") != "conversation")
        bar = self.query_one(RewindBar)
        bar.display = mission and self.size.width >= 42
        if fresh and mission and not bar.dragging:
            bar.count = max(len(self.turns), sum(t["state"] == "complete" for t in state["tasks"].values()))
            bar.refresh()
        phase = state.get("phase")
        verified = (
            state.get("verification", {}).get("level") == "runtime"
            and state.get("verification", {}).get("status") == "passed"
        )
        won = mission and phase == "complete" and not pending(state) and not state.get("journal") and verified
        if won and self.last_fx_phase and self.last_fx_phase != "complete" and self.celebrated != pid:
            self.celebrated = pid
            self.victory_at = now
            self.write(fx.victory(state), "VICTORY")
        if mission:
            self.last_fx_phase = phase if won or phase != "complete" else "review"
        brand = self.query_one("#brandname", Static)
        brand.styles.color = "#ffc176" if won else "#f4f4f5"
        if fresh:
            brand.update("⛨ ARES AGENT" if won else "ARES AGENT")
        sparks = self.query_one("#embers", Static)
        sparks.display = not reduced and self.size.height >= 28
        if sparks.display:
            sparks.update(fx.embers(self.size.width, step, victory=won and now - self.victory_at < 1.8))
        heartbeat = self.query_one("#heartbeat", Static)
        pulse = now - self.last_pulse
        frame = min(3, int(pulse * 7)) if pulse < 0.7 and not reduced else 0
        heartbeat.update(Text(("───", "─╱╲─", "╱╲──", "──╱╲")[frame], style="#75cbc3" if frame else fx.STEEL))
        self.render_mission_graphics(state, mission, fresh, now, reduced)
        saver_ready = (
            not self.map_open and not reduced and now - self.last_input >= 300 and not role and not self.decision_request
            and len(self.screen_stack) == 1 and not getattr(self.control, "pending", None)
            and not any(task and not task.done() for task in (
                getattr(self.control, "side", None), getattr(self.control, "tool_run", None)
            )) and not self.query_one(PromptEditor).text
        )
        if saver_ready and getattr(self.control, "store", None):
            names = [title for _, title, _ in self.control.store.development_history(
                self.control.workspace_base, include_nested=True
            )[:12]]
            if names:
                self.push_screen(Constellation(names), lambda _: self.note_input())
            self.note_input()

    def render_startup(self, now, reduced):
        forge = self.query_one("#forge", Static)
        emblem = self.query_one(Emblem)
        elapsed = now - self.started
        forge.display = self.intro and not reduced and elapsed < 1.55 and self.size.height >= 24
        if forge.display:
            forge.update(fx.forge(elapsed))
        glitch = int(elapsed * 10) if forge.display and elapsed < 0.55 else -1
        if glitch != emblem.glitch:
            emblem.glitch = glitch
            emblem.refresh()

    def render_mission_graphics(self, state, mission, fresh, now, reduced):
        radar = self.query_one("#radar", Static)
        waterfall = self.query_one("#waterfall", Static)
        radar.display = not self.rail_collapsed and mission and self.size.width >= 105 and self.size.height >= 26
        show_waterfall = radar.display and bool(state.get("usage"))
        refresh_waterfall = show_waterfall and (fresh or not waterfall.display)
        waterfall.display = show_waterfall
        if radar.display:
            recent = {name for name, stamp in self.touched.items() if now - stamp <= 15}
            paths = list(dict.fromkeys([*reversed(self.touched), *state["changes"], *(
                name for task in state["tasks"].values() for name in task.get("paths", ())
            )]))
            paths.sort(key=lambda name: (-self.repairs[name], name not in recent))
            radar.update(fx.radar(paths, recent, self.repairs, 0 if reduced else now % 3 * 2.094,
                                  not reduced and int(now * 4) % 2 == 0))
        if refresh_waterfall:
            waterfall.update(fx.waterfall(state["usage"]))
        if fresh and state.get("usage"):
            call = state["usage"][-1]
            if call.get("reported") and call.get("id") != self.last_usage_key:
                key = (call.get("model"), call.get("cached", 0))
                if self.cached_call and self.cached_call[0] == key[0] and self.cached_call[1] and not key[1]:
                    self.notify("The latest call reported zero cached input", title="Cache", timeout=4)
                self.cached_call, self.last_usage_key = key, call.get("id")
        arc = self.query_one("#budget-arc", Static)
        if fresh:
            remaining, label = fx.budget_arc(state)
            arc.display = remaining is not None
            arc.update(label)
            if remaining is not None and remaining <= .15 and not self.budget_warned:
                self.notify(f"{remaining:.0%} of the configured allowance remains", title="Budget", severity="warning")
                self.budget_warned = True
            elif remaining is None or remaining > .20:
                self.budget_warned = False
        sweep = self.query_one("#diff-sweep", Static)
        sweep.display = False
        if self.diff_animation and not reduced:
            started, lines = self.diff_animation
            progress = (now - started) / .62
            if progress < 1:
                rich = Text()
                for line in lines:
                    rich.append(line[:max(1, round(len(line) * progress))] + "\n",
                                style="#ff6578" if line.startswith("-") else "#69ed9a")
                sweep.update(rich)
                sweep.display = True
            else:
                self.diff_animation = None

    def mission_event(self, event):
        self.last_signal = monotonic()
        if event.kind == Kind.TOOL:
            self.last_pulse = self.last_signal
        elif event.kind == Kind.DONE:
            self.turns_key = None
        elif event.kind == Kind.CHECK_FAILED:
            state = self.control.state or {}
            role = state.get("tasks", {}).get(event.role, {})
            affected = role.get("paths") or [name for name in state.get("changes", ()) if name in event.text]
            self.repairs.update(affected)
            self.damage()
        if not self.map_open and event.kind == Kind.ESCALATE and "cache" in event.text.casefold():
            self.notify(event.text, title="Cache", timeout=4)

    def damage(self, fatal=False):
        if self.map_open:
            return
        self.notify("Mission blocked" if fatal else "A check found an issue", title="Mission",
                    severity="error" if fatal else "warning", timeout=4)
        if self.reduced_motion():
            return
        strip = self.query_one("#mission-strip")
        strip.styles.border_bottom = ("solid", "#ff5267")
        self.set_timer(.45, lambda: setattr(strip.styles, "border_bottom", ("solid", "#383840")))
        if fatal:
            feed = self.query_one("#feed")
            feed.styles.offset = (1, 0)
            self.set_timer(.09, lambda: setattr(feed.styles, "offset", (-1, 0)))
            self.set_timer(.18, lambda: setattr(feed.styles, "offset", (0, 0)))

    def note_input(self):
        self.last_input = monotonic()

    async def on_event(self, event):
        if isinstance(event, (events.Key, events.MouseDown, events.Paste)):
            self.note_input()
        await super().on_event(event)

    def load_turns(self):
        store = getattr(self.control, "store", None)
        pid = getattr(self.control, "pid", None)
        if not store or not pid:
            return
        state = self.control.state or EMPTY_STATE
        key = (pid, sum(t["state"] == "complete" for t in state.get("tasks", {}).values()))
        if self.turns_key != key:
            self.turns = store.terminal_turns(pid)
            self.turns_key = key
        self.query_one(RewindBar).count = len(self.turns)

    def preview_turn(self, index):
        bar = self.query_one(RewindBar)
        preview = self.query_one("#turn-preview", Static)
        index = max(0, index)
        if index >= len(self.turns):
            bar.position = None
            preview.display = False
        else:
            role, body = self.turns[index]
            bar.position = index
            preview.update(Text.assemble((f"{role}  ·  turn {index + 1}/{len(self.turns)}\n", "bold #ffc176"), body))
            preview.display = True
        bar.refresh()

    def action_rewind(self):
        if len(self.screen_stack) != 1:
            return
        self.load_turns()
        bar = self.query_one(RewindBar)
        if not bar.display or not self.turns:
            self.notify("No completed agent turns yet")
            return
        bar.focus()
        self.preview_turn(bar.count - 1)

    async def capture_png(self, directory, filename=""):
        from .terminal_capture import save_png

        name = filename or f"ares-{uuid4().hex[:8]}.png"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,75}\.png", name, re.I):
            raise ValueError("Use a simple filename ending in .png")
        rows = tuple(tuple(strip) for strip in self.screen._compositor.render_strips())
        try:
            return await asyncio.to_thread(save_png, directory / name, self.size, rows)
        except FileExistsError:
            raise ValueError("A screenshot with that name already exists. Choose another name.") from None

    def session_title(self):
        state = getattr(self.control, "state", None)
        root = getattr(self.control, "root", None)
        if state and root:
            return f"{root.name}  /  {state['title']}"
        return str(root) if root else "AUTONOMOUS DEVELOPMENT ENVIRONMENT"

    @on(Button.Pressed, "#session-picker")
    def action_sessions(self):
        if len(self.screen_stack) != 1:
            return
        store = getattr(self.control, "store", None)
        root = getattr(self.control, "root", None)
        if not store or not root:
            return
        rows = store.history(root)
        if not rows:
            self.notify("No saved sessions in this workspace")
            return
        current = self.control.pid
        options = [
            (pid, f"{'●' if pid == current else '○'}  {label}  ·  {phase}  ·  {pid}")
            for pid, label, phase in rows
        ]

        async def resume(pid):
            if pid is not None and pid != self.control.pid:
                await self.run_control_command("/resume " + pid)

        self.push_screen(Picker("Saved sessions", options), resume)

    def update_mission_strip(self, reduced):
        state = getattr(self.control, "state", None)
        strip = self.query_one("#mission-strip")
        if not state or state["category"] == "conversation":
            strip.display = False
            self.last_mission = None
            self.mission_totals = None
            return
        strip.display = True
        phase = state["phase"]
        # Pulse the current step while work runs. Filled cells reflect completed tasks.
        pulse = int(monotonic() * 4) % 4 if phase == "running" and not reduced else 0
        width = self.size.width
        active = bool(self.control.active())
        if (
            self.last_mission
            and self.last_mission[0] is state
            and self.last_mission[1:] == (pulse, width, active)
        ):
            return
        self.last_mission = (state, pulse, width, active)
        tasks = state["tasks"]
        done = sum(t["state"] == "complete" for t in tasks.values())
        waiting = any(
            t.get(key)
            for t in tasks.values()
            for key in ("pending_question", "pending_repair", "pending_workspace", "pending_npm")
        )
        staged = len(pending(state))
        applied = len(state["applied"])
        totals = (state["id"], done, staged, applied, phase)
        if self.mission_totals and totals != self.mission_totals and not reduced:
            strip.styles.background = "#20423a" if applied > self.mission_totals[3] else "#46313b"
            strip.styles.animate("background", "#141419", duration=0.5)
        self.mission_totals = totals
        title, command = phase.capitalize(), ""
        if phase == "running":
            command = "/stop"
        elif phase in {"ready", "blocked", "paused"} and not active:
            command = "/retry"
        elif phase == "complete" and (staged or state["journal"]):
            title = "Ready for review"
            if not active:
                command = "/apply"
        if waiting and phase in {"paused", "running"}:
            title = "Needs input"
        self.mission_command = command
        access = self.query_one("#mission-access", Button)
        access.display = width >= 105
        access.label = "Full access" if state.get("access_mode") == "full" else "Review access"
        access.disabled = phase == "running"
        action = self.query_one("#mission-action", Button)
        action.display = bool(command)
        action.label = {"/stop": "Pause", "/retry": "Resume", "/apply": "Review"}.get(command, "")
        cells = 8 if width >= 85 else 4
        filled = cells * done // max(1, len(tasks))
        summary = Text(no_wrap=True, overflow="ellipsis")
        if width >= 72:
            summary.append("━" * filled, style="#39e58c")
            if filled < cells and phase == "running":
                summary.append(("╸", "━", "╺", "─")[pulse], style="#ffc857")
                filled += 1
            summary.append("─" * (cells - filled) + "  ", style="#666672")
        summary.append(title, style="bold #ffc857" if waiting else "bold #f4f4f5")
        if width >= 82:
            summary.append(f"  {done}/{len(tasks)} steps", style="#a1a1aa")
        summary.append(f"  {staged} staged  ·  {applied} applied", style="#9ee1d1")
        if width >= 122 and staged:
            summary.append("  ◇ autosaved", style="#b89ac2")
        self.query_one("#mission-progress", Static).update(summary)

    @on(Button.Pressed, "#mission-action")
    async def run_mission_action(self):
        if self.mission_command:
            await self.run_control_command(self.mission_command)

    async def run_control_command(self, command):
        try:
            await self.control.submit(command)
        except (ValueError, OSError) as exc:
            self.write(clean(str(exc)), "ATTENTION")

    @on(Button.Pressed, "#connect-provider")
    async def connect_provider(self):
        if not self.decision_request:
            await self.run_control_command("/connect")

    @on(Button.Pressed, "#mission-files")
    def action_mission_files(self):
        if len(self.screen_stack) != 1 or not getattr(self.control, "state", None):
            return
        pid = self.control.pid

        async def review(name):
            if name is not None and self.control.pid == pid:
                await self.run_control_command("/apply " + name)

        self.push_screen(MissionFiles(self.control), review)

    @on(Button.Pressed, "#mission-agents")
    def action_mission_agents(self):
        state = getattr(self.control, "state", None)
        if len(self.screen_stack) != 1 or not state:
            return
        hive = state.get("hive") or {}
        workers_by_task = {w.get("task_id"): w for w in (hive.get("workers") or {}).values()}
        items = [
            (
                r,
                f"{r:<13}  {(workers_by_task[r]['name'] + '  ') if r in workers_by_task else ''}{t.get('lifecycle', t['state'])}",
            )
            for r, t in state["tasks"].items()
        ]

        def inspect(role):
            if role is None or self.control.pid != state["id"]:
                return
            task = self.control.state["tasks"].get(role)
            if task is None:
                return
            w = workers_by_task.get(role)
            lines = []
            if w:
                lines.append(f"Worker  {w.get('name')} ({w.get('worker_id')}) · Role {w.get('parent_role')}")
                lines.append(f"Complexity  {w.get('complexity_score', 0):.0f}/100")
            lines.extend([
                f"State  {task.get('lifecycle', task['state'])}",
                f"Model  {task['model'] or 'unassigned'}",
            ])
            if task["deps"]:
                lines.append("Depends on  " + ", ".join(task["deps"]))
            if task.get("paths"):
                lines.extend(["", "Assigned files", *task["paths"]])
            if rd := (hive.get("routing_decisions") or {}).get(role):
                lines.extend(["", "Routing rationale", rd.get("explanation", "")])
            question = task.get("pending_question") or {}
            workspace = task.get("pending_workspace") or {}
            detail = (
                (f"Generate and verify {task['pending_npm']}" if task.get("pending_npm") else "")
                or question.get("prompt")
                or workspace.get("reason")
                or "\n".join(task.get("pending_repair", []))
                or task.get("assignment")
            )
            lines.extend(["", detail or "", "", task.get("output", "")])
            self.inspect_text(role, "\n".join(lines).strip(), "text")

        self.push_screen(Picker("Mission agents", items), inspect)

    @on(Button.Pressed, "#mission-access")
    async def choose_access(self):
        await self.run_control_command("/access")

    def open_models(self):
        if self.decision_request:
            return
        if self.map_open:
            self.action_agent_map()
        cfg = self.control.cfg
        self.model_only = bool(cfg.only_model)
        self.query_one("#model-scope", Button).label = "One model" if self.model_only else "Team"
        self.model_options = [("auto", "AUTO  ·  restore team routing")] + [
            (m.ref, f"{m.ref}   ·   {m.tier}") for m in cfg.selectable_models()
        ]
        self.hide_suggestions()
        self.query_one("#models-menu").display = True
        search = self.query_one("#models-search", Input)
        search.value = ""
        self.filter_models("")
        search.focus()

    def filter_models(self, query):
        widget = self.query_one("#models-options", OptionList)
        widget.clear_options()
        widget.add_options(
            Option(label, id=ref)
            for ref, label in self.model_options
            if query.casefold() in label.casefold()
        )
        widget.highlighted = (
            next(
                (
                    i
                    for i, option in enumerate(widget.options)
                    if option.id == (self.control.cfg.base_model or "auto")
                ),
                0,
            )
            if widget.option_count
            else None
        )

    @on(Input.Changed, "#models-search")
    def change_model_search(self, event):
        self.filter_models(event.value)

    @on(Input.Submitted, "#models-search")
    def submit_model_search(self):
        picker = self.query_one("#models-options", OptionList)
        if picker.highlighted_option:
            self.choose_model(picker.highlighted_option.id)

    @on(OptionList.OptionSelected, "#models-options")
    def model_selected(self, event):
        self.choose_model(event.option.id)

    def choose_model(self, ref):
        self.write(self.control.select_base_model(ref, only=self.model_only), "/models")
        self.action_escape_picker()

    @on(Button.Pressed, "#model-scope")
    def toggle_model_scope(self, event):
        self.model_only = not self.model_only
        event.button.label = "One model" if self.model_only else "Team"
        self.query_one("#models-search").focus()

    def action_toggle_rail(self):
        if len(self.screen_stack) == 1 and not self.map_open:
            self.rail_collapsed = not self.rail_collapsed
            self.fx_frame = self.last_display = None
            self.refresh_display()

    @on(Button.Pressed, "#map-tab")
    def action_agent_map(self):
        if len(self.screen_stack) != 1 or self.decision_request:
            return
        tab = self.query_one(AgentMap)
        self.map_open = not self.map_open
        tab.display = self.map_open
        if self.map_open:
            self.map_focus = self.focused
            tab.paint()
            tab.focus()
        else:
            focus = self.map_focus
            if not focus or not focus.is_mounted or not focus.display or focus.id == "map-tab":
                focus = self.query_one(PromptEditor)
            self.map_focus = None
            focus.focus()

    def action_escape_picker(self):
        if self.map_open:
            self.action_agent_map()
            return
        if self.decision_request:
            self.settle_decision()
            return
        self.query_one("#models-menu").display = False
        self.preview_turn(len(self.turns))
        self.hide_suggestions()
        self.query_one(PromptEditor).focus()

    def check_action(self, action, parameters):
        if self.map_open and action not in {"agent_map", "escape_picker", "quit"}:
            return False
        if action == "escape_picker" and len(self.screen_stack) > 1:
            return False
        return super().check_action(action, parameters)

    def on_key(self, event: events.Key):
        if event.key != "down" or len(self.screen_stack) > 1:
            return
        if self.query_one("#models-search").has_focus:
            self.query_one("#models-options").focus()
            event.prevent_default()
            event.stop()

        if self.query_one("#decision-answer").has_focus:
            self.query_one("#decision-options").focus()
            event.prevent_default()
            event.stop()

    def action_commands(self):
        editor = self.query_one(PromptEditor)
        editor.load_text("/")
        editor.move_cursor(editor.document.end)
        editor.focus()

    def strategy(self, mode):
        from .routing import assess, ranked
        from .strategy import choose

        prompt = self.control.pending[0] if self.control.pending else ""
        config = copy(self.control.cfg)
        config.mode = mode.value
        assessment = assess(prompt)
        stats = self.control.store.stats()
        graph, _ = choose(config, assessment, prompt, stats)
        path = " → ".join(role for role, _ in graph)
        try:
            first = ranked(
                config,
                graph[0][0],
                mode.value,
                len(prompt.encode()) + 600,
                stats,
                config.budget,
                project=assessment.size,
            )[0]
        except ValueError:
            return f"{assessment.size.capitalize()} project · {path}"
        return f"{assessment.size.capitalize()} project · {path}\nStarts with {first.ref}"

    async def sync_proposal(self):
        pending = getattr(self.control, "pending", None)
        widgets = list(self.query(ProjectProposal))
        left = self.query_one("#left")
        left.set_class(bool(pending), "proposing")
        if not pending:
            for widget in widgets:
                await widget.remove()
        elif not widgets:
            from .domain import Mode

            await left.mount(ProjectProposal(pending[1], Mode(self.control.cfg.mode), live=True))

    @on(ProjectProposal.Launch)
    async def launch_proposal(self, event):
        previous = self.control.cfg.mode
        try:
            self.control.cfg.mode = event.mode.value
            await self.control.submit("/launch " + event.title)
        except (ValueError, OSError) as exc:
            self.notify(str(exc), severity="error")
        finally:
            self.control.cfg.mode = previous
        await self.sync_proposal()
        self.query_one(PromptEditor).focus()

    @on(ProjectProposal.Cancel)
    async def cancel_proposal(self):
        await self.control.submit("/cancel")
        await self.sync_proposal()

    @on(TextArea.Changed, "#prompt")
    def changed(self, event):
        self.note_input()
        value = event.text_area.text
        pasted = sum(value.count(label) for label in event.text_area.pastes)
        hint = self.query_one("#paste-hint", Static)
        hint.display = bool(pasted)
        hint.update(f" {pasted} folded paste{'s' if pasted != 1 else ''} · Ctrl+E expand")
        if value:
            self.intro = False
        self.refresh_suggestions()

    def refresh_suggestions(self):
        editor = self.query_one(PromptEditor)
        row, column = editor.cursor_location
        line = editor.document.get_line(row)
        before = line[:column]
        options = []
        file_part = re.search(r'(?<![\w@])@("[^"\n]*|[\w./-]*)$', before)
        if file_part and getattr(self.control, "root", None):
            root = self.control.root
            cached_root, refreshed, names = self.file_cache
            if root != cached_root or monotonic() - refreshed > 15:
                if not self.file_refresh or self.file_refresh.done():
                    self.file_refresh = asyncio.create_task(self.load_completion_files(root))
                if root != cached_root:
                    names = []
            query = file_part[1].strip('"')
            end = column + len(re.match(r"[\w./-]*", line[column:])[0])
            if file_part[1].startswith('"') and '"' in line[column:]:
                end = column + line[column:].index('"') + 1
            best = sorted((name for name in names if fuzzy(query, name)),
                          key=lambda name: -fuzzy(query, name))[:8]
            for name in best:
                token = name if re.fullmatch(r"[\w./-]+\.[\w-]+", name) else json.dumps(name, ensure_ascii=False)
                if Path(name).suffix.lower() in IMAGE_SUFFIXES:
                    try:
                        path_for(root, name, image=True)
                    except (OSError, ValueError):
                        continue
                    options.append((f"@{token}", f"{name}  ·  image reference", row, file_part.start(), end))
                    continue
                if name not in self.file_cost:
                    try:
                        self.file_cost[name] = estimate_tokens(path_for(root, name).stat().st_size)
                    except (OSError, ValueError):
                        continue
                options.append((f"@{token}", f"{name}  ·  +{self.file_cost[name]:,} tok est", row, file_part.start(), end))
        elif row == 0 and before.startswith("/") and len(before) < 180:
            if not any(char.isspace() for char in before):
                end = column + len(re.match(r"\S*", line[column:])[0])
                options = [(c.name, f"{c.name:12} {c.description}", row, 0, end) for c in suggest(before)]
            else:
                fragment = re.search(r"\S*$", before)
                command, *completed = before[:fragment.start()].split()
                cfg = getattr(self.control, "cfg", None)
                models = tuple(m.ref for m in cfg.selectable_models()) if cfg else ()
                candidates = arguments(command, completed, models=models, plugins=PLUGINS, apps=APPS)
                end = column + len(re.match(r"\S*", line[column:])[0])
                options = [
                    (item, item, row, fragment.start(), end)
                    for item in sorted(candidates, key=lambda item: -fuzzy(fragment[0], item))
                    if fuzzy(fragment[0], item)
                ][:8]
        if options == self.options:
            return
        self.options = options
        widget = self.query_one("#choices", OptionList)
        widget.clear_options()
        widget.add_options([item[1] for item in options])
        widget.display = bool(self.options)
        if self.options:
            widget.highlighted = 0

    async def load_completion_files(self, root):
        names = await asyncio.to_thread(inventory, root, images=True)
        self.file_cache = (root, monotonic(), names)
        self.file_cost.clear()
        if self.is_running and self.is_mounted:
            self.refresh_suggestions()
            editor = self.query_one(PromptEditor)
            if self.options and editor.has_focus and self.pending_tab == (editor.text, editor.cursor_location):
                self.accept_suggestion()
        self.pending_tab = None

    def move_suggestion(self, delta):
        if not self.options:
            return False
        w = self.query_one("#choices", OptionList)
        w.highlighted = ((w.highlighted or 0) + delta) % len(self.options)
        return True

    def accept_suggestion(self):
        self.refresh_suggestions()
        if not self.options:
            if self.file_refresh and not self.file_refresh.done():
                editor = self.query_one(PromptEditor)
                self.pending_tab = (editor.text, editor.cursor_location)
                return True
            return False
        value, _, row, start, end = self.options[self.query_one("#choices", OptionList).highlighted or 0]
        editor = self.query_one(PromptEditor)
        result = editor.replace(value + " ", (row, start), (row, end), maintain_selection_offset=False)
        editor.move_cursor(result.end_location)
        return True

    @on(OptionList.OptionSelected, "#choices")
    def select_choice(self):
        self.accept_suggestion()

    def hide_suggestions(self):
        self.options = []
        self.query_one("#choices").display = False

    def action_skip_intro(self):
        self.intro = False
        self.query_one(PromptEditor).focus()

    def cycle_history(self, delta):
        editor = self.query_one(PromptEditor)
        if self.pos < len(self.sent) and editor.text != self.sent[self.pos]:
            self.pos = len(self.sent)
        target = max(0, min(len(self.sent), self.pos + delta))
        if target == self.pos:
            return
        if self.pos == len(self.sent):
            self.history_draft = (editor.text, editor.selection, editor.pastes.copy())
        self.pos = target
        if target == len(self.sent):
            body, selection, pastes = self.history_draft
            editor.pastes = pastes
            editor.load_text(body)
            editor.selection = selection
            self.history_draft = None
        else:
            editor.pastes.clear()
            editor.load_text(self.sent[target])
            editor.move_cursor(editor.document.end)

    def restore_draft(self, text):
        editor = self.query_one(PromptEditor)
        if editor.text:
            return
        if self.sending_draft:
            body, selection, pastes = self.sending_draft
            editor.pastes = pastes
            editor.load_text(body)
            editor.selection = selection
        else:
            editor.load_text(text)
            editor.move_cursor(editor.document.end)

    async def submit_editor(self):
        editor = self.query_one(PromptEditor)
        value = editor.expanded_text()
        if not value.strip():
            return
        if len(value) > 150_000:
            self.notify(
                "The prompt exceeds 150,000 characters. Split it into smaller parts.",
                severity="warning",
            )
            return
        self.sending_draft = editor.text, editor.selection, editor.pastes.copy()
        editor.load_text("")
        editor.pastes.clear()
        self.sent = (self.sent + [clean(value)])[-50:]
        self.pos = len(self.sent)
        self.history_draft = None
        self.last_pulse = monotonic() if value.startswith(("/tool ", "/apps ")) else self.last_pulse
        try:
            await self.control.submit(value)
            await self.sync_proposal()
        except Exception as exc:
            if not value.startswith("/"):
                self.restore_draft(value)
            self.write(clean(str(exc)), "ATTENTION")
        finally:
            self.sending_draft = None

    async def on_unmount(self):
        if self.file_refresh and not self.file_refresh.done():
            self.file_refresh.cancel()
        await self.control.close()
