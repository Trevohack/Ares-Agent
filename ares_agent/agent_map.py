"""Read-only projection of mission checkpoints into the F8 terminal tab."""

from dataclasses import dataclass
from functools import lru_cache
from math import atan2, cos, hypot, pi, sin, tau
from time import monotonic

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual.widgets import Static

from .hive.capabilities import lead_capable
from .provider_art import provider_art, provider_style

GOLD = "#ffc175"
MINT = "#71e6b4"
STEEL = "#8899ac"
FAINT = "#445260"
LIVE = {"RUNNING", "REVIEWING", "VERIFYING", "RETRYING", "RECOVERING"}
WARN = {"FAILED", "BLOCKED", "NEEDS INPUT"}
HUB = ""


@dataclass(frozen=True)
class Node:
    role: str
    name: str
    model: str
    protocol: str
    status: str
    files: tuple
    deps: tuple
    primary: bool
    local: bool


def graph_for(state, cfg):
    """Contract synthetic joins and quiet local checks without losing their producers."""
    tasks = state.get("tasks", {})
    hive = state.get("hive") or {}
    names = {w["task_id"]: w.get("name", "") for w in hive.get("workers", {}).values()}
    protocols = {c.name: c.protocol for c in getattr(cfg, "connections", ())}
    models = {m.ref: m for m in getattr(cfg, "models", ())}
    hidden = {
        role for role, t in tasks.items()
        if t.get("aggregate") or (
            t.get("local_check") and role.startswith("CHECK-")
            and t["state"] in {"complete", "pending"} and not t.get("failure")
        )
    }

    def sources(task):
        queue, visited, result = list(task.get("deps", ())), set(), []
        while queue:
            dep = queue.pop()
            if dep in visited or dep not in tasks:
                continue
            visited.add(dep)
            if dep in hidden:
                queue.extend(tasks[dep].get("deps", ()))
            else:
                result.append(dep)
        return tuple(reversed(result))

    nodes = {}
    phase = state.get("phase", "ready")
    for role, task in tasks.items():
        if role in hidden:
            continue
        model = task.get("model") or ""
        route = hive.get("routing_decisions", {}).get(role) or {}
        spec = models.get(model)
        tier = route.get("tier") or getattr(spec, "tier", "")
        status = (task.get("lifecycle") or task["state"]).upper()
        status = {"ACTIVE": "RUNNING", "COMPLETE": "DONE", "COMPLETED": "DONE"}.get(status, status)
        if role in state.get("holds", ()):
            status = "HELD"
        elif any(task.get(k) for k in ("pending_question", "pending_workspace", "pending_npm", "pending_repair")):
            status = "NEEDS INPUT"
        elif status in LIVE and phase != "running":
            status = phase.upper()
        local = bool(task.get("local_check") or role == "VERIFIER")
        # Only a core code assignment with a lead-capable route goes to the project.
        # Other lines represent actual dependencies, never inferred collaboration.
        delivered = (task.get("handoff") or {}).get("files") or (task.get("partial_handoff") or {}).get("files")
        primary = (
            (role == "BUILDER" or role.startswith("BUILD-"))
            and (not task.get("can_split") or bool(delivered)) and bool(model)
            and task.get("routing_focus") not in {"support", "documentation"}
            and (tier in {"advanced", "balanced"} or (tier == "standard" and spec is not None and lead_capable(spec)))
        )
        files = delivered or task.get("paths", ())
        nodes[role] = Node(role, names.get(role, ""), model, protocols.get(model.partition("/")[0], ""),
                           status, tuple(files), sources(task), primary, local)
    return nodes


def _demo(control):
    agents = getattr(control, "agents", {})
    if not agents:
        return {}
    from .domain import MODELS

    dependencies = {"ARCHITECT": ["ORCHESTRATOR"], "BUILDER": ["ARCHITECT"],
                    "REVIEWER": ["ARCHITECT"], "VERIFIER": ["BUILDER", "REVIEWER"]}
    tasks = {}
    for role, agent in agents.items():
        model = agent.get("model", "")
        provider = MODELS.get(model, "demo").split()[0].lower()
        tasks[role] = dict(agent, model=f"{provider}/{model}", deps=dependencies.get(role, []))
    return {"id": "demo", "tasks": tasks, "phase": "running" if not control.task.done() else "complete",
            "hive": {"routing_decisions": {"BUILDER": {"tier": "balanced"}}}}


