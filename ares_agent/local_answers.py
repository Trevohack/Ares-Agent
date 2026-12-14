"""Resolve small requests with deterministic local data."""

import re
from datetime import datetime
from decimal import Decimal, localcontext

from .efficiency import local_reply
from .local_router import TRAINING

_TIME = re.compile(
    r"(?:(?:hello|hi|hey)[\s,!.]+)?"
    r"(?:what(?:'s| is) the (?:current )?time|what time is it|current time)(?: now)?[?!.]*",
    re.I,
)
_ARITHMETIC = re.compile(
    r"(?:what(?:'s| is)\s+|calculate\s+)?"
    r"(-?\d{1,12}(?:\.\d{1,8})?)\s*([+*/×÷−-])\s*"
    r"(-?\d{1,12}(?:\.\d{1,8})?)\s*[?=]?",
    re.I,
)
_ANSWERS = {
    "pure_function": "A pure function returns the same result for the same inputs and has no side effects.",
    "json": "JSON means JavaScript Object Notation. It's a text format for values such as objects, arrays, strings and numbers.",
    "api": "An API is an application programming interface. It defines how one piece of software can request data or behavior from another.",
    "unit_test": "A unit test checks the behavior of a small piece of code, such as one function or class, against expected results.",
    "git_status": "Run `git status` in the repository to see staged, unstaged and untracked files.",
    "git_branch": "A Git branch is a named pointer to a commit. Run `git branch --show-current` to see the checked-out branch.",
    "git_diff": "Run `git diff` for unstaged changes to tracked files. Use `git diff --staged` to see the changes ready to commit.",
    "ares_models": "Run `/models` in Ares to see available models, or `ares models` from your shell.",
    "ares_usage": "Run `/usage` in Ares to see token usage and estimates for the current mission.",
    "ares_resume": "Run `/resume` in Ares to open a saved session, or `ares resume <id>` from your shell.",
}


def normalize_question(text):
    return " ".join(text.casefold().strip(" ?.!").split())


_QUESTIONS = {
    normalize_question(row["text"]): row["intent"] for row in TRAINING["questions"]
}
_QUESTIONS.update({
    "what is a pure function": "pure_function",
    "what does api stand for": "api",
    "what does json stand for": "json",
    "how do i see my git changes": "git_diff",
    "how do i check my token usage in ares": "ares_usage",
    "how do i resume a session in ares": "ares_resume",
})


def arithmetic(prompt):
    match = _ARITHMETIC.fullmatch(prompt)
    if not match:
        return None
    left, operator, right = match.groups()
    a, b = Decimal(left), Decimal(right)
    if operator in "/÷" and b == 0:
        return "Division by zero is undefined."
    with localcontext() as context:
        context.prec = 32
        if operator == "+":
            result = a + b
        elif operator in "-−":
            result = a - b
        elif operator in "*×":
            result = a * b
        else:
            result = a / b
        return format(result.normalize(), "f")


def cheap_reply(prompt):
    prompt = prompt.strip()
    if _TIME.fullmatch(prompt):
        now = datetime.now().astimezone()
        return now.strftime("%H:%M:%S %Z").rstrip()
    return _ANSWERS.get(_QUESTIONS.get(normalize_question(prompt), "")) or arithmetic(prompt) or local_reply(prompt)
