"""One command registry drives autocomplete and help."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    usage: str = ""


COMMANDS = [
    Command(*args)
    for args in [
        ("/status", "Project phase, blockers and usage"),
        ("/project", "Create and enter a new workspace folder", "<name>"),
        ("/models", "Choose a model or refresh a provider", "[refresh provider]"),
        ("/connect", "Link a provider or select a saved connection for new missions", "[provider]"),
        ("/apps", "Connect GitHub or Gmail and choose what to read", "[list | connect | disconnect | ask | app]"),
        ("/plugins", "Browse or manage installed prompt plugins", "[list | install | show | enable | disable | source] [name]"),
        (
            "/concise",
            "Set response style for current and future projects",
            "[normal | concise | terse | ultra]",
        ),
        ("/caveman", "Use terse responses with technical details intact", "[status | off | ultra]"),
        ("/ultracave", "Use short bullets with technical details intact", "[status | off]"),
        ("/usage", "Efficiency, context, cache, retries and timings by role"),
        ("/token", "Effective token optimization policy", "[status | optimize on|off|auto]"),
        ("/health", "Provider readiness and verification configuration"),
        ("/diagnose", "Task blockers, recovery actions and verification evidence"),
        ("/trace", "Recent persisted execution events", "[role]"),
        ("/time", "Worker and model request timings"),
        (
            "/model",
            "Configure team or single-model routing",
            "[auto | provider/model [only] | ROLE provider/model]",
        ),
        ("/access", "Choose workspace publishing permissions", "[review | full]"),
        ("/museum", "Search past failures and fixes", "[search]"),
        ("/blocks", "Review repeated sandbox commands", "[approve id]"),
        ("/skills", "Review learned workflows and usage", "[list | show | approve | disable] [name]"),
        ("/rules", "Inspect quarterly prompt-rule observations", "[YYYY-QN]"),
        ("//model", "Model routing alias"),
        ("/new", "Start a new session"),
        ("/reset", "Detach session and clear the terminal with confirmation"),
        ("/clear", "Clear visible output"),
        ("/history", "Search saved projects", "[text]"),
        ("/save", "Save a recoverable checkpoint"),
        ("/title", "Inspect or rename the project", "[title]"),
        ("/retry", "Resume blocked work or rerun a task", "[role]"),
        ("/prompt", "Inspect or append an instruction revision", "[instruction]"),
        ("/undo", "Reverse Ares workspace changes", "[file]"),
        ("/compose", "Set a role sequence for new projects", "[roles | auto]"),
        ("/worktree", "List worktrees or create an isolated checkout", "[name]"),
        ("/snap", "Save or restore project state", "[restore id]"),
        ("/stop", "Pause execution or hold an unfinished task", "[role]"),
        ("/bg", "Continue in a detached local worker"),
        ("/btw", "Ask a side question about the current project", "<question>"),
        ("/memory", "Inspect or search project memory and workspace notes", "[search]"),
        ("/remember", "Save a workspace decision or preference", "<note>"),
        ("/agents", "Inspect agent assignments"),
        ("/hive", "View the HIVE worker hierarchy and mission complexity"),
        ("/workers", "Inspect active and queued HIVE workers"),
        ("/worker", "Inspect a specific worker by name or ID", "<name>"),
        ("/graph", "View the task dependency DAG"),
        ("/map", "Toggle the live agent map (F8)"),
        ("/routing", "Explain model routing assignments", "[explain]"),
        ("/journal", "View the shared mission journal (uptonow.md)"),
        ("/parallel", "Inspect or configure mission worker concurrency", "[N]"),
        ("/mission", "Pause, resume or replay mission execution", "[pause | resume | replay]"),
        ("/tasks", "Show dependency board, prompt coverage or check evidence", "[coverage | evidence | verify REQ-ID number]"),
        ("/learning", "Manage local reusable lessons", "[add | approve | edit | disable | remove]"),
        (
            "/budget",
            "Show remaining work or set a spending limit",
            "[tokens auto | tokens N | seconds N | USD]",
        ),
        ("/resume", "Open and continue a saved project", "[id]"),
        ("/diff", "Inspect proposed changes in a scrollable diff", "[file]"),
        ("/files", "Search and preview workspace files", "[filter]"),
        ("/copy", "Copy the latest agent response"),
        ("/recall", "Inspect original compacted tool output", "<handle>"),
        ("/logs", "Read project event history"),
        ("/rewind", "Browse completed turns without changing the mission"),
        ("/png", "Save the current terminal view as PNG", "[filename.png]"),
        (
            "/config",
            "Provider setup and preferences",
            "[setup | codex | google | provider <name|auto> | auto-apply <on|off>]",
        ),
        ("/help", "Search the command registry", "[text]"),
        ("/launch", "Accept the proposed project title", "[title]"),
        ("/apply", "Apply reviewed changes after confirmation", "[file]"),
        ("/approve", "Confirm the pending operation"),
        ("/cancel", "Dismiss a pending operation or project proposal"),
        ("/tool", "Inspect or run a registered tool", "[name JSON]"),
    ]
]


def fuzzy(query: str, candidate: str) -> int:
    """Subsequence match, with prefix and contiguous matches ranked first."""
    query, candidate = query.lower(), candidate.lower()
    if not query:
        return 1
    if candidate.startswith(query):
        return 1000 - len(candidate)
    if query in candidate:
        return 500 - candidate.index(query)
    position, score = 0, 0
    for char in query:
        index = candidate.find(char, position)
        if index < 0:
            return 0
        score += 10 - min(9, index - position)
        position = index + 1
    return score


def suggest(query: str) -> list[Command]:
    return sorted(
        (c for c in COMMANDS if fuzzy(query, c.name)),
        key=lambda c: fuzzy(query, c.name),
        reverse=True,
    )[:8]


def arguments(command, completed, *, models=(), plugins=(), apps=()):
    first = completed[0] if completed else ""
    if command == "/connect" and not completed:
        from .settings import PRESETS

        providers = [name.partition("/")[0] for name in models]
        return tuple(dict.fromkeys([*providers, "codex", "google", *PRESETS]))
    if command == "/apps":
        if len(completed) == 1 and first in {"connect", "disconnect", "ask"}:
            return tuple(apps)
        if len(completed) == 1 and first in apps:
            return tuple(apps[first].operations)
        return () if completed else ("list", "connect", "disconnect", "ask", *apps)
    if command == "/plugins":
        return tuple(plugins) if len(completed) == 1 and first != "list" else (
            () if completed else ("list", "install", "enable", "disable", "show", "source")
        )
    if command in {"/model", "//model", "/models"}:
        if not completed:
            return ("auto", "refresh", *models) if command == "/models" else ("auto", *models)
        if len(completed) == 1 and first in models:
            return ("only",)
        if len(completed) == 1 and first == "refresh":
            return tuple(dict.fromkeys(model.partition("/")[0] for model in models))
        return ()
    if completed:
        return ()
    return {
        "/skills": ("list", "show", "approve", "disable"),
        "/access": ("review", "full"),
        "/concise": ("normal", "concise", "terse", "ultra"),
        "/budget": ("tokens", "seconds", "off"),
        "/snap": ("restore",),
        "/routing": ("explain",),
        "/mission": ("pause", "resume", "replay"),
        "/config": ("setup", "codex", "provider", "motion", "auto-apply", "auto-title"),
    }.get(command, ())
