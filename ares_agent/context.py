"""Local retrieval. Required constraints are indivisible, optional source excerpts are bounded."""

import ast
import json
import os
import re
import subprocess
from collections import Counter, OrderedDict
from io import BytesIO
from math import log
from pathlib import Path
from threading import Lock

from .efficiency import (
    aged_tool_results,
    archive_result,
    compact_diff,
    compact_evidence,
    compact_json,
    compact_log,
    compact_tool_results,
    focus_lines,
    fold_wins,
    requirement_refs,
)
from .efficiency import words as search_words
from .security import (
    IMAGE_SUFFIXES,
    SKIP,
    WorkspaceIssue,
    digest,
    path_for,
    private_path,
    read_text,
    sensitive_filename,
    supported_name,
)


def visual_reference(root, name, *, thumbnail=False):
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        path = path_for(root, name, image=True)
        with Image.open(path, formats=["PNG", "JPEG", "WEBP", "GIF"]) as source:
            if source.width * source.height > 25_000_000:
                raise WorkspaceIssue(name, "Reference image exceeds 25 megapixels")
            image = ImageOps.exif_transpose(source).convert("RGB")
            if thumbnail:
                image.thumbnail((1024, 1024))
                with BytesIO() as out:
                    image.save(out, "JPEG", quality=82)
                    return out.getvalue()
            width, height = image.size
            image.thumbnail((64, 64))
            reduced = image.quantize(colors=5)
            palette = reduced.getpalette()
            colors = ["#%02x%02x%02x" % tuple(palette[i * 3:i * 3 + 3])
                      for _, i in sorted(reduced.getcolors(), reverse=True)]
            return {"path": name, "width": width, "height": height, "palette": colors}
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise WorkspaceIssue(name, "Reference image is missing or cannot be decoded") from None


def inventory(root, *, requested=(), images=False):
    def eligible(path):
        name = path.as_posix()
        return (
            (supported_name(path) or images and path.suffix.lower() in IMAGE_SUFFIXES)
            and path.name.lower() not in SKIP
            and not sensitive_filename(name)
            and (name in requested or not generated_worklog(root, name))
        )

    if (root / ".git").exists():
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                ],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=4,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        return [
            name
            for name in result.stdout.decode(errors="replace").split("\0")
            if name
            and eligible(Path(name))
            and not private_path(root / name)
            and not any(p.startswith(".") or p.lower() in SKIP for p in Path(name).parts[:-1])
        ][:3000]
    files = []
    for directory, dirs, names in os.walk(root, followlinks=False):
        base = Path(directory)
        dirs[:] = sorted(
            d
            for d in dirs
            if d.lower() not in SKIP
            and not d.startswith(".")
            and not private_path(base / d)
            and not (base / d).is_symlink()
            and not getattr(base / d, "is_junction", lambda: False)()
        )
        for name in sorted(names):
            path = base / name
            if eligible(path.relative_to(root)):
                files.append(path.relative_to(root).as_posix())
                if len(files) >= 3000:
                    return files
    return files