@lru_cache(maxsize=96)
def slots(width, height, count):
    """Fit as many non-overlapping worker labels as possible on one orbit."""
    cx, cy = (width - 1) // 2, (height - 1) // 2
    if width < 23 or height < 9:
        return ()
    rx, ry = cx - 10, cy - 3
    for n in range(min(count, 14), 0, -1):
        for offset in (0, .5, .25):
            points = []
            for i in range(n):
                angle = tau * (i + offset) / n
                x, y = round(cx + rx * cos(angle)), round(cy + ry * sin(angle))
                if any(abs(x - a) < 22 and abs(y - b) < 8 for a, b in [(cx, cy), *points]):
                    break
                points.append((x, y))
            if len(points) == n:
                return tuple(points)
    return ()


def neighborhood(nodes, selected, count, *, circular=True):
    """Keep active workers in view. On focus include that worker's immediate peers."""
    peers = {selected}
    if selected in nodes:
        peers.update(nodes[selected].deps)
        peers.update(role for role, node in nodes.items() if selected in node.deps)

    def priority(role):
        status = nodes[role].status
        return (role != selected, role not in peers, status not in LIVE | WARN, status != "DONE")

    visible = set(sorted(nodes, key=priority)[:count])
    # Keep adjacent handoffs short instead of crossing the whole ring. The
    # ordering depends on dependency IDs, not timing or provider changes.
    roles = tuple(role for role in nodes if role in visible)
    if not circular:
        return roles, peers
    edges = tuple((dep, role) for role in roles for dep in nodes[role].deps if dep in visible)
    return ring_order(roles, edges), peers


@lru_cache(maxsize=64)
def ring_order(roles, edges):
    def cost(order):
        index = {role: i for i, role in enumerate(order)}
        distances = (abs(index[a] - index[b]) for a, b in edges)
        return sum(min(d, len(order) - d) ** 2 for d in distances)

    for _ in range(len(roles)):
        # Reversing an arc brings the endpoints of two crossing links together.
        candidate = min(
            (roles[:a] + roles[a:b][::-1] + roles[b:]
             for a in range(1, len(roles)) for b in range(a + 2, len(roles) + 1)),
            key=cost, default=roles,
        )
        if cost(candidate) >= cost(roles):
            break
        roles = candidate
    return roles


@lru_cache(maxsize=384)
def route(start, end, obstacles, size):
    """Sample candidate Bézier arcs in half-cell coordinates, avoiding other nodes."""
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    length = hypot(dx, 2 * dy)
    if not length:
        return ()
    best, score = (), float("inf")
    for bend in (0, 9, -9, 17, -17, 27, -27, 38, -38):
        steps = int(length + abs(bend)) * 2
        path = []
        hits = 0
        for i in range(steps + 1):
            t = i / steps
            k = bend * 4 * t * (1 - t) / length
            px, py = round(2 * (x + dx * t - 2 * dy * k)), round(4 * (y + dy * t + dx * k / 2))
            a, b = px // 2, py // 4
            if not (0 <= a < size[0] and 0 <= b < size[1]):
                hits += 5
                continue
            if any(abs(a - u) <= 10 and abs(b - v) <= 3 for u, v in (start, end)):
                continue
            if any(abs(a - u) <= 10 and abs(b - v) <= 3 for u, v in obstacles):
                hits += 1
                continue
            path.append((px, py))
        if path and hits < score:
            best, score = tuple(path), hits
            if not hits:
                break
    return best


