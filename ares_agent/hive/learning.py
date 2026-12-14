"""HIVE mission outcome learning, capability updates, and complexity weight calibration."""

from __future__ import annotations

import json
import math
import time
from typing import Any

from .complexity import DEFAULT_WEIGHTS, DIMENSIONS

HIVE_LEARNING_SCHEMA = """
CREATE TABLE IF NOT EXISTS hive_outcomes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL,
    pid TEXT NOT NULL,
    task_id TEXT NOT NULL,
    parent_role TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    categories TEXT NOT NULL,
    predicted_complexity REAL NOT NULL,
    actual_complexity REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL,
    duration_seconds REAL NOT NULL DEFAULT 0.0,
    retries INTEGER NOT NULL DEFAULT 0,
    review_findings INTEGER NOT NULL DEFAULT 0,
    repairs INTEGER NOT NULL DEFAULT 0,
    verified_success INTEGER NOT NULL DEFAULT 0,
    integration_overhead REAL NOT NULL DEFAULT 0.0,
    dimensions_json TEXT NOT NULL DEFAULT '{}',
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hive_outcomes_model ON hive_outcomes(model_ref, recorded_at);
CREATE INDEX IF NOT EXISTS hive_outcomes_ws ON hive_outcomes(workspace, recorded_at);
"""


