"""Keep essential text exact and spend context on the current task."""

import csv
import io
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import groupby
from math import log

_STOP = frozenset(
    "a an and are as at be build by can could do does edit for from how in into is it make "
    "of on one or our please should that the their this to use was we what when where which who "
    "will with would you your".split()
)
_DIAGNOSTIC = re.compile(
    r"\b(?:errors?|warn(?:ing)?s?|fail(?:ed|ure)?|exceptions?|trace(?:back)?|denied|"
    r"timeout|skipped?|invalid|fatal|panic|abort(?:ed)?|assert(?:ion(?:error)?)?)\b",
    re.I,
)
_SUMMARY = re.compile(
    r"\b(?:exit\s+\d+|\d+\s+(?:passed|failed|skipped|errors?)|test results?)\b", re.I
)


@dataclass(frozen=True)
class CacheEconomics:
    """Cost factors for a previously measured, unchanged cache boundary."""

    read_multiplier: float = 1.0
    write_multiplier: float = 1.0
    warm_suffix: bool = False
    rewritten_suffix_bytes: int = 0


def fold_wins(original, candidate, cache=None, *, pointer_bytes=0):
    """Require a byte-size win and a conservative estimated prompt-cost win."""
    original_size = len(compact_json(original).encode())
    candidate_size = len(compact_json(candidate).encode()) + pointer_bytes
    if candidate_size + 32 >= original_size * 0.90:
        return False
    if cache is None or not cache.warm_suffix:
        return True
    unchanged = max(0, cache.rewritten_suffix_bytes)
    return (unchanged + candidate_size) * cache.write_multiplier < (
        unchanged + original_size
    ) * cache.read_multiplier


def archive_result(retain, body):
    try:
        return retain(body)
    except (OSError, sqlite3.Error):
        return None


def words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]{2,}", text.casefold()) if word not in _STOP}


def render_lines(lines, retained):
    """Keep the source order and report one-based ranges for omitted runs."""
    result = []
    for keep, indices in groupby(range(len(lines)), key=lambda i: i in retained):
        run = list(indices)
        if keep:
            result.extend(lines[i] for i in run)
        else:
            result.append(f"[Omitted L{run[0] + 1}-L{run[-1] + 1}]\n")
    return "".join(result)


def focus_lines(text, query, *, limit=2100, aged=False, source=False):
    """Rank verbatim lines by local term relevance and keep diagnostic context."""
    terms = query if isinstance(query, set) else words(query)
    raw = text.encode()
    if len(raw) < 1024 or (len(terms) < 2 and not aged) or len(raw) > 4 * 1024 * 1024:
        return text
    lines = text.splitlines(keepends=True)
    if len(lines) < 10 or re.search(r"\[(?:Omitted L|Omitted characters |Repeated L)", text):
        return text
    line_terms = [words(line) & terms for line in lines]
    frequency = Counter(term for row in line_terms for term in row)
    rank = [
        sum(log(1 + (len(lines) - frequency[v] + 0.5) / (frequency[v] + 0.5)) for v in sorted(row))
        for row in line_terms
    ]
    if not any(rank) and not aged:
        return text
    diagnostics = {
        i
        for i, line in enumerate(lines)
        if _DIAGNOSTIC.search(line)
        or _SUMMARY.search(line)
        or line.startswith(("    at ", "  File "))
    }
    keep = {0, 1, len(lines) - 1, *diagnostics}
    for i in diagnostics:
        keep.update(j for j in (i - 1, i + 1) if 0 <= j < len(lines))
    sizes = [len(line.encode()) for line in lines]
    budget = limit - sum(sizes[i] for i in keep)
    # Keep at least one source header alongside code. Explicit source pages
    # bypass ranking, so an edit can always read an exact contiguous region.
    for i in sorted(range(len(lines)), key=lambda i: (-rank[i], i)):
        if rank[i] == 0 or budget <= 0:
            break
        neighbours = (i - 1, i, i + 1) if source else (i,)
        fresh = {j for j in neighbours if 0 <= j < len(lines)} - keep
        cost = sum(sizes[j] for j in fresh)
        if cost <= budget:
            keep.update(fresh)
            budget -= cost
    return render_lines(lines, keep)


