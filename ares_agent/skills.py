"""Reviewable, user-local skills derived from verified development runs."""

import re
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_skills(
    id TEXT PRIMARY KEY, family TEXT NOT NULL, check_kind TEXT NOT NULL,
    body TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS workflow_observations(
    pid TEXT PRIMARY KEY, skill_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_skill_runs(
    pid TEXT NOT NULL, skill_id TEXT NOT NULL, success INTEGER NOT NULL,
    reported_tokens INTEGER, estimated_tokens INTEGER NOT NULL,
    PRIMARY KEY(pid,skill_id)
);
"""

STACKS = {
    "python": (r"\b(?:python|pytest|fastapi|django|flask)\b|\.py\b", {"pyproject.toml"}),
    "web": (r"\b(?:javascript|typescript|react|vite|npm|node(?:\.js)?|html|web app)\b",
            {"package.json", "index.html"}),
}


def workflow_family(root, prompt, paths=()):
    query = prompt.casefold()
    matches = [name for name, (pattern, _) in STACKS.items() if re.search(pattern, query)]
    if not matches:
        matches = [
            name for name, (_, markers) in STACKS.items()
            if any((root / marker).is_file() for marker in markers)
        ]
        if any(path.endswith(".py") for path in paths):
            matches.append("python")
        if any(path.endswith((".html", ".js", ".mjs", ".cjs", ".ts", ".tsx")) for path in paths):
            matches.append("web")
    if len(set(matches)) != 1:
        return ""
    action = re.search(r"\b(fix|repair|refactor|update|modify|build|create|implement|add|write)\b", query)
    maintain = action and action[0] in {"fix", "repair", "refactor", "update", "modify"}
    return matches[0] + ("-maintain" if maintain else "-build")


def skill_text(key, family, check_kind, repaired):
    language = "Python" if family.startswith("python-") else "web"
    action = "Update" if family.endswith("-maintain") else "Build"
    steps = [
        "Read the relevant files and acceptance criteria. Keep exact requirements in the handoff.",
        "Stage the smallest coherent change and inspect the affected diff before publishing.",
    ]
    if check_kind == "sandbox-tests":
        steps.append("Use the configured sandbox verifier to run the project's tests on staged files.")
    else:
        steps.append("Use Ares's local checks on staged files. Report syntax checks separately from runtime tests.")
    if repaired:
        steps.append("Use the first actionable verifier diagnostic to make a focused repair, then recheck.")
    else:
        steps.append("If checks fail, repair the reported issue before applying the affected change.")
    return (
        f"---\nname: {key}\ndescription: {action} {language} code with staged verification.\n---\n\n"
        f"# {action} {language} code with staged verification\n\n"
        + "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1)) + "\n"
    )


@dataclass(frozen=True)
class Skill:
    id: str
    body: str
    approval: int
    observations: int
    runs: int
    successes: int
    reported_runs: int
    avg_tokens: float | None
    estimated_runs: int
    avg_estimate: float | None

    @property
    def approved(self):
        return self.approval == 1

    @property
    def ranking(self):
        # Smooth early success rates. Prefer lower measured costs at equal reliability.
        rate = (self.successes + 1) / (self.runs + 2)
        cost = self.avg_tokens if self.avg_tokens is not None else float("inf")
        return (-rate, cost, -self.observations, self.id)

    def summary(self):
        status = {0: "draft", 1: "active", 2: "disabled"}[self.approval]
        rate = f"{self.successes}/{self.runs} verified" if self.runs else "no tracked uses yet"
        measured = (
            f" · {self.avg_tokens:,.0f} avg reported tok ({self.reported_runs} runs)"
            if self.avg_tokens is not None else ""
        )
        estimated = (
            f" · {self.avg_estimate:,.0f} avg estimated tok ({self.estimated_runs} runs)"
            if self.avg_estimate is not None else ""
        )
        return f"{self.id} · {status} · {self.observations} source runs · {rate}{measured}{estimated}"


class Skills:
    def __init__(self, store):
        self.store = store

    def path(self, key):
        if not re.fullmatch(r"[a-z0-9-]{1,80}", key):
            raise ValueError("Invalid skill name")
        target = self.store.home / "skills" / key / "SKILL.md"
        if target.resolve() != target or not target.is_relative_to(self.store.home):
            raise ValueError("Skill paths must stay inside Ares data and cannot be links")
        return target

    def list(self, family=""):
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT s.id,s.body,s.approved,
                   (SELECT count(*) FROM workflow_observations WHERE skill_id=s.id),
                   count(r.pid),coalesce(sum(r.success),0),count(r.reported_tokens),
                   avg(r.reported_tokens),
                   count(CASE WHEN r.reported_tokens IS NULL THEN r.pid END),
                   avg(CASE WHEN r.reported_tokens IS NULL THEN r.estimated_tokens END)
                   FROM workflow_skills s LEFT JOIN workflow_skill_runs r ON r.skill_id=s.id
                   WHERE (?='' OR s.family=?) GROUP BY s.id ORDER BY s.id""",
                (family, family),
            ).fetchall()
        return [Skill(*row) for row in rows]

    def show(self, key):
        for skill in self.list():
            if skill.id == key:
                return skill
        raise ValueError("Choose a skill listed by /skills")

    def approve(self, skill):
        if not self.matches_file(skill.id, skill.body):
            raise ValueError("SKILL.md differs from the reviewed draft. Restore the reviewed text first.")
        with self.store.connect() as db:
            if not db.execute(
                "UPDATE workflow_skills SET approved=1 WHERE id=? AND body=?",
                (skill.id, skill.body),
            ).rowcount:
                raise ValueError("Skill changed after review")

    def matches_file(self, key, body):
        expected = body.encode("utf-8")
        try:
            with self.path(key).open("rb") as file:
                return file.read(len(expected) + 1) == expected
        except (OSError, ValueError):
            return False

    def disable(self, key):
        with self.store.connect() as db:
            if not db.execute("UPDATE workflow_skills SET approved=2 WHERE id=?", (key,)).rowcount:
                raise ValueError("Choose a skill listed by /skills")

    def select(self, root, prompt, state):
        if state["category"] != "development":
            return None
        family = workflow_family(root, prompt, state["changes"])
        if not family:
            return None
        candidates = sorted(self.list(family), key=lambda skill: skill.ranking)
        previous = next((row["skill"] for row in reversed(state["usage"]) if row.get("skill")), "")
        if previous:
            candidates.sort(key=lambda skill: skill.id != previous)
        for skill in candidates:
            if skill.approved and self.matches_file(skill.id, skill.body):
                return skill
        return None

    def record(self, pid, root, prompt, state):
        from .storage import atomic_text

        if state["category"] != "development" or state["phase"] not in {"complete", "blocked"}:
            return None
        check = state["tasks"].get("VERIFIER", {})
        check_kind = check.get("skill_verification")
        passed = (
            state["phase"] == "complete" and check.get("state") == "complete"
            and check_kind in {"local-checks", "sandbox-tests"}
            and bool(state["changes"] or state["applied"])
        )
        usage = state["usage"]
        with self.store.connect() as db:
            for key in {row["skill"] for row in usage if row.get("skill")}:
                calls = [row for row in usage if row.get("skill") == key]
                reported = all(row.get("reported") for row in calls)
                db.execute(
                    """INSERT INTO workflow_skill_runs VALUES(?,?,?,?,?)
                       ON CONFLICT(pid,skill_id) DO UPDATE SET success=excluded.success,
                       reported_tokens=excluded.reported_tokens,estimated_tokens=excluded.estimated_tokens""",
                    (pid, key, passed, sum(r["input"] + r["output"] for r in calls) if reported else None,
                     sum(r["charged_tokens"] for r in calls)),
                )
            if not passed or not usage:
                return None
            paths = {*state["changes"], *state["applied"]}
            family = workflow_family(root, prompt, paths)
            if not family:
                return None
            repaired = bool(state.get("solo_repairs")) or any(
                role.startswith("REPAIR-") for role in state["tasks"]
            )
            key = f"{family}-{'repair' if repaired else 'stage'}-{check_kind}"
            db.execute("INSERT OR IGNORE INTO workflow_observations VALUES(?,?)", (pid, key))
            hits = db.execute(
                "SELECT count(*) FROM workflow_observations WHERE skill_id=?", (key,)
            ).fetchone()[0]
            if hits < 2 or db.execute("SELECT 1 FROM workflow_skills WHERE id=?", (key,)).fetchone():
                return None
            body = skill_text(key, family, check_kind, repaired)
            path = self.path(key)
            if path.exists():
                if not self.matches_file(key, body):
                    return None
            else:
                atomic_text(path, body, create_only=True)
            db.execute("INSERT INTO workflow_skills VALUES(?,?,?,?,0)", (key, family, check_kind, body))
            return key