class HiveLearning:
    """Records verified mission/task outcomes locally and calibrates routing & complexity."""

    MIN_OBSERVATIONS = 3
    HALF_LIFE_DAYS = 30.0

    def __init__(self, store):
        self.store = store

    def record_task_outcome(
        self,
        *,
        workspace: str,
        pid: str,
        task_id: str,
        parent_role: str,
        model_ref: str,
        categories: list[str] | tuple[str, ...],
        predicted_complexity: float,
        actual_complexity: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost: float | None = None,
        duration_seconds: float = 0.0,
        retries: int = 0,
        review_findings: int = 0,
        repairs: int = 0,
        verified_success: bool | None = False,
        integration_overhead: float = 0.0,
        dimensions: dict[str, float] | None = None,
        replace_existing: bool = False,
    ) -> None:
        if not model_ref:
            return
        with self.store.connect() as db:
            if replace_existing:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM hive_outcomes WHERE pid=? AND task_id=?", (pid, task_id))
            db.execute(
                """INSERT INTO hive_outcomes(
                    workspace, pid, task_id, parent_role, model_ref, categories,
                    predicted_complexity, actual_complexity, input_tokens, output_tokens,
                    cost, duration_seconds, retries, review_findings, repairs,
                    verified_success, integration_overhead, dimensions_json, recorded_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(workspace),
                    pid,
                    task_id,
                    parent_role,
                    model_ref,
                    json.dumps(list(categories)),
                    float(predicted_complexity),
                    float(actual_complexity),
                    int(input_tokens),
                    int(output_tokens),
                    None if cost is None else float(cost),
                    float(duration_seconds),
                    int(retries),
                    int(review_findings),
                    int(repairs),
                    -1 if verified_success is None else int(verified_success),
                    float(integration_overhead),
                    json.dumps(dimensions or {}),
                    time.time(),
                ),
            )

    def record_mission(self, pid: str, workspace: str, state: dict[str, Any]) -> int:
        """Extract per-worker outcomes at mission completion/checkpoint without modifying safety rules."""
        hive = state.get("hive") or {}
        workers = hive.get("workers") or {}
        usage = state.get("usage") or []
        verification = state.get("verification") or {}
        overall_ok = (state.get("phase") == "complete" and verification.get("status") == "passed"
                      and verification.get("level") == "runtime")
        count = 0
        for tid, task in state.get("tasks", {}).items():
            if tid == "VERIFIER" or task.get("local_check"):
                continue
            model_ref = task.get("model", "")
            if not model_ref or model_ref == "local":
                continue
            worker: dict[str, Any] = next((w for w in workers.values() if w.get("task_id") == tid), {})
            parent_role = worker.get("parent_role") or tid.split("-", 1)[0]
            rows = [u for u in usage if u.get("role") == tid and u.get("model") == model_ref]
            # The transport retry index spans models. Only this model's
            # rejected or incomplete results are evidence about its work.
            retries = sum(
                1 for u in rows if u.get("result_error") or (
                    u.get("status") == "interrupted" and (
                        u.get("failure_kind") in {"empty", "output_limit", "context", "invalid_result"}
                        or "MAX_TOKENS" in u.get("failure", "")
                    )
                )
            )
            findings = len(task.get("review_findings", []))
            repairs = sum(
                1 for u in rows
                if u.get("status") == "ok" and u.get("accepted") is False and not u.get("result_error")
            )
            predicted = float(worker.get("complexity_score", hive.get("complexity", {}).get("score", 35.0)))
            # Actual complexity reflects observed retries, findings, and repairs
            actual = min(100.0, max(5.0, predicted + retries * 8.0 + repairs * 12.0 + findings * 4.0 - (5.0 if overall_ok and retries == 0 and repairs == 0 else 0.0)))
            caps = (task.get("hive_task") or {}).get("required_capabilities", []) or [parent_role.lower()]
            in_tok = sum(u.get("input", 0) for u in rows if u.get("reported"))
            out_tok = sum(u.get("output", 0) for u in rows if u.get("reported"))
            costs = [u.get("cost") for u in rows]
            cost = sum(c for c in costs if c is not None) if costs and all(c is not None for c in costs) else None
            self.record_task_outcome(
                workspace=workspace,
                pid=pid,
                task_id=tid,
                parent_role=parent_role,
                model_ref=model_ref,
                categories=caps,
                predicted_complexity=predicted,
                actual_complexity=actual,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost=cost,
                duration_seconds=float(task.get("seconds", 0.0)),
                retries=retries,
                review_findings=findings,
                repairs=repairs,
                verified_success=(True if overall_ok and task.get("state") == "complete"
                                  else False if task.get("state") == "failed" or task.get("result_error")
                                  else None),
                dimensions=hive.get("complexity", {}).get("dimensions", {}),
                replace_existing=True,
            )
            count += 1
        return count

    def capability_estimates(self, *, now: float | None = None) -> dict[str, dict[str, dict[str, float]]]:
        """Compute recency-weighted, confidence-gated capability scores from historical outcomes."""
        current_time = now or time.time()
        half_life_sec = self.HALF_LIFE_DAYS * 86400.0
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT model_ref, categories, verified_success, retries, repairs, recorded_at
                   FROM hive_outcomes WHERE verified_success >= 0 ORDER BY recorded_at DESC LIMIT 1000"""
            ).fetchall()

        acc: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for model_ref, cats_json, ok, retries, repairs, ts in rows:
            age = max(0.0, current_time - float(ts))
            weight = math.exp(-math.log(2) * age / half_life_sec)
            # Clean completion = 1.0, repaired success = 0.55, failed = 0.1
            outcome_score = 1.0 if (ok and retries == 0 and repairs == 0) else (0.55 if ok else 0.10)
            try:
                cats = json.loads(cats_json)
            except ValueError:
                cats = []
            for cat in cats:
                acc.setdefault((model_ref, cat), []).append((weight, outcome_score))

        out: dict[str, dict[str, dict[str, float]]] = {}
        for (model_ref, cat), pairs in acc.items():
            samples = len(pairs)
            if samples < self.MIN_OBSERVATIONS:
                continue
            total_w = sum(w for w, _ in pairs)
            if total_w <= 0:
                continue
            mean_score = sum(w * s for w, s in pairs) / total_w
            confidence = min(1.0, samples / (samples + 4.0))
            out.setdefault(model_ref, {})[cat] = {
                "score": round(mean_score, 4),
                "samples": float(samples),
                "confidence": round(confidence, 4),
            }
        return out

    def calibrated_weights(self) -> dict[str, float]:
        """Adjust complexity dimension weights only when sufficient outcome samples exist."""
        weights = dict(DEFAULT_WEIGHTS)
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT predicted_complexity, actual_complexity, dimensions_json
                   FROM hive_outcomes ORDER BY recorded_at DESC LIMIT 200"""
            ).fetchall()
        if len(rows) < self.MIN_OBSERVATIONS * 2:
            return weights
        for dim in DIMENSIONS:
            err_sum = 0.0
            n = 0
            for pred, actual, dim_json in rows:
                try:
                    dims = json.loads(dim_json)
                except ValueError:
                    continue
                if dim not in dims:
                    continue
                val = float(dims[dim]) / 100.0
                err = (float(actual) - float(pred)) / 100.0
                err_sum += err * val
                n += 1
            if n >= self.MIN_OBSERVATIONS * 2:
                delta = max(-0.25, min(0.25, (err_sum / n) * 0.5))
                weights[dim] = round(max(0.4, min(2.2, weights[dim] + delta)), 3)
        return weights