def excerpt(name, text, words, limit):
    if name.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            tree = None
        if tree:
            lines = text.splitlines(keepends=True)
            symbols = [
                n
                for n in tree.body
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            ranked = sorted(symbols, key=lambda n: -sum(w in n.name.lower() for w in words))
            if ranked and len(text) > limit:
                return "".join(
                    f"\n# {n.name} at line {n.lineno}\n"
                    + "".join(lines[n.lineno - 1 : n.end_lineno])
                    for n in ranked
                )[:limit]
    return text[:limit]


def json_size(value):
    return len(compact_json(value).encode("utf-8"))


def fit_text(text, limit):
    """Fit a JSON string, including its quotes and escaped characters."""
    if json_size(text) <= limit:
        return text
    lo, hi = 0, min(len(text), max(0, limit - 2))
    while lo < hi:
        midpoint = (lo + hi + 1) // 2
        if json_size(text[:midpoint]) <= limit:
            lo = midpoint
        else:
            hi = midpoint - 1
    return text[:lo]


def add_worker_messages(fixed, state, role, limit, retain):
    from .hive.bus import worker_messages

    messages = worker_messages(state.get("team_messages", ()), role, state["tasks"][role]["deps"])
    if not messages:
        return
    # Keep recent handoffs even if the entire inbox cannot fit. Leave space for source.
    available = min(3200, (limit - json_size(fixed)) // 2) - json_size({"team_messages": []}) - 1
    selected = []
    for msg in reversed(messages):
        entry = {
            "sender": msg["sender"], "topic": msg.get("topic") or msg.get("type"),
            "message": msg.get("body") or msg.get("message", ""),
        }
        for key in ("paths", "payload"):
            if msg.get(key):
                entry[key] = msg[key]
        if json_size(entry) + 1 > available:
            if selected:
                continue
            full = compact_json(entry)
            entry = {"sender": msg["sender"], "topic": entry["topic"], "message": "", "excerpt": True}
            if retain:
                entry["handle"] = "0" * 64
            remaining = available - json_size(entry) - 1
            if remaining < 32:
                continue
            entry["message"] = fit_text(msg.get("body") or msg.get("message", ""), remaining)
            if retain:
                handle = archive_result(retain, full)
                if handle:
                    entry["handle"] = handle
                else:
                    del entry["handle"]
        available -= json_size(entry) + 1
        selected.append(entry)
    if selected:
        fixed["team_messages"] = list(reversed(selected))


def lock_metadata(body, checksum):
    """Describe a generated npm tree without interpreting it as verification evidence."""
    try:
        lock = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(lock, dict) or not isinstance(lock.get("packages"), dict):
        return None
    return {
        "name": str(lock.get("name", ""))[:120],
        "lockfileVersion": lock.get("lockfileVersion")
        if type(lock.get("lockfileVersion")) is int
        else None,
        "package_entries": len(lock["packages"]),
        "sha256": checksum,
    }


def contract_excerpt(text, task):
    """Prefer exact passages about the assigned filenames and interfaces."""
    paths = task.get("paths", [])
    if not paths or len(text.encode()) <= 2000:
        return text
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) < 2:
        paragraphs = [s.strip() for s in re.split(r"\n|(?<=[.!?])\s+(?=[A-Z])", text) if s.strip()]
    if len(paragraphs) < 2:
        return text
    names = [Path(p).name.casefold() for p in paths]
    topic = search_words(
        " ".join(
            [
                task.get("assignment", ""),
                task.get("repair_findings", ""),
                *(Path(p).stem for p in paths),
            ]
        )
    )

    def score(i):
        p = paragraphs[i].casefold()
        return sum(4 for name in names if name in p) + len(topic & search_words(p))

    order = sorted(range(len(paragraphs)), key=score, reverse=True)
    selected = {order[0]}
    # Keep the broad project decision when short, then spend what remains on matches.
    if len(paragraphs[0].encode()) < 500:
        selected.add(0)
    for i in order[1:]:
        if score(i) and sum(len(paragraphs[n].encode()) for n in selected | {i}) <= 1800:
            selected.add(i)
    return "\n\n".join(paragraphs[i] for i in sorted(selected))


def requested_page(name, body, match):
    lines = body.splitlines(keepends=True)
    start, end = (int(match[2]), int(match[3])) if match else (1, max(1, len(lines)))
    if start < 1 or start > max(1, len(lines)) or end < start:
        raise WorkspaceIssue(name, "Invalid source line range")
    return {"text": "".join(lines[start - 1 : end]), "total_lines": len(lines)}


def generated_worklog(root, name):
    if Path(name).name.casefold() != "uptonow.md":
        return False
    try:
        with path_for(root, name).open("rb") as source:
            return (
                source.read(64)
                .replace(b"\r\n", b"\n")
                .startswith(b"# UPTONOW.md\n<!-- ares-worklog:")
            )
    except (OSError, ValueError):
        return False


def retain_excerpt(original, excerpted, retain, cache, budget):
    """Attach a recovery pointer only when the transmitted excerpt still costs less."""
    placeholder = f"\n[ares_retrieve {'0' * 64}]"
    selected = fit_text(excerpted, budget - len(placeholder.encode()) - 4)
    if not selected or not fold_wins(original, selected + placeholder, cache):
        return None
    handle = archive_result(retain, original)
    return selected + f"\n[ares_retrieve {handle}]" if handle else None


class ContextBroker:
    def __init__(self):
        self.cache = OrderedDict()
        self.cache_lock = Lock()

    @staticmethod
    def instructions(state, prompt, role, lessons=(), tool_results=()):
        t = state["tasks"][role]
        fixed = {
            "assignment": role,
            "original_request": prompt,
            "requirements": requirement_refs(prompt, state["requirements"]),
            "dependencies": t["deps"],
        }
        fixed["acceptance_status"] = {
            r["id"]: {"state": r.get("state", "pending"), "evidence": r.get("evidence", "")}
            for r in state["requirements"] if r.get("state", "pending") not in {"pending", "in progress"}
        }
        if not fixed["acceptance_status"]:
            fixed.pop("acceptance_status")
        if t.get("interrupted_response"):
            fixed["interrupted_response"] = t["interrupted_response"]
        if worklog := state.get("resume_worklog"):
            fixed["resume_worklog"] = worklog
        if t.get("assignment"):
            fixed["work_item"] = t["assignment"]
            fixed["reference_paths" if role.startswith("SPECIALIST-") else "owned_paths"] = t["paths"]
        if t.get("repair_findings"):
            fixed["repair_findings"] = t["repair_findings"]
            if t.get("paths"):
                fixed["owned_paths"] = t["paths"]
        if t.get("workspace_guidance"):
            fixed["file_decision"] = t["workspace_guidance"]
        if state["revisions"]:
            fixed["instruction_revisions"] = [{"text": r["text"]} for r in state["revisions"]]
        if state.get("clarifications"):
            fixed["user_clarifications"] = state["clarifications"]
        if tool_results:
            fixed["tool_results"] = compact_tool_results(tool_results)
        if lessons:
            fixed["approved_conventions"] = list(lessons)
        return fixed

    def package(
        self,
        state,
        root,
        prompt,
        role,
        limit,
        lessons=(),
        ask=(),
        tool_results=(),
        *,
        policy=None,
        retain=None,
        cache=None,
        preferred_paths=(),
    ):
        t = state["tasks"][role]
        query = " ".join(
            [
                prompt,
                t.get("assignment", ""),
                t.get("repair_findings", ""),
                *(r["text"] for r in state["revisions"][-2:]),
            ]
        )
        if policy is not None and policy.epoch_compact:
            tool_results = aged_tool_results(tool_results, query, retain, cache)
        fixed = self.instructions(state, prompt, role, lessons, tool_results)
        if json_size(fixed) > limit:
            fixed.pop("resume_worklog", None)
        if json_size(fixed) > limit:
            raise ValueError("Immutable instructions exceed the selected model context")
        if memory := state.get("project_memory"):
            if json_size(fixed) + json_size({"project_memory": memory}) + 1 <= limit:
                fixed["project_memory"] = memory
        add_worker_messages(fixed, state, role, limit, retain)
        handoff_metadata = {
            dep: {k: v for k, v in state["tasks"][dep].get("handoff", {}).items() if k != "summary"}
            for dep in t["deps"] if state["tasks"].get(dep, {}).get("handoff")
        }
        if handoff_metadata and json_size(fixed) + json_size({"handoff_metadata": handoff_metadata}) < limit:
            fixed["handoff_metadata"] = handoff_metadata
        for key in ("implementation_contract", "failure_notes", "approved_blocks"):
            if state.get(key) and json_size(fixed) + json_size({key: state[key]}) + 1 <= limit:
                fixed[key] = state[key]
        hive = state.get("hive") or {}
        if hive:
            workers = hive.get("workers") or {}
            worker = next((w for w in workers.values() if w.get("task_id") == role), None)
            if worker:
                w_info = {
                    "id": worker.get("worker_id", ""),
                    "name": worker.get("name", role),
                    "role": worker.get("parent_role", role),
                    "acceptance_criteria": worker.get("acceptance_criteria", ())[:4],
                }
                if json_size(fixed) + json_size({"worker_identity": w_info}) + 8 <= limit:
                    fixed["worker_identity"] = w_info
            if contracts := hive.get("interface_contracts"):
                if json_size(fixed) + json_size({"interface_contracts": contracts}) + 8 <= limit:
                    fixed["interface_contracts"] = contracts
            if assets := hive.get("assets"):
                if json_size(fixed) + json_size({"asset_manifest": assets[:8]}) + 8 <= limit:
                    fixed["asset_manifest"] = assets[:8]
            if handoffs := [
                h for h in (hive.get("handoffs") or ())
                if h.get("task_id") in t.get("deps", ()) or h.get("task_id") == "ARCHITECT"
            ][-4:]:
                if json_size(fixed) + json_size({"hive_handoffs": handoffs}) + 8 <= limit:
                    fixed["hive_handoffs"] = handoffs
        hashes = {}
        if state["category"] == "conversation" and not ask and "@" not in prompt:
            self.add_handoff(
                fixed,
                state,
                role,
                limit,
                {},
                policy=policy,
                retain=retain,
                cache=cache,
                query=query,
            )
            return compact_json(fixed), hashes
        words = search_words(query)
        references = []
        for match in re.finditer(r'(?<![\w@])@("(?:[^"\\\n]|\\.)+"|[\w./-]+\.[\w-]+)', prompt):
            value = match[1]
            try:
                name = json.loads(value) if value.startswith('"') else value
            except ValueError:
                continue
            if name not in references:
                references.append(name)
        references = list(dict.fromkeys(name.replace("\\", "/").removeprefix("./") for name in references))
        explicit = [name for name in references if name not in state["changes"]]
        orienting = bool(fixed.get("resume_worklog")) and not (references or ask) and not (
            policy is not None and policy.optimization == "off"
        )
        requested = {*explicit, *(re.sub(r"#L\d+-L\d+$", "", name) for name in ask)}
        files = [] if orienting else inventory(root, requested=requested)
        if orienting:
            fixed["source_discovery_deferred"] = True
        # A user may point to a new file to create. Keep its original reference,
        # report its absence, and only read existing, inventoried source.
        missing = []

        def unavailable(issue):
            item = str(issue)
            issues = fixed.get("unavailable_sources", [])
            if item not in issues and json_size(fixed) + json_size(item) + 32 <= limit:
                fixed.setdefault("unavailable_sources", []).append(item)

        def identify(name, *, user_reference=False):
            try:
                if user_reference and Path(name).suffix.lower() in IMAGE_SUFFIXES:
                    images = fixed.get("visual_references", [])
                    if len(images) >= 3:
                        raise WorkspaceIssue(name, "Only the first three valid images are attached")
                    description = visual_reference(root, name)
                    if json_size(fixed) + json_size(description) + 32 <= limit:
                        fixed.setdefault("visual_references", []).append(description)
                    return
                if path_for(root, name).exists():
                    if user_reference or state.get("access_mode") == "full":
                        return True
                    raise WorkspaceIssue(name, "Requested source is outside the source inventory")
                missing.append(name)
            except (WorkspaceIssue, OSError) as exc:
                unavailable(exc if isinstance(exc, WorkspaceIssue) else f"{name}: source unavailable")
            return False

        for name in explicit.copy():
            if name not in files and not identify(name, user_reference=True):
                explicit.remove(name)
        reviewing = role == "REVIEWER" or role.startswith(("REPAIR", "CHECK-"))
        diffs = {
            name: change.get("diff", "")
            for name, change in state["changes"].items()
            if reviewing and (not t.get("paths") or name in t["paths"])
        }
        # A repair edits the staged version, even when the file also exists
        # on disk. An explicit read must supply that text and its patch digest.
        # Reviewers still need the original diff for existing files.
        repairing = role.startswith("REPAIR")
        if reviewing:
            for name in ask:
                if name in diffs and (repairing or Path(name).name != "package-lock.json"):
                    change = state["changes"][name]
                    if repairing or ("before" in change and change["before"] is None and change["after"] is not None):
                        del diffs[name]
        requested_diffs = {name: diffs[name] for name in ask if name in diffs}
        staged = {}
        pages = {}
        for name in dict.fromkeys([*(p for p in references if p in state["changes"]), *ask]):
            match = re.fullmatch(r"(.+)#L(\d+)-L(\d+)", name)
            path = match[1] if match else name
            if path in state["changes"] and (match or path not in requested_diffs):
                body = state["changes"][path]["after"]
                if body is None:
                    staged[name] = {"deleted": True}
                else:
                    try:
                        staged[name] = requested_page(name, body, match)
                        staged[name]["sha256"] = digest(body.encode())
                    except WorkspaceIssue as exc:
                        unavailable(exc)
                continue
            if path.startswith("handoff:") and path[8:] in state["tasks"]:
                pages[name] = requested_page(name, state["tasks"][path[8:]]["output"], match)
                continue
            if match and (path in files or path in explicit or identify(path)):
                try:
                    body, _ = read_text(root, path)
                    pages[name] = requested_page(name, body, match)
                    pages[name]["sha256"] = digest(body.encode())
                except (OSError, WorkspaceIssue) as exc:
                    unavailable(exc if isinstance(exc, WorkspaceIssue) else f"{path}: source unavailable")
                continue
            if name in requested_diffs:
                continue
            if name in files:
                explicit.append(name)
            elif path not in references:
                prefix = path.rstrip("/") + "/"
                children = [file for file in files if file.startswith(prefix)][:24]
                if children and json_size(fixed) + json_size({path: children}) + 32 <= limit:
                    fixed.setdefault("source_directories", {})[path] = children
                    continue
                if not match and identify(path):
                    explicit.append(path)
        if missing:
            for name in dict.fromkeys(missing):
                if json_size(fixed) + json_size(name) + 24 <= limit:
                    fixed.setdefault("missing_sources", []).append(name)
        sources = []
        seen = set()
        if explicit:
            fixed["untrusted_sources"] = sources
            self.add_sources(
                fixed,
                root,
                list(dict.fromkeys(explicit)),
                words,
                limit,
                hashes,
                seen,
                required=True,
            )
        outstanding = len(staged) + len(pages)
        for key, group in (("staged_sources", staged), ("source_pages", pages)):
            if not group:
                continue
            fixed[key] = {}
            for name, source in group.items():
                text = source.pop("text", None)
                fixed[key][name] = source
                if text is not None:
                    source.update(text="", partial=True)
                    room = (limit - json_size(fixed)) // outstanding
                    if room < 2:
                        raise ValueError("Requested staged source paths exceed the model context")
                    source["text"] = fit_text(text, room + 2)
                    source["partial"] = source["text"] != text
                outstanding -= 1
            if json_size(fixed) > limit:
                raise ValueError("Requested staged source metadata exceeds the model context")
        # Sibling tasks can request the public contract of an already staged module.
        if role.startswith(("BUILD-", "CHECK-", "REPAIR")) and state["changes"]:
            paths = sorted(state["changes"])[:80]
            if limit - json_size(fixed) > json_size(paths) + 120:
                fixed["staged_paths"] = paths
        # A follow-up review checks its own previous findings against the new
        # snapshot. User revisions invalidate that baseline. Explicit reads
        # always include the requested file, even when its digest is unchanged.
        reviewed = t.get("reviewed_hashes")
        if (
            (role == "REVIEWER" or role.startswith("CHECK-"))
            and isinstance(reviewed, dict)
            and t.get("review_findings")
            and t.get("review_revision_count") == len(state["revisions"])
            and t.get("review_clarification_count") == len(state.get("clarifications", []))
        ):
            unchanged = [
                name
                for name in diffs
                if name in reviewed
                and "hash" in state["changes"][name]
                and reviewed[name] == state["changes"][name]["hash"]
            ]
            withdrawn = [p for p in reviewed if p not in state["changes"]]
            previous = {"findings": t["review_findings"], "unchanged": unchanged}
            if withdrawn:
                previous["withdrawn"] = withdrawn
            if json_size(fixed) + json_size({"previous_review": previous}) + 1 <= limit:
                fixed["previous_review"] = previous
                for name in unchanged:
                    if name not in requested_diffs and name not in state.get("npm_locks", {}):
                        del diffs[name]
        # A focused review carries exact requested evidence once. Keep a small
        # manifest so the next stateless turn can retrieve any other staged path.
        if (staged or requested_diffs) and diffs:
            others = [name for name in diffs if name not in requested_diffs]
            if others and json_size(fixed) + json_size({"available_diffs": others}) + 1 <= limit:
                fixed["available_diffs"] = others
                diffs = requested_diffs
            else:
                diffs = {**requested_diffs, **diffs}
        for path in list(diffs):
            if path in requested_diffs or Path(path).name != "package-lock.json":
                continue
            change = state["changes"][path]
            if change.get("after") is None:
                continue
            meta = lock_metadata(
                change["after"], change.get("hash") or digest(change["after"].encode())
            )
            checked = state.get("npm_locks", {}).get(path, {})
            if meta and checked.get("hash") == meta["sha256"] and checked.get("evidence"):
                meta["verification"] = str(checked["evidence"])[:500]
            if meta and json_size(fixed) + json_size({path: meta}) + 100 <= limit:
                fixed.setdefault("staged_npm_locks", {})[path] = meta
                del diffs[path]
        self.add_handoff(
            fixed,
            state,
            role,
            limit,
            diffs,
            requested_diffs,
            policy=policy,
            retain=retain,
            cache=cache,
            query=query,
        )
        # Let a repair patch a visible hunk on the first turn. Keep file
        # contents ahead of optional hashes when the context is tight.
        if repairing and fixed.get("proposed_changes"):
            visible = fixed["proposed_changes"]
            candidates = sorted(visible, key=lambda name: name not in t.get("repair_findings", ""))
            staged_hashes = {}
            for name in candidates[:12]:
                change = state["changes"][name]
                if visible[name] and change.get("after") is not None:
                    staged_hashes[name] = digest(change["after"].encode())
            if staged_hashes and json_size(fixed) + json_size({"staged_sha256": staged_hashes}) + 1 <= limit:
                fixed["staged_sha256"] = staged_hashes
        changed = set()
        if not orienting and (root / ".git").exists():
            try:
                summary = subprocess.run(
                    [
                        "git",
                        "--no-pager",
                        "-c",
                        "core.fsmonitor=false",
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--name-only",
                        "-z",
                        "HEAD",
                    ],
                    cwd=root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                    check=False,
                )
                changed = set(summary.stdout[:180000].decode(errors="replace").split("\0"))
            except (OSError, subprocess.TimeoutExpired):
                pass
        terms = {
            name: search_words(Path(name).with_suffix("").as_posix()) & words for name in files
        }
        frequency = Counter(word for found in terms.values() for word in found)
        scores = {
            name: sum(
                log(1 + (len(files) - frequency[word] + 0.5) / (frequency[word] + 0.5))
                for word in sorted(found)
            )
            for name, found in terms.items()
        }
        ranked = sorted(
            files, key=lambda name: (-scores[name], name not in changed, name.count("/"), name)
        )
        archival = {"archive", "archives", "completions", "snapshots"}
        current_sources = [
            name
            for name in ranked
            if not archival.intersection(part.casefold() for part in Path(name).parts[:-1])
        ]
        relevant = [name for name in current_sources if scores[name] or name in changed]
        if state["category"] == "review" and not relevant:
            relevant = current_sources[:4]
        names = current_sources[:16]
        if json_size(fixed) + json_size({"available_sources": names}) < limit and (
            names or not files
        ):
            fixed["available_sources"] = names
        candidates = [
            p
            for p in dict.fromkeys(
                [*t.get("paths", []), *(n for n in files if n.casefold() in preferred_paths), *relevant]
            )
            if p in files
            and p not in explicit
            and p not in state["changes"]
            and not generated_worklog(root, p)
            and not (
                Path(p).name == "package-lock.json"
                and Path(p).with_name("package.json").as_posix() in state["changes"]
            )
        ]
        if candidates and len(sources) < 6 and limit - json_size(fixed) >= 400:
            fixed["untrusted_sources"] = sources
            self.add_sources(
                fixed,
                root,
                candidates,
                words,
                limit,
                hashes,
                seen,
                policy=policy,
                retain=retain,
                cache=cache,
            )
        if not sources:
            fixed.pop("untrusted_sources", None)
        return compact_json(fixed), hashes

    def add_sources(
        self,
        fixed,
        root,
        names,
        words,
        limit,
        hashes,
        seen,
        *,
        required=False,
        policy=None,
        retain=None,
        cache=None,
    ):
        sources = fixed["untrusted_sources"]
        for index, name in enumerate(names):
            if not required and (len(sources) >= 6 or limit - json_size(fixed) < 400):
                break
            try:
                body, h = read_text(root, name)
            except (OSError, ValueError) as exc:
                if required:
                    issue = (
                        str(exc)
                        if isinstance(exc, WorkspaceIssue)
                        else f"{name}: source unavailable"
                    )
                    fixed.setdefault("unavailable_sources", []).append(issue)
                    if json_size(fixed) > limit:
                        raise WorkspaceIssue(
                            name, "Requested source details exceed the selected context limit"
                        )
                continue
            if h in seen and not required:
                continue
            seen.add(h)
            if not required and Path(name).name == "package-lock.json":
                meta = lock_metadata(body, h)
                if meta is not None:
                    item = {"path": name, "workspace_npm_lock": meta}
                    if json_size(fixed) + json_size(item) + 1 <= limit:
                        sources.append(item)
                    continue
            room = limit - json_size(fixed)
            if required:
                room //= len(names) - index
            item = {"path": name, "excerpt": "", "partial": True, "sha256": h}
            budget = room - json_size(item) - bool(sources) + 2
            if budget < 2:
                if required:
                    raise ValueError("Requested sources exceed the selected context limit")
                continue
            uncompressed = policy is not None and not policy.trim_level
            chars = budget - 2 if required or uncompressed else min(3600, budget - 2)
            key = (name, h, tuple(sorted(words)), chars)
            with self.cache_lock:
                if key not in self.cache:
                    self.cache[key] = excerpt(name, body, words, chars)
                    if len(self.cache) > 128:
                        self.cache.popitem(last=False)
                cached = self.cache[key]
            selected = fit_text(cached, budget)
            if policy is not None and policy.trim_level and retain is not None and selected != body:
                focused = focus_lines(body, words, limit=min(1800, chars), source=True)
                if focused != body and fold_wins(selected, focused, cache, pointer_bytes=100):
                    selected = retain_excerpt(body, focused, retain, cache, budget) or selected
            if not selected and body:
                if required:
                    raise ValueError("Requested sources exceed the selected context limit")
                continue
            item["excerpt"] = selected
            if selected == body:
                item.pop("partial")
                hashes[name] = h
            sources.append(item)

    @staticmethod
    def add_handoff(
        fixed,
        state,
        role,
        limit,
        diffs,
        requested_diffs=(),
        *,
        policy=None,
        retain=None,
        cache=None,
        query="",
    ):
        def room():
            return limit - json_size(fixed)

        def add_notes(key, notes, cap):
            values = []
            if not notes or room() < json_size({key: values}):
                return
            fixed[key] = values
            for note in notes:
                budget = min(cap, room() - bool(values))
                if budget < 24:
                    break
                rendered = fit_text(note if policy is not None and not policy.epoch_compact else compact_log(note), budget)
                if policy is not None and policy.epoch_compact and retain is not None:
                    trimmed = focus_lines(note, query, limit=min(900, budget), aged=True)
                    if fold_wins(rendered, trimmed, cache, pointer_bytes=100):
                        rendered = retain_excerpt(note, trimmed, retain, cache, budget) or rendered
                values.append(rendered)
            if not values:
                fixed.pop(key)

        answers_limit = room() if state["category"] == "conversation" else room() // 4
        reserved = room() - answers_limit
        for row, revision in reversed(
            list(zip(fixed.get("instruction_revisions", []), state["revisions"], strict=True))[-3:]
        ):
            answer = revision.get("previous_answer")
            if answer and room() - reserved >= 250:
                row["previous_answer"] = fit_text(answer, min(4002, room() - reserved - 32))

        if role in {"REVIEWER", "VERIFIER"} or role.startswith(("REPAIR", "CHECK-")):
            previous_findings = fixed.get("previous_review", {}).get("findings", [])
            duplicate_notes = {fixed.get("repair_findings", "")}
            if isinstance(previous_findings, list):
                duplicate_notes.update(previous_findings)
                duplicate_notes.add("\n".join(previous_findings))
            elif isinstance(previous_findings, str):
                duplicate_notes.add(previous_findings)
            add_notes(
                "test_results",
                [note for note in state["evidence"][-3:] if note not in duplicate_notes],
                max(0, min(2500, room() // 6)),
            )

        dependencies = list(fixed["dependencies"])
        if role != "ARCHITECT" and state["tasks"].get("ARCHITECT", {}).get("state") == "complete":
            dependencies = list(dict.fromkeys([*dependencies, "ARCHITECT"]))
        if dependencies and room() > 200:
            handoffs = fixed["handoffs"] = {}
            for index, name in enumerate(dependencies):
                baseline = room()
                handoffs[name] = ""
                allowance = (baseline // (2 if diffs else 1)) // (len(dependencies) - index)
                uncompressed = policy is not None and not policy.epoch_compact
                budget = min(limit if uncompressed else 4502, allowance - (baseline - room()) + 2)
                if budget < 24:
                    handoffs.pop(name)
                    continue
                full = state["tasks"][name]["output"]
                original = full
                if name == "ARCHITECT" and state["tasks"][role].get("paths") and not uncompressed:
                    if any(
                        k.startswith("handoff:ARCHITECT") for k in fixed.get("source_pages", {})
                    ):
                        del handoffs[name]
                        continue
                    excerpted = contract_excerpt(full, state["tasks"][role])
                    if excerpted != full:
                        reference = {"contract_read": "handoff:ARCHITECT#L1-L80"}
                        if room() > json_size(reference) + 32:
                            fixed.update(reference)
                            budget = min(budget, room() + 2, 2202)
                            full = excerpted
                selected = fit_text(full if uncompressed else compact_evidence(full), budget)
                if policy is not None and policy.epoch_compact and retain is not None:
                    lines = full.splitlines(keepends=True)
                    # Keep initial report or best query-matching lines. A named
                    # recovery handle points to the complete checkpoint output.
                    relevant = focus_lines(full, query, limit=min(650, budget), aged=True)
                    if relevant == full:
                        relevant = "".join(lines[:3])
                    cap = min(budget, 420, policy.budgets.hot_context_max * 3)
                    if fold_wins(selected, fit_text(relevant, cap), cache, pointer_bytes=100):
                        selected = (
                            retain_excerpt(original, relevant, retain, cache, cap) or selected
                        )
                handoffs[name] = selected
            if not handoffs:
                fixed.pop("handoffs")

        if diffs:
            ContextBroker.add_diffs(
                fixed,
                diffs,
                requested_diffs,
                limit,
                policy=policy,
                retain=retain,
                cache=cache,
            )

    @staticmethod
    def add_diffs(fixed, diffs, requested, limit, *, policy=None, retain=None, cache=None):
        manifest = {"proposed_changes": {}, "truncated_diffs": [], "omitted_diff_count": len(diffs)}
        if json_size(fixed) + json_size(manifest) > limit:
            return
        fixed.update(manifest)
        contents, truncated = manifest["proposed_changes"], manifest["truncated_diffs"]
        for name in diffs:
            contents[name] = ""
            truncated.append(name)
            if json_size(fixed) > limit:
                contents.pop(name)
                truncated.pop()
                break
        if len(contents) == len(diffs):
            fixed.pop("omitted_diff_count")
        else:
            fixed["omitted_diff_count"] -= len(contents)
        for index, name in enumerate(contents):
            # A requested staged file gets first use of the diff budget.
            peers = len(requested) - index if index < len(requested) else len(contents) - index
            budget = max(0, limit - json_size(fixed)) // peers + 2
            original = diffs[name]
            if name in requested or policy is not None and not policy.trim_level:
                delta = original
            elif policy is not None and policy.trim_level:
                context = compact_diff(original, context=3)
                delta = context if fold_wins(original, context, cache) else original
            else:
                delta = compact_diff(original)
            contents[name] = fit_text(delta, budget)
            if (
                name not in requested
                and contents[name] != original
                and policy is not None
                and policy.trim_level
                and retain is not None
            ):
                contents[name] = (
                    retain_excerpt(original, delta, retain, cache, budget) or contents[name]
                )
            if contents[name] == diffs[name]:
                truncated.remove(name)
