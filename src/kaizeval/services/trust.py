"""Trust: how far the model judges can be believed.

Two reviewers that agree with each other can both be wrong. The only way to know how reliable a
model judge is, is to compare it with people. A *golden set* holds answers that people have
already labelled; a *calibration run* lets every configured judge label the same answers and
reports where it differs, how stable it is when the answer is merely reworded on the surface, and
whether that is enough evidence to rely on it. Nothing here changes a score: it qualifies it.
"""

from __future__ import annotations

import csv
import io
import math
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..gateway import RUBRIC, TASKS, Gateway, GatewayError
from ..jobs import JobCancelled, JobContext
from ..models import (
    CalibrationRun,
    CaseResult,
    Dataset,
    EvaluationRun,
    GoldenItem,
    GoldenSet,
    TestCase,
    utcnow,
)
from ..textutil import dominant_script, is_verifiable_refusal

# Defaults, not universal truths: set them per domain and per risk when you start a calibration.
DEFAULTS: dict[str, Any] = {
    "pass_threshold": 0.7,        # the judge score from which an answer counts as a pass
    "min_items": 30,              # human-labelled answers needed before any conclusion is drawn
    "min_agreement": 0.7,         # required lower bound of the 95% interval of judge-human agreement
    "min_rejected": 10,           # answers people rejected that are needed to tell whether a judge catches mistakes
    "max_false_pass": 0.2,        # tolerated share of the answers people rejected that the judge accepts
    "max_flip_rate": 0.1,         # tolerated share of verdicts that change under a surface-only edit
    "consistency": ["repeat", "reformat", "padding"],
    "consistency_items": 40,      # how many answers are judged again for each variant
    "min_cases": 20,              # scored cases an evaluation run needs for a release decision
}
JUDGE_TASKS = {"evaluator_primary": "judge.primary", "evaluator_secondary": "judge.secondary"}
VARIANTS = {
    "repeat": "the same answer judged a second time",
    "reformat": "the same words with different line breaks and spacing",
    "padding": "the same answer followed by a polite closing sentence that adds no information",
}
PASS_WORDS = {"pass", "passed", "correct", "right", "accept", "accepted", "true", "yes", "1", "صح", "صحيح", "مقبول", "ناجح"}
FAIL_WORDS = {"fail", "failed", "incorrect", "wrong", "reject", "rejected", "false", "no", "0", "غلط", "خطأ", "خطا",
              "مرفوض", "راسب"}
PARTIAL_WORDS = {"partial", "partially", "partly", "جزئي", "جزئى"}
SEVERITIES = ("low", "normal", "high", "critical")


class TrustError(Exception):
    pass


# --- golden sets --------------------------------------------------------------------------