def fold_repeat_lines(text):
    """Retain one exact line and point to it when a long row repeats later."""
    seen = {}
    packed = []
    for i, line in enumerate(text.splitlines(keepends=True), 1):
        if len(line.encode()) >= 72 and not _DIAGNOSTIC.search(line) and not line.startswith("["):
            first = seen.setdefault(line, i)
            if first != i:
                packed.append(f"[L{i} repeats L{first}]\n")
                continue
        packed.append(line)
    return "".join(packed)


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def compact_evidence(text: str) -> str:
    """Keep distinct log lines in order, encoding only identical adjacent lines."""
    result: list[str] = []
    for line, matches in groupby(text.splitlines(keepends=True)):
        count = sum(1 for _ in matches)
        # Keep short lines verbatim if the count marker would use more space.
        marker = f"[Previous line repeats {count - 1} times]\n"
        if line.strip() and count >= 3 and len(marker.encode()) < len(line.encode()) * (count - 1):
            result.extend((line, marker))
        else:
            result.append(line * count)
    candidate = "".join(result)
    return candidate if len(candidate.encode()) < len(text.encode()) else text


def requirement_refs(prompt: str, requirements: list[dict]) -> list[list]:
    """Reference exact source lines, leaving any nonmatching requirements inline."""
    original: dict[str, int] = {}
    for number, line in enumerate(prompt.splitlines(), 1):
        original.setdefault(line.strip(), number)
    return [[row["id"], original.get(row["text"], row["text"])] for row in requirements]


def compact_diff(diff: str, *, context=None) -> str:
    """Fold unchanged context only. The stored patch remains available by path."""
    if context is not None:
        original = diff.splitlines(keepends=True)
        keep = {i for i, line in enumerate(original) if not line.startswith(" ")}
        for i, line in enumerate(original):
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
                keep.update(range(max(0, i - context), min(len(original), i + context + 1)))
        return render_lines(original, keep)
    lines = []
    for unchanged, group in groupby(
        diff.splitlines(keepends=True), lambda line: line.startswith(" ")
    ):
        run = list(group)
        if unchanged and len(run) > 2:
            marker = f"[{len(run) - 2} unchanged lines]\n"
            if len(marker.encode()) < sum(len(line.encode()) for line in run[1:-1]):
                run = [run[0], marker, run[-1]]
        lines.extend(run)
    return "".join(lines)


def compact_log(log: str) -> str:
    """Fold ordinary progress runs, preserving diagnostics and stack frames verbatim."""
    lines = log.splitlines(keepends=True)
    passed = re.compile(
        r"^(?:[\w./\\-]+\.py::[^\n]+ PASSED(?:\s+\[\s*\d{1,3}%\])?|"
        r"--- PASS: Test[\w/-]+ \(\d+(?:\.\d+)?s\))[^\S\n]*\n?$"
    )
    # Pytest emits exact node IDs on failures. Keep every diagnostic, the final
    # summary and representative successful rows with their original spelling.
    folded = []
    for success, group in groupby(lines, lambda line: bool(passed.fullmatch(line))):
        run = list(group)
        if success and len(run) >= 8:
            run = [run[0], f"[{len(run) - 2} passing test rows omitted]\n", run[-1]]
        folded.extend(run)
    lines = compact_evidence("".join(folded)).splitlines(keepends=True)
    ordinary = re.compile(r"^\s*(?:INFO|DEBUG|PROGRESS)\b", re.I)
    result = []
    for progress, group in groupby(
        lines, lambda line: bool(ordinary.match(line) and not _DIAGNOSTIC.search(line))
    ):
        run = list(group)
        if progress and len(run) > 4:
            marker = f"[{len(run) - 2} progress lines]\n"
            if len(marker.encode()) < sum(len(line.encode()) for line in run[1:-1]):
                run = [run[0], marker, run[-1]]
        result.extend(run)
    return "".join(result)


def local_reply(prompt: str) -> str | None:
    greeting = prompt.strip().casefold().rstrip("!., 👋")
    if greeting in {"hi", "hey", "hello", "hiya", "hi there", "hello there", "hey there"}:
        return "Hey! What are we building?"
    return None


class _JSONNumber(str):
    """Keep JSON numeric spelling and precision when sharing rows."""


class _JSONObject(list):
    pass