class Canvas:
    def __init__(self, width, height):
        self.size = width, height
        self.rows = [[(" ", "")] * width for _ in range(height)]

    def label(self, x, y, text, color, limit=21):
        text = " ".join(text.splitlines()).replace("\t", " ")
        limit = min(limit, self.size[0])
        if cell_len(text) > limit:
            text = set_cell_size(text, limit - 1) + "…"
        col = max(0, x - cell_len(text) // 2)
        for ch in text:
            cells = cell_len(ch)
            if cells and col + cells <= self.size[0] and 0 <= y < self.size[1]:
                self.rows[y][col] = (ch, color)
                if cells == 2:
                    self.rows[y][col + 1] = ("", color)
                col += cells

    def dot(self, px, py, color):
        if 0 <= px < 2 * self.size[0] and 0 <= py < 4 * self.size[1]:
            row, x = self.rows[py // 4], px // 2
            bit = ((1, 2, 4, 64), (8, 16, 32, 128))[px % 2][py % 4]
            previous = ord(row[x][0]) if row[x][0] != " " else 0
            row[x] = (chr(0x2800 | previous | bit), color)

    def link(self, path, color, moving, tick):
        if not path:
            return
        pulse = (tick * 2) % (len(path) + 12)
        for i, point in enumerate(path):
            if moving and 0 <= pulse - i < 9:
                self.dot(*point, "#fff2bf" if pulse - i < 4 else color)
            elif i % 8 < 5:
                self.dot(*point, color)
        if len(path) >= 5:
            x, y = path[-1]
            u, v = path[-5]
            angle = atan2(y - v, x - u)
            for a in (angle - .65, angle + .65):
                for r in range(1, 4):
                    self.dot(round(x - r * cos(a)), round(y - r * sin(a)), color)

    def text(self):
        result = Text(no_wrap=True, overflow="crop", end="")
        for y, row in enumerate(self.rows):
            if y:
                result.append("\n")
            start = 0
            for i in range(1, len(row) + 1):
                if i == len(row) or row[i][1] != row[start][1]:
                    result.append("".join(c for c, _ in row[start:i]), style=row[start][1])
                    start = i
        return result


def _badge(node, tick):
    if node.status in WARN:
        return "!", "#ff687a"
    if node.status == "DONE":
        return "✓", MINT
    if node.status in {"RECOVERING", "RETRYING", "PAUSED", "HELD"}:
        return "↻", GOLD
    if node.status in LIVE:
        return ("◉" if tick % 12 in (8, 9, 10) else "●"), "#62def3"
    return "○", STEEL


def diagram(width, height, project, phase, nodes, selected=None, tick=0):
    canvas = Canvas(width, height)
    cx, cy = (width - 1) // 2, (height - 1) // 2
    orbit = slots(width, height, len(nodes))
    roles, peers = neighborhood(nodes, selected, len(orbit) or max(0, height - 2), circular=bool(orbit))
    done = sum(node.status == "DONE" for node in nodes.values())
    summary = f"{done}/{len(nodes)} done" if nodes else "No mission"
    if len(roles) < len(nodes):
        summary += f" · +{len(nodes) - len(roles)}"
    if not orbit and nodes:
        canvas.label(cx, 0, f"◈ {project} · {summary}", GOLD, width)
        targets = {}
        for y, role in enumerate(roles, 2):
            node = nodes[role]
            marker, ink = _badge(node, tick)
            tail = " ← " + ", ".join(node.deps) if node.deps else ""
            text = f"{marker} {role} {node.status} {node.model.rsplit('/', 1)[-1]}"
            if node.primary:
                text = "◈ ← " + text
            canvas.label(cx, y, text + tail,
                         ink if not selected or role in peers else FAINT, width)
            targets[role] = (cx, y)
        return canvas.text(), targets

    positions = dict(zip(roles, orbit))
    positions[HUB] = (cx, cy)
    for role in roles:
        edges = [(dep, role) for dep in nodes[role].deps if dep in positions]
        if nodes[role].primary:
            edges.append((role, HUB))
        for src, dst in edges:
            worker = nodes[src]
            bright = not selected or selected in (src, dst)
            moving = bright and phase == "running" and (
                worker.status in LIVE or worker.status == "DONE" and dst and nodes[dst].status in LIVE
            )
            color = GOLD if dst == HUB else "#62d5e8" if moving else "#679c95" if worker.status == "DONE" else FAINT
            blockers = tuple(p for key, p in positions.items() if key not in (src, dst))
            path = route(positions[src], positions[dst], blockers, canvas.size)
            canvas.link(path, color if bright else "#2d3540", moving, tick)

    # The halo fills clockwise as visible execution units finish.
    for i in range(144):
        angle = tau * i / 144 - pi / 2
        ink = MINT if i < 144 * done / max(1, len(nodes)) else "#815d40"
        canvas.dot(round(2 * cx + 20 * cos(angle)), round(4 * cy + 1 + 13 * sin(angle)), ink)
    focus = nodes.get(selected)
    canvas.label(cx, cy - 1, project, "bold " + GOLD, 17)
    canvas.label(cx, cy, (focus.role if focus else phase.upper()) or "IDLE", "bold #f2eae1", 17)
    detail = summary
    if focus:
        detail = focus.files[0].rsplit("/", 1)[-1] if focus.files else focus.name or focus.status
    canvas.label(cx, cy + 1, detail, "#adbccc", 17)
    for role in roles:
        x, y = positions[role]
        node = nodes[role]
        muted = bool(selected and role not in peers)
        marker, ink = _badge(node, tick)
        model = "local" if node.local else node.model
        if model:
            provider, tint = provider_style(model, node.protocol)
            art = provider_art(model, node.protocol)
            label = "Local checks" if node.local else model.rsplit("/", 1)[-1] or provider
        else:
            tint, label = STEEL, "Awaiting route"
            art = ("  ┌───┐  ", "  │   │  ", "  │ · │  ", "  └───┘  ")
        for row, line in enumerate(art):
            canvas.label(x, y - 3 + row, line, FAINT if muted else tint)
        title = f"{node.name} · {role}" if node.name and len(node.name) + len(role) <= 18 else role
        canvas.label(x, y + 1, title, FAINT if muted else "bold #f0f2f4")
        canvas.label(x, y + 2, label, FAINT if muted else "#acbaca")
        canvas.label(x, y + 3, f"{marker} {node.status}", FAINT if muted else ink)
        if selected == role:
            canvas.label(x - 7, y - 1, "❯", GOLD)
            canvas.label(x + 7, y - 1, "❮", GOLD)
    return canvas.text(), positions


class AgentMap(Static, can_focus=True):
    """An opaque sibling tab keeps the transcript and editor mounted while watching."""

    def __init__(self):
        super().__init__(id="agent-map", markup=False)
        self.selected = self._frame = self._mission = None
        self.nodes = {}
        self.positions = {}

    def paint(self):
        control = self.app.control
        state = getattr(control, "state", None) or _demo(control)
        if state.get("id") != self._mission:
            self.selected = None
            self._mission = state.get("id")
        reduced = self.app.reduced_motion()
        tick = int(monotonic() * 8) if not reduced and state.get("phase") == "running" else 0
        size = self.app.size
        key = state.get("updated"), self._mission, state.get("phase"), self.selected, size, tick, control.root
        if self._frame == key and state.get("id") != "demo":
            return
        self._frame = key
        self.nodes = graph_for(state, getattr(control, "cfg", None))
        if self.selected not in self.nodes:
            self.selected = None
        project = "SIMULATION" if state.get("id") == "demo" else getattr(control.root, "name", "") or "ARES"
        text, self.positions = diagram(*size, project, state.get("phase", "idle"), self.nodes, self.selected, tick)
        self.update(text)

    def on_click(self, event):
        for role, (x, y) in self.positions.items():
            if abs(event.x - x) <= 10 and abs(event.y - y) <= (3 if HUB in self.positions else 0):
                self.selected = role if role and role != self.selected else None
                self.paint()
                break
        else:
            self.app.action_agent_map()
        event.stop()

    def on_key(self, event):
        if event.key in {"ctrl+q", "f8", "escape"}:
            return
        event.stop()
        event.prevent_default()
        if event.key in {"left", "up", "shift+tab", "right", "down", "tab"} and self.nodes:
            roles = list(self.nodes)
            step = -1 if event.key in {"left", "up", "shift+tab"} else 1
            pos = roles.index(self.selected) if self.selected else (-1 if step > 0 else 0)
            self.selected = roles[(pos + step) % len(roles)]
        elif event.key in {"home", "space"}:
            self.selected = None
        self.paint()