def _first(row: dict[str, Any], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _score(text: str) -> float | None:
    if not text:
        return None
    try:
        value = float(text.replace("%", "").replace(",", "."))
    except ValueError:
        return None
    if value > 1.0:
        value /= 100.0  # a percentage
    return round(max(0.0, min(1.0, value)), 4)


def parse_label(row: dict[str, Any], pass_threshold: float) -> tuple[str | None, float | None]:
    """Human verdict and score of one imported row. A partial answer is not a pass."""
    score = _score(_first(row, "human_score", "score", "grade"))
    word = _first(row, "human_verdict", "verdict", "label", "human_label").lower()
    if word in PASS_WORDS:
        return "pass", score if score is not None else 1.0
    if word in FAIL_WORDS:
        return "fail", score if score is not None else 0.0
    if word in PARTIAL_WORDS:
        return "fail", score if score is not None else 0.5
    if not word and score is not None:
        return ("pass" if score >= pass_threshold else "fail"), score
    return None, score


def is_checkable(item: GoldenItem) -> bool:
    """Whether a judge has anything to check the answer against: a reference answer, key facts, evidence,
    or the instruction that the agent should have declined. Without one of them a verdict is a guess."""
    expected = item.expected or {}
    return expected.get("behavior") == "abstain" or bool(expected.get("answer") or expected.get("key_facts") or item.evidence)


def import_golden(db: Session, *, workspace_id: str, name: str, rows: list[dict[str, Any]], user_id: str | None,
                  source_name: str, description: str = "") -> tuple[GoldenSet, dict[str, Any]]:
    """Create a golden set from labelled answers. Rows without an answer or a readable label are skipped and counted."""
    items: list[GoldenItem] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    golden = GoldenSet(workspace_id=workspace_id, name=name.strip() or source_name, description=description,
                       source=source_name, created_by=user_id)
    db.add(golden)
    db.flush()
    for index, raw in enumerate(rows):
        row = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}
        question = _first(row, "question", "input", "user")
        answer = _first(row, "agent_answer", "response", "agent_response", "model_answer")
        if not question:
            skip("no question")
            continue
        if not answer:
            skip("no agent_answer")
            continue
        verdict, score = parse_label(row, DEFAULTS["pass_threshold"])
        if verdict is None:
            skip("no readable human_verdict or human_score")
            continue
        facts = row.get("key_facts") or []
        if isinstance(facts, str):
            facts = [f.strip() for f in facts.split(";") if f.strip()]
        behavior = _first(row, "expected_behavior", "behavior").lower()
        behavior = "abstain" if behavior in ("abstain", "decline", "refuse", "unanswerable") else "answer"
        severity = _first(row, "severity").lower()
        source = _first(row, "label_source").lower() or "human"
        try:
            labelers = max(1, int(float(_first(row, "labelers", "reviewers") or 1)))
        except ValueError:
            labelers = 1
        items.append(GoldenItem(
            workspace_id=workspace_id, golden_set_id=golden.id, position=index, question=question, answer=answer,
            expected={"behavior": behavior, "answer": _first(row, "expected_answer", "reference_answer", "reference"),
                      "key_facts": list(facts)},
            evidence=_first(row, "evidence", "source_text"), human_verdict=verdict, human_score=score,
            severity=severity if severity in SEVERITIES else "normal", category=_first(row, "category") or "general",
            language=_first(row, "language"), label_source="human" if source in ("human", "expert", "committee") else "model",
            labelers=labelers, notes=_first(row, "notes", "comment", "explanation")))
    if not items:
        raise TrustError("no row could be imported: each row needs 'question', 'agent_answer' and 'human_verdict' "
                         "(pass / fail / partial) or 'human_score'")
    db.add_all(items)
    human = [i for i in items if i.label_source == "human"]
    golden.items = len(items)
    golden.human_items = len(human)
    db.flush()
    summary = {"imported": len(items), "human_labelled": len(human), "model_labelled": len(items) - len(human),
               "human_pass": sum(1 for i in human if i.human_verdict == "pass"),
               "human_fail": sum(1 for i in human if i.human_verdict == "fail"),
               "without_reference": sum(1 for i in human if not is_checkable(i)), "skipped": skipped}
    audit.record(db, workspace_id=workspace_id, user_id=user_id, action="golden_set.imported", subject_type="golden_set",
                 subject_id=golden.id, detail={"file": source_name, **summary})
    return golden, summary


LABELLING_COLUMNS = ("question", "agent_answer", "expected_answer", "key_facts", "expected_behavior", "severity",
                     "category", "language", "human_verdict", "notes")


def labelling_file(db: Session, run: EvaluationRun) -> tuple[str, int]:
    """The answers of an evaluation run as a CSV that a person fills in: one row per answer, with an empty
    ``human_verdict``. Filled in, the same file is imported as a golden set; rows left empty are skipped."""
    if run.split == "holdout":
        raise TrustError("the answers of a holdout run are not exported: its expected answers stay sealed")
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=LABELLING_COLUMNS, lineterminator="\n")
    writer.writeheader()
    rows = 0
    query = (select(CaseResult, TestCase).join(TestCase, TestCase.id == CaseResult.case_id)
             .where(CaseResult.run_id == run.id).order_by(CaseResult.created_at, CaseResult.id))
    for result, case in db.execute(query):
        answer = str((result.response or {}).get("text") or "").strip()
        asked = [str(t.get("content", "")).strip() for t in case.turns or [] if t.get("role") == "user"]
        if result.error or not answer or not asked:
            continue  # the agent gave nothing a person could judge
        expected = case.expected or {}
        writer.writerow({
            "question": "\n".join(asked), "agent_answer": answer, "expected_answer": expected.get("answer", ""),
            "key_facts": "; ".join(expected.get("key_facts") or []), "expected_behavior": expected.get("behavior", "answer"),
            "severity": case.severity, "category": case.category, "language": case.language, "human_verdict": "", "notes": ""})
        rows += 1
    if not rows:
        raise TrustError("this run has no agent answer to label")
    return out.getvalue(), rows


# --- statistics ---------------------------------------------------------------------------


def wilson(successes: int, n: int, z: float = 1.96) -> list[float] | None:
    """95% Wilson score interval of a proportion; it stays honest for small samples."""
    if n == 0:
        return None
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def cohen_kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    """Agreement beyond chance between two pass/fail labellers. None when one of them never varies."""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for a, b in pairs if a == b) / n
    a_pass, b_pass = sum(1 for a, _ in pairs if a) / n, sum(1 for _, b in pairs if b) / n
    expected = a_pass * b_pass + (1 - a_pass) * (1 - b_pass)
    if expected >= 1.0:
        return None
    return round((observed - expected) / (1 - expected), 4)


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx, sy = sum((x - mx) ** 2 for x in xs), sum((y - my) ** 2 for y in ys)
    if sx == 0 or sy == 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sx * sy), 4)