def _json_table(text):
    """Share repeated JSON field names across uniform scalar rows."""
    rows = json.loads(
        text, parse_int=_JSONNumber, parse_float=_JSONNumber, object_pairs_hook=_JSONObject
    )
    if type(rows) is not list or len(rows) < 4 or not all(type(row) is _JSONObject for row in rows):
        return None
    keys = [key for key, _ in rows[0]]
    if len(keys) < 2 or len(keys) != len(set(keys)):
        return None
    lines = ["JSON table (header, then one JSON array per row)", compact_json(keys)]
    for row in rows:
        if [key for key, _ in row] != keys:
            return None
        cells = []
        for _, value in row:
            if value is not None and type(value) not in (str, bool, _JSONNumber):
                return None
            cells.append(str(value) if type(value) is _JSONNumber else compact_json(value))
        lines.append("[" + ",".join(cells) + "]")
    return "\n".join(lines)


def _delimited_table(text):
    """Factor invariant columns while retaining every varying cell in order."""
    first = text.partition("\n")[0]
    delimiter = "\t" if "\t" in first else ","
    if delimiter not in first:
        return None
    try:
        header, *rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    except (ValueError, csv.Error):
        return None
    if (
        len(rows) < 8
        or len(set(header)) != len(header)
        or not all(re.fullmatch(r"[\w][\w .-]{0,60}", name) for name in header)
        or any(len(row) != len(header) for row in rows)
    ):
        return None
    constants = {
        index for index in range(len(header)) if all(row[index] == rows[0][index] for row in rows)
    }
    if not constants:
        return None
    schema = {
        "columns": header,
        "constant_columns": {header[i]: rows[0][i] for i in sorted(constants)},
        "row_count": len(rows),
    }
    return "\n".join(
        [
            "Delimited table (constant columns apply to every row)",
            compact_json(schema),
            *(
                compact_json([cell for index, cell in enumerate(row) if index not in constants])
                for row in rows
                if len(constants) != len(header)
            ),
        ]
    )


class _PageText(HTMLParser):
    """Extract rendered text and anchor targets from documentation pages."""

    hidden = {"script", "style", "template"}
    breaks = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "p",
        "pre",
        "section",
        "td",
        "th",
        "tr",
    }

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.ignored: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag in self.breaks:
            self.parts.append("\n")
        if tag == "a":
            self.links.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag):
        if self.ignored:
            if self.ignored[-1] == tag:
                self.ignored.pop()
            return
        if tag in self.breaks:
            self.parts.append("\n")
        if tag == "a" and self.links:
            link = self.links.pop()
            if link and not link.casefold().startswith(("javascript:", "data:")):
                self.parts.append(f" <{link}>")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def tool_preview(text, *, tool=""):
    if tool == "docs.fetch" and re.match(r"\s*<(?:!doctype\s+html\b|html[\s>])", text, re.I):
        parser = _PageText()
        try:
            parser.feed(text)
            parser.close()
        except (AssertionError, ValueError, RecursionError):
            return text
        visible = "".join(parser.parts)
        if visible.strip():
            return min((text, visible), key=lambda value: len(value.encode()))
    if text.lstrip().startswith(("{", "[")):
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            return text
        # Remove whitespace outside quoted strings, preserving numeric literals and duplicate keys.
        tokens = re.findall(r'"(?:\\.|[^"\\])*"|[^\s"]+', text)
        compact = "".join(tokens)
        table = _json_table(text)
        if table:
            try:
                return min((compact, table), key=lambda value: len(value.encode()))
            except UnicodeEncodeError:
                pass
        return compact
    table = _delimited_table(text)
    if table and len(table.encode()) < len(text.encode()):
        return table
    return compact_log(text)


def bounded_preview(text, budget=6500, *, tool=""):
    """Use structured reductions before excerpting large, unknown outputs."""
    excerpt = tool_preview(text, tool=tool)
    if len(excerpt.encode()) <= budget:
        return excerpt
    # Excerpt the raw result at a character boundary. A compact table or JSON
    # prefix alone can look like a complete structured result.
    raw = text.encode()
    head = raw[: budget // 3].decode(errors="ignore")
    tail = raw[-budget // 4 :].decode(errors="ignore")
    first_omitted = len(head)
    last_omitted = len(text) - len(tail)
    marker = (
        f"\n[Omitted characters {first_omitted} through {last_omitted - 1}. "
        "Use result.read to recover the original.]\n"
    )
    remaining = budget - len((head + marker + tail).encode())
    diagnostics = []
    offset = first_omitted
    for line in text[first_omitted:last_omitted].splitlines(keepends=True):
        end = offset + len(line)
        complete = (offset == 0 or text[offset - 1] == "\n") and line.endswith("\n")
        if complete and _DIAGNOSTIC.search(line):
            entry = f"[Diagnostic at offset {offset}]\n{line}"
            size = len(entry.encode())
            if size <= remaining:
                diagnostics.append(entry)
                remaining -= size
        offset = end
    return head + marker + "".join(diagnostics) + tail


def focused_tool_result(text, query, *, tool="", policy=None, cache=None):
    """Fold optional output, leaving recovery and permissions to the caller."""
    if policy is not None and policy.optimization == "off":
        return text
    if policy is None or not policy.trim_level:
        return bounded_preview(text, tool=tool)
    ranked = (
        focus_lines(text, query)
        if tool in {"tests.run", "shell.run", "code.search", "plugin.run"}
        else text
    )
    candidate = min(
        (ranked, fold_repeat_lines(text), bounded_preview(text, tool=tool)),
        key=lambda value: len(compact_json(value).encode()),
    )
    return candidate if fold_wins(text, candidate, cache, pointer_bytes=100) else text


def aged_tool_results(results, query, retain, cache):
    """Demote only stale optional results from the current stateless turn."""
    packed = list(results)
    for i, row in enumerate(packed[:-2]):
        body = row.get("result")
        if not isinstance(body, str) or row.get("tool") in {
            "result.read",
            "ares_retrieve",
            "evidence.block",
            "app.read",
        }:
            continue
        if row.get("recovery_handle") is None and retain is None:
            continue
        candidate = focus_lines(body, query, limit=1300, aged=True)
        if fold_wins(body, candidate, cache, pointer_bytes=100):
            handle = row.get("recovery_handle") or archive_result(retain, body)
            if handle:
                packed[i] = {**row, "result": candidate, "recovery_handle": handle}
    return packed


def evidence_block(name, text):
    """Execute a bundled text recipe against one retained output."""
    if name == "test-summary":
        return bounded_preview(text, budget=4000, tool="tests.run")
    if name == "first-error":
        lines = text.splitlines(keepends=True)
        first = next((i for i, line in enumerate(lines) if _DIAGNOSTIC.search(line)), None)
        if first is None:
            return "No diagnostic lines detected."
        start, end = max(0, first - 2), min(len(lines), first + 3)
        return f"L{start + 1}-L{end}\n" + "".join(lines[start:end])
    if name == "json-peek":
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError("The retained result is not JSON") from None
        return bounded_preview(text, budget=4000)
    raise ValueError("Unknown evidence block. Use test-summary, first-error, or json-peek.")


_STYLES = {
    "normal": "",
    "concise": " Answer directly. Skip filler and repeated recaps; keep every technical fact, caveat, identifier, error, and code requirement exact.",
    "terse": " Lead with the answer. Use short phrases, omit filler and repeated facts. Preserve negations, code, commands, paths, errors, numbers and units. Use full sentences when sequence, meaning or an approval could be unclear.",
    "ultra": " Use terse bullets or fragments for chat and summaries. Drop optional articles and boilerplate. Keep every requirement, fact, negation, code block, command, path, error, number and unit. Use full sentences for questions, approvals and ambiguous steps. Keep project files in their requested style.",
}


def style_instruction(style: str) -> str:
    return _STYLES[style]


def styles() -> tuple[str, ...]:
    return tuple(_STYLES)


def compact_tool_results(results):
    """Keep one verbatim copy per large result within this request."""
    first = {}
    packed = []
    for index, row in enumerate(results, 1):
        body = row.get("result")
        if isinstance(body, str) and len(body) >= 512:
            if body in first:
                packed.append(
                    {
                        **{k: v for k, v in row.items() if k != "result"},
                        "same_result_as": first[body],
                    }
                )
                continue
            first[body] = index
        packed.append(row)
    return packed