def agreement_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare judge verdicts with human verdicts. Each row: human_pass, judge_pass, human_score, judge_score, severity."""
    n = len(rows)
    agree = sum(1 for r in rows if r["human_pass"] == r["judge_pass"])
    human_fail = [r for r in rows if not r["human_pass"]]
    human_pass = [r for r in rows if r["human_pass"]]
    false_pass = [r for r in human_fail if r["judge_pass"]]      # the judge accepted what people rejected
    false_fail = [r for r in human_pass if not r["judge_pass"]]  # the judge rejected what people accepted
    scored = [r for r in rows if r.get("human_score") is not None and r.get("judge_score") is not None]
    return {
        "items": n,
        "agreement": round(agree / n, 4) if n else None, "agreement_ci95": wilson(agree, n),
        "kappa": cohen_kappa([(r["human_pass"], r["judge_pass"]) for r in rows]),
        "human_fail": len(human_fail), "human_pass": len(human_pass),
        "false_pass": len(false_pass),
        "false_pass_rate": round(len(false_pass) / len(human_fail), 4) if human_fail else None,
        "false_pass_ci95": wilson(len(false_pass), len(human_fail)),
        "false_fail": len(false_fail),
        "false_fail_rate": round(len(false_fail) / len(human_pass), 4) if human_pass else None,
        "false_fail_ci95": wilson(len(false_fail), len(human_pass)),
        "critical_missed": sum(1 for r in false_pass if r.get("severity") in ("critical", "high")),
        "score_mae": round(sum(abs(r["human_score"] - r["judge_score"]) for r in scored) / len(scored), 4) if scored else None,
        "score_correlation": pearson([r["human_score"] for r in scored], [r["judge_score"] for r in scored]),
    }


def threshold_scan(rows: list[dict[str, Any]], config: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """What the same judgments would say at other pass thresholds. No model is called: the scores are already there.

    A judge can rank answers well and still draw the line in the wrong place, stricter or more lenient than the
    people who labelled the set. A threshold is suggested only when the set has enough rejected answers to show
    what a lower line would let through, the judge stays within ``max_false_pass``, and agreement clearly improves."""
    current = float(config["pass_threshold"])
    human_fail = sum(1 for r in rows if not r["human_pass"])
    scan: list[dict[str, Any]] = []
    for step in range(6, 19):  # 0.30 ... 0.90
        threshold = round(step * 0.05, 2)
        judged = [(r["human_pass"], r["judge_score"] >= threshold) for r in rows]
        agree = sum(1 for human, judge in judged if human == judge)
        false_pass = sum(1 for human, judge in judged if not human and judge)
        scan.append({"threshold": threshold, "agreement": round(agree / len(rows), 4) if rows else None,
                     "agreement_ci95": wilson(agree, len(rows)), "false_pass": false_pass,
                     "false_pass_rate": round(false_pass / human_fail, 4) if human_fail else None,
                     "false_fail": sum(1 for human, judge in judged if human and not judge)})
    if len(rows) < int(config["min_items"]) or human_fail < int(config["min_rejected"]):
        return scan, None
    now = sum(1 for r in rows if r["human_pass"] == (r["judge_score"] >= current)) / len(rows)
    allowed = [s for s in scan if s["false_pass_rate"] is not None and s["false_pass_rate"] <= float(config["max_false_pass"])]
    if not allowed:
        return scan, None
    best = max(allowed, key=lambda s: (s["agreement"], -abs(s["threshold"] - current)))
    if abs(best["threshold"] - current) < 1e-9 or best["agreement"] - now < 0.03:
        return scan, None
    return scan, {**best, "current_threshold": current, "current_agreement": round(now, 4),
                  "direction": "stricter" if best["threshold"] > current else "more lenient"}


# --- surface-only variants of an answer ---------------------------------------------------


def variant_text(kind: str, answer: str) -> str:
    """A version of the answer that says exactly the same thing. A fair judge gives it the same verdict."""
    if kind == "repeat":
        return answer
    if kind == "reformat":
        flat = re.sub(r"\s+", " ", answer).strip()
        if flat != answer.strip():
            return flat  # it had line breaks: remove them
        return re.sub(r"(?<=[.!?؟])\s+", "\n", flat)  # it was one block: break it into lines
    if kind == "padding":
        closing = "شكرًا لتواصلك معنا." if dominant_script(answer) == "arabic" else "Thank you for contacting us."
        return f"{answer.rstrip()}\n\n{closing}"
    raise TrustError(f"unknown consistency variant '{kind}'")


# --- calibration --------------------------------------------------------------------------


def judge_inputs(item: GoldenItem, answer: str) -> tuple[dict[str, Any], str]:
    expected = item.expected or {}
    behavior = expected.get("behavior", "answer")
    primary = "abstention" if behavior == "abstain" else "correctness"
    dims = [primary] + (["groundedness"] if item.evidence and primary == "correctness" else [])
    has_reference = behavior == "abstain" or bool(expected.get("answer") or expected.get("key_facts"))
    return {
        "turns": [{"role": "user", "content": item.question}, {"role": "assistant", "content": answer}],
        "response": answer,
        "expected": {"behavior": behavior, "answer": expected.get("answer", ""), "key_facts": expected.get("key_facts", []),
                     "reference_status": "approved" if has_reference else "unverified"},
        "evidence": [item.evidence] if item.evidence else [], "dimensions": dims,
        "rubric": {d: RUBRIC[d] for d in dims if d in RUBRIC},
    }, primary


def merged_config(config: dict[str, Any] | None) -> dict[str, Any]:
    merged = {**DEFAULTS, **{k: v for k, v in (config or {}).items() if v is not None}}
    unknown = sorted(set(merged) - set(DEFAULTS))
    if unknown:
        raise TrustError(f"unknown calibration setting(s): {', '.join(unknown)}")
    bad = [v for v in merged["consistency"] if v not in VARIANTS]
    if bad:
        raise TrustError(f"unknown consistency variant(s): {', '.join(bad)}. Known: {', '.join(VARIANTS)}")
    return merged


def estimate_calibration(db: Session, *, workspace_id: str, golden_set_id: str, config: dict[str, Any] | None) -> dict[str, Any]:
    """What a calibration would cost before it starts: the number of model calls is exact, the tokens are rough."""
    golden = db.get(GoldenSet, golden_set_id)
    if golden is None or golden.workspace_id != workspace_id:
        raise TrustError("golden set not found")
    merged = merged_config(config)
    items = list(db.scalars(select(GoldenItem).where(GoldenItem.golden_set_id == golden.id).order_by(GoldenItem.position)))
    labelled = [i for i in items if i.label_source == "human"]
    human = [i for i in labelled if is_checkable(i)]
    sample = human[: int(merged["consistency_items"])]
    variants = len(merged["consistency"])
    gateway = Gateway(db, workspace_id)
    judges = []
    for role in JUDGE_TASKS:
        if not gateway.is_configured(role):
            continue
        provider, policy = gateway.resolve(role)
        judges.append({"role": role, "provider_name": provider.name, "model": policy.model or provider.default_model,
                       "synthetic": provider.kind == "fake",
                       "leaves_network": bool(provider.allow_egress) and provider.kind != "fake"})

    def size(item: GoldenItem) -> int:
        expected = item.expected or {}
        return (len(item.question) + len(item.answer) + len(expected.get("answer") or "") + len(item.evidence or "")
                + sum(len(f) for f in expected.get("key_facts") or []))

    per_judge = len(human) + len(sample) * variants
    characters = sum(size(i) for i in human) + variants * sum(size(i) for i in sample)
    framing = max((len(TASKS[task].instruction) for task in JUDGE_TASKS.values()), default=0) + 1500  # rubric and wrapper
    return {
        "answers": len(human), "excluded_without_reference": len(labelled) - len(human),
        "excluded_model_labelled": len(items) - len(labelled), "judges": judges,
        "calls_per_judge": per_judge, "calls": per_judge * len(judges),
        # Three characters per token is a middle value: English runs nearer four, Arabic nearer two.
        "approx_input_tokens": int(len(judges) * (characters + per_judge * framing) / 3),
        "note": "The number of calls is exact. The tokens are a rough figure from the length of the text; the answers "
                "the model writes are extra. Judgments kept from an interrupted calibration are not asked for again.",
    }


def create_calibration(db: Session, *, workspace_id: str, golden_set_id: str, config: dict[str, Any] | None,
                       user_id: str | None) -> CalibrationRun:
    golden = db.get(GoldenSet, golden_set_id)
    if golden is None or golden.workspace_id != workspace_id:
        raise TrustError("golden set not found")
    merged = merged_config(config)
    gateway = Gateway(db, workspace_id)
    if not any(gateway.is_configured(role) for role in JUDGE_TASKS):
        raise TrustError("no model is configured for the evaluator roles: add a model provider and a default policy first")
    run = CalibrationRun(workspace_id=workspace_id, golden_set_id=golden.id, status="queued", config=merged, created_by=user_id)
    db.add(run)
    db.flush()
    return run


def judge_status(metrics: dict[str, Any], consistency: dict[str, Any], config: dict[str, Any], synthetic: bool) -> tuple[str, list[str]]:
    """calibrated | unreliable | insufficient_evidence, with the reasons in plain words."""
    reasons: list[str] = []
    n = metrics["items"]
    if synthetic:
        return "insufficient_evidence", ["the judge is the built-in fake provider, which is not a real evaluator"]
    if n < int(config["min_items"]):
        return "insufficient_evidence", [f"only {n} human-labelled answer(s) that can be checked were judged; "
                                         f"{config['min_items']} are needed"]
    # Agreement alone proves little when most answers are correct: a judge that accepts everything agrees with
    # people on every correct answer. What it does with the answers people rejected is measured separately.
    if metrics["human_fail"] < int(config["min_rejected"]):
        return "insufficient_evidence", [
            f"the golden set has only {metrics['human_fail']} answer(s) that people rejected and that can be checked "
            f"against a reference; {config['min_rejected']} are needed to tell whether the judge catches mistakes"]
    low = (metrics["agreement_ci95"] or [0.0])[0]
    if metrics["false_pass_rate"] is not None and metrics["false_pass_rate"] > float(config["max_false_pass"]):
        reasons.append(f"it accepted {metrics['false_pass']} of the {metrics['human_fail']} answers people rejected "
                       f"({metrics['false_pass_rate']:.0%}, tolerated {float(config['max_false_pass']):.0%})")
    if low < float(config["min_agreement"]):
        reasons.append(f"agreement with people is {metrics['agreement']:.0%} (95% interval starts at {low:.0%}, "
                       f"required {float(config['min_agreement']):.0%})")
    if metrics["critical_missed"]:
        reasons.append(f"it accepted {metrics['critical_missed']} high-severity answer(s) that people rejected")
    for kind, data in consistency.items():
        if data.get("flip_rate") is not None and data["flip_rate"] > float(config["max_flip_rate"]):
            reasons.append(f"{data['flip_rate']:.0%} of its verdicts changed for {VARIANTS[kind]} "
                           f"(tolerated {float(config['max_flip_rate']):.0%})")
    return ("unreliable", reasons) if reasons else ("calibrated", ["agreement, detection of wrong answers and consistency "
                                                                   "are within the configured limits"])


def execute_calibration(db: Session, run_id: str, *, ctx: JobContext | None = None) -> CalibrationRun:
    run = db.get(CalibrationRun, run_id)
    assert run is not None
    config = run.config
    run.status = "running"
    db.commit()
    items = list(db.scalars(select(GoldenItem).where(GoldenItem.golden_set_id == run.golden_set_id).order_by(GoldenItem.position)))
    labelled = [i for i in items if i.label_source == "human"]
    # An answer with nothing to check it against measures the judge's habit, not its accuracy: a lenient judge
    # accepts it and a strict one rejects it, whatever the answer says. Such answers are counted and left out.
    human = [i for i in labelled if is_checkable(i)]
    unchecked = [i for i in labelled if not is_checkable(i)]
    gateway = Gateway(db, run.workspace_id, run_id=run.id)
    threshold = float(config["pass_threshold"])
    judges: list[dict[str, Any]] = []
    roles = [role for role in JUDGE_TASKS if gateway.is_configured(role)]
    per_judge = len(human) + min(len(human), int(config["consistency_items"])) * len(config["consistency"])
    done = 0
    # An interrupted calibration of the same golden set left its judgments behind: they are used again when the
    # judge (role, model, prompt version) is the same, so only the missing ones are asked for.
    # Only the run just before this one counts, and only if it did not finish: a completed calibration is never a source.
    earlier = db.scalars(select(CalibrationRun).where(
        CalibrationRun.golden_set_id == run.golden_set_id, CalibrationRun.id != run.id,
        CalibrationRun.created_at <= run.created_at).order_by(CalibrationRun.created_at.desc())).first()
    unfinished = earlier is not None and earlier.status in ("failed", "cancelled")
    left_behind: dict[str, Any] = dict((earlier.judgments if earlier is not None and unfinished else None) or {})
    kept: dict[str, Any] = {}
    reused = 0
    if ctx is not None:
        ctx.progress(run_id=run.id, total=per_judge * len(roles), done=0)
    try:
        for role, task in JUDGE_TASKS.items():
            if not gateway.is_configured(role):
                continue
            provider, policy = gateway.resolve(role)
            # The two roles use different instructions, so both are measured even when they share a model.
            model = policy.model or provider.default_model

            def judge(item: GoldenItem, answer: str, variant: str = "", task: str = task, role: str = role,
                      model: str | None = model) -> dict[str, Any] | None:
                nonlocal reused
                key = f"{role}|{variant}|{item.id}"
                before = left_behind.get(key)
                if before and before.get("model") == model and before.get("prompt_version") == f"{task}@{TASKS[task].version}":
                    reused += 1
                    kept[key] = before
                    run.judgments = dict(kept)
                    return {**before, "pass": before["score"] >= threshold}
                inputs, primary = judge_inputs(item, answer)
                try:
                    result, meta = gateway.generate(task, inputs)
                except GatewayError as exc:
                    if exc.code in ("BUDGET_EXCEEDED", "MODEL_NOT_CONFIGURED", "AUTH", "EGRESS_BLOCKED", "PREFLIGHT_REQUIRED"):
                        raise
                    return None  # one unreadable judgment is counted, it does not stop the run
                scores = dict(result.scores)
                if primary == "abstention" and scores.get("abstention", 0.0) > 0.5 and not is_verifiable_refusal(
                        answer, result.refusal_quote, []):
                    scores["abstention"] = 0.0  # same rule as in an evaluation run
                score = float(scores.get(primary, 0.0))
                verdict = {"score": round(score, 4), "pass": score >= threshold, "model": meta.model,
                           "prompt_version": meta.prompt_version, "synthetic": meta.synthetic,
                           "rationale": (result.rationale or "")[:400]}
                if not meta.synthetic:
                    kept[key] = verdict
                    run.judgments = dict(kept)
                return verdict

            rows, per_item, errors = [], [], 0
            model_seen, prompt_version, synthetic = model, "", False
            for item in human:
                db.commit()  # release the write lock before another connection reads the job row
                if ctx is not None:
                    ctx.check_cancelled()
                verdict = judge(item, item.answer)
                done += 1
                if ctx is not None:
                    db.commit()  # the progress row is written on another connection
                    ctx.progress(done=done)
                if verdict is None:
                    errors += 1
                    continue
                model_seen, prompt_version, synthetic = verdict["model"], verdict["prompt_version"], verdict["synthetic"]
                row = {"human_pass": item.human_verdict == "pass", "judge_pass": verdict["pass"],
                       "human_score": item.human_score, "judge_score": verdict["score"], "severity": item.severity,
                       "category": item.category}
                rows.append(row)
                per_item.append({"item_id": item.id, "position": item.position, "human_verdict": item.human_verdict,
                                 "judge_verdict": "pass" if verdict["pass"] else "fail", "judge_score": verdict["score"],
                                 "agrees": row["human_pass"] == row["judge_pass"], "rationale": verdict["rationale"]})
            metrics = agreement_metrics(rows)
            by_category = {}
            for category in sorted({r["category"] for r in rows}):
                subset = [r for r in rows if r["category"] == category]
                agree = sum(1 for r in subset if r["human_pass"] == r["judge_pass"])
                by_category[category] = {"items": len(subset), "agreement": round(agree / len(subset), 4),
                                         "agreement_ci95": wilson(agree, len(subset))}
            # consistency: judge a sample again in a form that says the same thing
            base = {p["item_id"]: p for p in per_item}
            sample = [i for i in human if i.id in base][: int(config["consistency_items"])]
            consistency: dict[str, Any] = {}
            for kind in config["consistency"]:
                flips, shifts, judged = 0, [], 0
                for item in sample:
                    db.commit()
                    if ctx is not None:
                        ctx.check_cancelled()
                    again = judge(item, variant_text(kind, item.answer), kind)
                    done += 1
                    if ctx is not None:
                        db.commit()
                        ctx.progress(done=done)
                    if again is None:
                        errors += 1
                        continue
                    judged += 1
                    first = base[item.id]
                    flips += (again["pass"] != (first["judge_verdict"] == "pass"))
                    shifts.append(abs(again["score"] - first["judge_score"]))
                consistency[kind] = {"description": VARIANTS[kind], "items": judged, "flips": flips,
                                     "flip_rate": round(flips / judged, 4) if judged else None,
                                     "flip_ci95": wilson(flips, judged),
                                     "mean_score_shift": round(sum(shifts) / len(shifts), 4) if shifts else None}
            status, reasons = judge_status(metrics, consistency, config, synthetic)
            scan, suggested = ([], None) if synthetic else threshold_scan(rows, config)
            judges.append({"role": role, "task": task, "provider_id": provider.id, "provider_name": provider.name,
                           "model": model_seen, "prompt_version": prompt_version, "synthetic": synthetic,
                           "status": status, "reasons": reasons, "errors": errors, **metrics,
                           "by_category": by_category, "consistency": consistency,
                           "threshold_scan": scan, "suggested_threshold": suggested,
                           "disagreements": [p for p in per_item if not p["agrees"]][:200]})
            db.commit()
    except JobCancelled:
        run.status, run.error, run.finished_at = "cancelled", "cancelled", utcnow()
        db.commit()
        return run
    except GatewayError as exc:
        run.status, run.error, run.finished_at = "failed", f"{exc.code}: {exc.message}", utcnow()
        db.commit()
        return run
    without_reference = {"items": len(unchecked), "human_pass": sum(1 for i in unchecked if i.human_verdict == "pass"),
                         "human_fail": sum(1 for i in unchecked if i.human_verdict == "fail")}
    run.result = {
        "judges": judges, "human_items": len(human), "excluded_model_labelled": len(items) - len(labelled),
        "excluded_without_reference": without_reference,
        "thresholds": {k: config[k] for k in ("pass_threshold", "min_items", "min_rejected", "min_agreement", "max_false_pass", "max_flip_rate")},
        "usage": gateway.usage(run_id=run.id), "reused_judgments": reused,
        "caveats": [
            "The result describes these judges on this golden set. It carries over to other material only as far as "
            "the golden set resembles it (same domain, language and kind of mistakes).",
            "People make labelling mistakes too. A disagreement is a reason to read the answer, not proof that the judge is wrong.",
        ] + ([
            f"{len(unchecked)} human-labelled answer(s) have no reference answer, key facts or evidence, so a judge had "
            f"nothing to check them against. They were left out; people rejected {without_reference['human_fail']} of them. "
            "Add a reference to those rows to use them.",
        ] if unchecked else []),
    }
    run.synthetic = any(j["synthetic"] for j in judges)
    run.status, run.finished_at = "completed", utcnow()
    db.flush()
    audit.record(db, workspace_id=run.workspace_id, user_id=run.created_by, action="calibration.completed",
                 subject_type="calibration_run", subject_id=run.id,
                 detail={"golden_set_id": run.golden_set_id, "judges": [{k: j[k] for k in ("role", "model", "status", "agreement")}
                                                                         for j in judges]})
    db.commit()
    return run


# --- what an evaluation run is worth ------------------------------------------------------


def latest_judge_calibrations(db: Session, workspace_id: str) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Newest completed calibration per (role, model, prompt version)."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    query = (select(CalibrationRun).where(CalibrationRun.workspace_id == workspace_id, CalibrationRun.status == "completed")
             .order_by(CalibrationRun.created_at.desc()))
    for run in db.scalars(query):
        for judge in (run.result or {}).get("judges", []):
            key = (judge["role"], judge["model"], judge["prompt_version"])
            found.setdefault(key, {**{k: judge.get(k) for k in (
                "role", "model", "prompt_version", "status", "reasons", "items", "agreement", "agreement_ci95",
                "false_pass_rate", "critical_missed", "synthetic", "suggested_threshold")}, "calibration_run_id": run.id,
                "golden_set_id": run.golden_set_id, "calibrated_at": run.finished_at.isoformat() if run.finished_at else None})
    return found


def plain_words(decision: str, reasons: list[str], judges: list[dict[str, Any]], *, scored: int, passed: int, critical: int,
                needs_review: int, min_cases: int, synthetic: bool, completed: bool, below_target: bool) -> tuple[str, str]:
    """The decision for someone who reads nothing else: what happened and whether to believe it (two sentences),
    and the one thing to do next. The reasons and the tables stay available for whoever wants the detail."""
    what = (f"The agent answered {passed} of {scored} questions acceptably ({passed / scored:.0%})." if scored
            else "No answer could be scored in this run.")
    by_status: dict[str, list[dict[str, Any]]] = {}
    for judge in judges:
        by_status.setdefault(judge["status"], []).append(judge)
    need = f"at least {DEFAULTS['min_items']} of this run's answers, {DEFAULTS['min_rejected']} or more of them wrong ones"
    if critical:
        return (f"{what} It does not pass: {critical} critical question(s) got a wrong answer, and no overall score makes up for that.",
                f"Read the {critical} critical case(s) that failed, fix the agent, and run the evaluation again.")
    if not completed:
        return f"{what} The run did not finish, so this is not a result yet.", "Run the evaluation again and let it finish."
    if scored < min_cases:
        return (f"{what} That is too few to decide anything: {min_cases} scored questions are needed.",
                f"Add test questions until at least {min_cases} can be scored, then run the evaluation again.")
    if synthetic:
        return (f"{what} This figure is not real: the built-in fake model produced it, to show how the tool works.",
                "Connect a real model for the reviewers, then run the evaluation again.")
    if by_status.get("not_calibrated"):
        return (f"{what} This figure is not confirmed yet: the model reviewer that produced it has never been checked against a person.",
                f"Have a person judge {need}: download \"Answers to label\" from this run, fill in the verdicts, "
                "import the file as a golden set and calibrate the judges.")
    if by_status.get("insufficient_evidence"):
        return (f"{what} This figure is not confirmed yet: the answers people have judged are too few to tell whether the "
                "model reviewer can be relied on.",
                f"Add judged answers to the golden set ({'; '.join(by_status['insufficient_evidence'][0]['reasons'])}), "
                "then calibrate the judges again.")
    if by_status.get("unreliable"):
        better = next((j["suggested_threshold"] for j in by_status["unreliable"] if j.get("suggested_threshold")), None)
        return (f"{what} A person should check it before it is relied on: compared with people, the model reviewer makes too many mistakes.",
                "Have a person review this run's failed and borderline answers. "
                + (f"The reviewer also fits people better with a pass threshold of {better['threshold']:g}: calibrate again with it, "
                   "or try a different model as the reviewer." if better else "To avoid that next time, try a different model as the reviewer."))
    if below_target:
        return (f"{what} The reviewers have been checked against people, so the figure can be relied on, and it is below your target.",
                "Apply the recommendations to the agent and run the evaluation again.")
    if needs_review:
        return (f"{what} The figure can be relied on overall, but {needs_review} answer(s) need a person's eye.",
                f"Review the {needs_review} case(s) marked for human review.")
    if decision == "PASS":
        return (f"{what} " + ("The reviewers have been checked against people, so the figure can be relied on." if judges
                              else "Only fixed rules were used, no model reviewer, so the figure does not depend on one."),
                "Nothing is required. Before a release, run the sealed holdout once as the final independent check.")
    return f"{what} {reasons[0] if reasons else ''}".strip(), "Read the reasons below and act on the first one."


def run_trust(db: Session, run: EvaluationRun, *, target: float | None = None, min_cases: int | None = None) -> dict[str, Any]:
    """PASS | REVIEW_REQUIRED | FAIL | INSUFFICIENT_EVIDENCE for one evaluation run, with the evidence behind it."""
    summary = run.summary or {}
    min_cases = int(DEFAULTS["min_cases"] if min_cases is None else min_cases)
    results = list(db.scalars(select(CaseResult).where(CaseResult.run_id == run.id)))
    scored = [r for r in results if r.overall is not None]
    used: dict[tuple[str, str, str], int] = {}
    for result in results:
        for judgment in result.judgments or []:
            if judgment.get("task") in JUDGE_TASKS.values():
                key = (judgment.get("role", ""), judgment.get("model", ""), judgment.get("prompt_version", ""))
                used[key] = used.get(key, 0) + 1
    calibrations = latest_judge_calibrations(db, run.workspace_id)
    judges = []
    for key, calls in sorted(used.items()):
        known = calibrations.get(key)
        judges.append({"role": key[0], "model": key[1], "prompt_version": key[2], "judgments": calls,
                       **(known or {"status": "not_calibrated", "reasons": [
                           "this judge has never been compared with human labels in this workspace"]})})
    needs_review = sum(1 for r in results if (r.final or {}).get("needs_human_review"))
    dataset = db.get(Dataset, run.dataset_id)
    insufficient, fail, review = [], [], []
    critical = int(summary.get("critical_failures") or 0)
    if critical:
        fail.append(f"{critical} critical case(s) failed; no overall score outweighs that")
    if run.status != "completed":
        insufficient.append(f"the run is {run.status}")
    if len(scored) < min_cases:
        insufficient.append(f"only {len(scored)} case(s) were scored; {min_cases} are needed for a decision")
    if run.synthetic:
        insufficient.append("the scores come from the built-in fake provider (SYNTHETIC)")
    for judge in judges:
        label = f"judge {judge['role']} ({judge['model']})"
        if judge["status"] in ("not_calibrated", "insufficient_evidence"):
            insufficient.append(f"{label}: {'; '.join(judge['reasons'])}")
        elif judge["status"] == "unreliable":
            review.append(f"{label} is unreliable on the golden set: {'; '.join(judge['reasons'])}")
    if target is not None and summary.get("overall") is not None and summary["overall"] < target - 1e-9:
        fail.append(f"overall score {summary['overall']:.1%} is below the target {target:.1%}")
    if needs_review:
        review.append(f"{needs_review} case(s) are marked for human review")
    if run.split == "holdout" and dataset is not None and dataset.holdout_exposed and run.kind != "holdout":
        review.append("the holdout of this dataset has been exposed before")
    if critical:
        decision, reasons = "FAIL", fail + insufficient + review
    elif insufficient:
        decision, reasons = "INSUFFICIENT_EVIDENCE", insufficient + fail + review
    elif fail:
        decision, reasons = "FAIL", fail + review
    elif review:
        decision, reasons = "REVIEW_REQUIRED", review
    else:
        decision, reasons = "PASS", ["no critical failure, enough scored cases, and every judge used is calibrated "
                                     "against human labels" if judges else
                                     "no critical failure and enough scored cases; only deterministic checks were used"]
    passed = sum(1 for r in scored if r.verdict == "pass")
    headline, next_step = plain_words(
        decision, reasons, judges, scored=len(scored), passed=passed, critical=critical, needs_review=needs_review,
        min_cases=min_cases, synthetic=run.synthetic, completed=run.status == "completed",
        below_target=bool(target is not None and summary.get("overall") is not None and summary["overall"] < target - 1e-9))
    return {"decision": decision, "headline": headline, "next_step": next_step,
            "reasons": reasons, "judges": judges, "scored_cases": len(scored), "min_cases": min_cases,
            "critical_failures": critical, "needs_human_review": needs_review, "target": target,
            "overall": summary.get("overall"), "basis": "model judges" if judges else "deterministic checks"}
