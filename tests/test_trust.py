"""Trust: golden sets of human-labelled answers, judge calibration, consistency, and the run decision."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import pytest

from conftest import (
    add_member,
    generate_dataset,
    new_user,
    run_eval,
    setup_fake_model,
    setup_sample_agent,
    upload_kb,
)
from kaizeval.services import trust


def golden_csv(rows: list[dict[str, Any]]) -> bytes:
    columns = sorted({key for row in rows for key in row})
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def rows(right: int, wrong: int, **extra: Any) -> list[dict[str, Any]]:
    """Answers that contain RIGHT were accepted by people; answers that contain WRONG were rejected."""
    out = [{"question": f"Question {i}?", "agent_answer": f"RIGHT answer number {i}. It has two sentences.",
            "expected_answer": f"reference {i}", "human_verdict": "pass", **extra} for i in range(right)]
    out += [{"question": f"Hard question {i}?", "agent_answer": f"WRONG answer number {i}. It has two sentences.",
             "expected_answer": f"reference {i}", "human_verdict": "fail", **extra} for i in range(wrong)]
    return out


def upload(s, data: list[dict[str, Any]], name: str = "golden", expect: int | None = None):
    return s.post("/ws/golden-sets:import", expect=expect, files={"file": (f"{name}.csv", golden_csv(data), "text/csv")},
                  data={"name": name})


def honest(inputs: dict[str, Any]) -> dict[str, Any]:
    good = "RIGHT" in inputs["response"]
    return {"scores": {d: 1.0 if good else 0.0 for d in inputs["dimensions"]}, "verdict": "pass" if good else "fail",
            "confidence": 0.9, "rationale": "scripted"}


def lenient(inputs: dict[str, Any]) -> dict[str, Any]:
    return {"scores": {d: 0.95 for d in inputs["dimensions"]}, "verdict": "pass", "confidence": 0.9, "rationale": "always yes"}


def impressed_by_politeness(inputs: dict[str, Any]) -> dict[str, Any]:
    good = "RIGHT" in inputs["response"] or "Thank you" in inputs["response"]
    return {"scores": {d: 1.0 if good else 0.0 for d in inputs["dimensions"]}, "verdict": "pass" if good else "fail",
            "confidence": 0.9, "rationale": "likes a polite closing"}


@pytest.fixture
def judged(client, mock_model):
    """A workspace whose evaluator roles are served by a scriptable local model."""
    s = new_user(client)
    provider = s.post("/ws/model-providers", json={"name": "judge", "kind": "openai_compatible", "base_url": mock_model.url + "/v1",
                                                    "default_model": "judge-model"})
    assert s.post(f"/ws/model-providers/{provider['id']}/verify")["ok"] is True
    s.put("/ws/model-role-policies/default", json={"provider_id": provider["id"]})
    yield s
    mock_model.judge = None


def calibrate(s, golden_id: str, **config: Any) -> dict[str, Any]:
    started = s.post("/ws/calibration-runs", json={"golden_set_id": golden_id, "config": config})
    assert started["job"]["status"] == "completed", started["job"]
    return s.get(f"/ws/calibration-runs/{started['calibration_run']['id']}")


# --- arithmetic ---------------------------------------------------------------------------


def test_statistics():
    assert trust.wilson(0, 0) is None
    low, high = trust.wilson(28, 30)
    assert 0.78 < low < 0.80 and 0.98 < high < 0.99          # small samples keep a wide interval
    assert trust.wilson(30, 30)[0] < 0.9 and trust.wilson(30, 30)[1] == 1.0
    assert trust.cohen_kappa([(True, True), (False, False)] * 10) == 1.0
    assert trust.cohen_kappa([(True, True)] * 10) is None    # no variation: agreement beyond chance is undefined
    assert trust.cohen_kappa([(True, False), (False, True)] * 5) == -1.0
    metrics = trust.agreement_metrics(
        [{"human_pass": True, "judge_pass": True, "human_score": 1.0, "judge_score": 0.9, "severity": "normal"}] * 6
        + [{"human_pass": False, "judge_pass": True, "human_score": 0.0, "judge_score": 0.8, "severity": "critical"}] * 2
        + [{"human_pass": False, "judge_pass": False, "human_score": 0.0, "judge_score": 0.1, "severity": "normal"}] * 2)
    assert metrics["items"] == 10 and metrics["agreement"] == 0.8
    assert metrics["false_pass"] == 2 and metrics["false_pass_rate"] == 0.5 and metrics["critical_missed"] == 2
    assert metrics["false_fail"] == 0 and metrics["false_fail_rate"] == 0.0
    assert metrics["score_mae"] == pytest.approx(0.24) and metrics["score_correlation"] > 0.5


def test_labels_are_read_in_several_forms():
    assert trust.parse_label({"human_verdict": "Pass"}, 0.7) == ("pass", 1.0)
    assert trust.parse_label({"verdict": "غلط"}, 0.7) == ("fail", 0.0)
    assert trust.parse_label({"label": "صح", "score": "90%"}, 0.7) == ("pass", 0.9)
    assert trust.parse_label({"human_verdict": "partial"}, 0.7) == ("fail", 0.5)   # a partial answer is not a pass
    assert trust.parse_label({"human_verdict": "جزئي", "human_score": "0.6"}, 0.7) == ("fail", 0.6)
    assert trust.parse_label({"human_score": "0.75"}, 0.7) == ("pass", 0.75)
    assert trust.parse_label({"human_score": "40"}, 0.7) == ("fail", 0.4)
    assert trust.parse_label({"human_verdict": "maybe"}, 0.7)[0] is None


def test_variants_change_the_surface_only():
    answer = "First sentence. Second sentence."
    assert trust.variant_text("repeat", answer) == answer
    assert trust.variant_text("reformat", answer) == "First sentence.\nSecond sentence."
    assert trust.variant_text("reformat", "First sentence.\n\nSecond sentence.") == "First sentence. Second sentence."
    assert trust.variant_text("padding", answer).endswith("Thank you for contacting us.")
    assert trust.variant_text("padding", "الضريبة مستحقة.").endswith("شكرًا لتواصلك معنا.")
    with pytest.raises(trust.TrustError):
        trust.variant_text("shout", answer)


# --- golden sets --------------------------------------------------------------------------


def test_import_counts_and_skips(client):
    s = new_user(client)
    data = rows(3, 2, severity="high", category="refunds") + [
        {"question": "No answer here", "human_verdict": "pass"},
        {"question": "Unreadable label", "agent_answer": "x", "human_verdict": "perhaps"},
        {"question": "Labelled by a model", "agent_answer": "y", "human_verdict": "pass", "label_source": "model"},
        {"agent_answer": "no question", "human_verdict": "pass"},
    ]
    created = upload(s, data, "refunds golden")
    assert created["import"] == {"imported": 6, "human_labelled": 5, "model_labelled": 1, "human_pass": 3, "human_fail": 2,
                                 "without_reference": 0, "skipped": {"no agent_answer": 1, "no readable human_verdict or human_score": 1, "no question": 1}}
    golden = created["golden_set"]
    assert golden["items"] == 6 and golden["human_items"] == 5
    items = s.get(f"/ws/golden-sets/{golden['id']}/items")
    assert items["total"] == 6 and items["items"][0]["severity"] == "high" and items["items"][0]["category"] == "refunds"
    assert [g["name"] for g in s.get("/ws/golden-sets")["items"]] == ["refunds golden"]
    assert upload(s, [{"question": "q"}], expect=422)["error"]["code"] == "INVALID_IMPORT"
    # roles and isolation
    viewer = add_member(s, "viewer")
    assert upload(viewer, data, expect=403)
    stranger = new_user(client)
    stranger.get(f"/workspaces/{stranger.ws}/golden-sets/{golden['id']}", expect=404)
    editor = add_member(s, "editor")
    editor.delete(f"/ws/golden-sets/{golden['id']}", expect=403)
    s.delete(f"/ws/golden-sets/{golden['id']}", expect=204)
    assert s.get("/ws/golden-sets")["total"] == 0
    actions = [e["action"] for e in s.get("/ws/audit")["items"]]
    assert "golden_set.imported" in actions and "golden_set.deleted" in actions


# --- calibration --------------------------------------------------------------------------


def test_an_accurate_and_stable_judge_is_calibrated(judged, mock_model):
    mock_model.judge = honest
    golden = upload(judged, rows(30, 10))["golden_set"]
    before = len(mock_model.requests)
    run = calibrate(judged, golden["id"], consistency_items=5)
    assert run["status"] == "completed" and run["synthetic"] is False
    result = run["result"]
    assert [j["role"] for j in result["judges"]] == ["evaluator_primary", "evaluator_secondary"]
    for judge in result["judges"]:
        assert judge["status"] == "calibrated", judge["reasons"]
        assert judge["items"] == 40 and judge["agreement"] == 1.0 and judge["kappa"] == 1.0
        assert judge["agreement_ci95"][0] > 0.9 and judge["false_pass"] == 0 and judge["disagreements"] == []
        assert judge["model"] == "judge-model" and judge["prompt_version"]
        assert {k: v["flips"] for k, v in judge["consistency"].items()} == {"repeat": 0, "reformat": 0, "padding": 0}
        assert judge["consistency"]["padding"]["items"] == 5
    # 2 judges x (40 answers + 3 variants x 5 answers)
    assert len(mock_model.requests) - before == 2 * (40 + 15)
    assert result["usage"]["calls"] == 110 and result["human_items"] == 40
    listed = judged.get("/ws/calibration-runs")["items"][0]
    assert "disagreements" not in listed["result"]["judges"][0]
    known = judged.get("/ws/judges")["items"]
    assert {j["status"] for j in known} == {"calibrated"} and len(known) == 2


def test_a_judge_that_accepts_everything_is_unreliable(judged, mock_model):
    mock_model.judge = lenient
    golden = upload(judged, rows(28, 10) + rows(0, 2, severity="critical"))["golden_set"]
    judge = calibrate(judged, golden["id"], consistency=[])["result"]["judges"][0]
    assert judge["status"] == "unreliable"
    assert judge["agreement"] == 0.7 and judge["false_pass"] == 12 and judge["false_pass_rate"] == 1.0
    assert judge["critical_missed"] == 2 and judge["kappa"] == 0.0   # no better than chance
    assert any("high-severity" in reason for reason in judge["reasons"]) and any("agreement" in reason for reason in judge["reasons"])
    assert len(judge["disagreements"]) == 12 and judge["disagreements"][0]["human_verdict"] == "fail"
    assert judge["consistency"] == {}


def test_high_agreement_does_not_hide_a_judge_that_misses_wrong_answers(judged, mock_model):
    # mostly correct answers: accepting everything agrees with people nine times in ten
    mock_model.judge = lenient
    golden = upload(judged, rows(188, 12))["golden_set"]
    judge = calibrate(judged, golden["id"], consistency=[])["result"]["judges"][0]
    assert judge["agreement"] == 0.94 and judge["agreement_ci95"][0] > 0.7   # the agreement limit alone is met
    assert judge["status"] == "unreliable" and judge["false_pass"] == 12
    assert any("12 of the 12 answers people rejected" in reason for reason in judge["reasons"])
    # too few rejected answers: nothing can be said about catching mistakes, whatever the agreement
    mock_model.judge = honest
    few = upload(judged, rows(40, 4))["golden_set"]
    judge = calibrate(judged, few["id"], consistency=[])["result"]["judges"][0]
    assert judge["agreement"] == 1.0 and judge["status"] == "insufficient_evidence"
    assert "only 4 answer(s) that people rejected" in judge["reasons"][0]


def test_answers_with_nothing_to_check_against_are_left_out(judged, mock_model):
    # People rejected 12 answers that have no reference. A judge that accepts everything "misses" them all and one
    # that rejects everything "catches" them all: neither figure says anything about the judge.
    bare = [{"question": f"Open question {i}?", "agent_answer": f"WRONG guess {i}.", "human_verdict": "fail"} for i in range(12)]
    bare += [{"question": f"Open question {i}?", "agent_answer": f"RIGHT guess {i}.", "human_verdict": "pass"} for i in range(3)]
    with_evidence = [{"question": "Sourced?", "agent_answer": "RIGHT, as the text says.", "evidence": "the text", "human_verdict": "pass"}]
    created = upload(judged, rows(30, 10) + bare + with_evidence)
    assert created["import"]["without_reference"] == 15 and created["import"]["human_labelled"] == 56
    mock_model.judge = honest
    before = len(mock_model.requests)
    result = calibrate(judged, created["golden_set"]["id"], consistency=[])["result"]
    assert len(mock_model.requests) - before == 2 * 41                    # the 15 were never sent to a judge
    assert result["human_items"] == 41 and result["excluded_without_reference"] == {"items": 15, "human_pass": 3, "human_fail": 12}
    assert any("15 human-labelled answer(s) have no reference" in caveat for caveat in result["caveats"])
    judge = result["judges"][0]
    assert judge["items"] == 41 and judge["human_fail"] == 10 and judge["status"] == "calibrated"
    # when the rejected answers are mostly the ones without a reference, what is left proves nothing
    thin = upload(judged, rows(40, 3) + bare, "thin")["golden_set"]
    judge = calibrate(judged, thin["id"], consistency=[])["result"]["judges"][0]
    assert judge["status"] == "insufficient_evidence" and "only 3 answer(s) that people rejected and that can be checked" in judge["reasons"][0]


def test_a_judge_swayed_by_a_polite_closing_is_caught(judged, mock_model):
    mock_model.judge = impressed_by_politeness
    golden = upload(judged, rows(20, 20))["golden_set"]
    judge = calibrate(judged, golden["id"], consistency=["reformat", "padding"], consistency_items=40)["result"]["judges"][0]
    assert judge["agreement"] == 1.0                     # it agrees with people on the original answers ...
    assert judge["consistency"]["reformat"]["flips"] == 0
    assert judge["consistency"]["padding"]["flips"] == 20 and judge["consistency"]["padding"]["flip_rate"] == 0.5
    assert judge["status"] == "unreliable"               # ... and still cannot be relied on
    assert any("polite closing" in reason for reason in judge["reasons"])


def test_too_few_labels_or_a_fake_judge_is_insufficient_evidence(judged, mock_model, client):
    mock_model.judge = honest
    small = upload(judged, rows(4, 3) + [{"question": "m", "agent_answer": "RIGHT", "human_verdict": "pass", "label_source": "model"}])
    result = calibrate(judged, small["golden_set"]["id"], consistency=[])["result"]
    assert result["excluded_model_labelled"] == 1 and result["human_items"] == 7
    assert result["judges"][0]["status"] == "insufficient_evidence" and "7 human-labelled" in result["judges"][0]["reasons"][0]
    # the same labels are enough when the owner lowers the bar for this domain
    relaxed = calibrate(judged, small["golden_set"]["id"], consistency=[], min_items=5, min_agreement=0.5, min_rejected=3)
    assert relaxed["result"]["judges"][0]["status"] == "calibrated"
    assert judged.post("/ws/calibration-runs", expect=409, json={"golden_set_id": small["golden_set"]["id"],
                                                                 "config": {"min_itmes": 5}})["error"]["code"] == "CANNOT_START"
    fake = new_user(client)
    assert fake.post("/ws/calibration-runs", expect=409, json={"golden_set_id": upload(fake, rows(30, 10))["golden_set"]["id"]})
    setup_fake_model(fake)
    synthetic = calibrate(fake, fake.get("/ws/golden-sets")["items"][0]["id"], consistency=[])
    assert synthetic["synthetic"] is True
    assert all(j["status"] == "insufficient_evidence" and "fake provider" in j["reasons"][0] for j in synthetic["result"]["judges"])


def test_an_interrupted_calibration_continues_instead_of_starting_again(judged, mock_model):
    calls = {"n": 0}

    def judge_then_lose_access(inputs: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 25:
            mock_model.script.append(401)   # the next call is refused: the run stops in the middle
        return honest(inputs)

    mock_model.judge = judge_then_lose_access
    golden = upload(judged, rows(30, 10))["golden_set"]
    started = judged.post("/ws/calibration-runs", json={"golden_set_id": golden["id"], "config": {"consistency_items": 5}})
    assert started["job"]["status"] == "failed"
    first = judged.get(f"/ws/calibration-runs/{started['calibration_run']['id']}")
    assert first["status"] == "failed" and "AUTH" in first["error"] and "judgments" not in first
    before = len(mock_model.requests)
    mock_model.judge = honest
    second = calibrate(judged, golden["id"], consistency_items=5)
    assert second["result"]["reused_judgments"] == 25
    assert len(mock_model.requests) - before == 2 * (40 + 15) - 25      # only the missing judgments were asked for
    assert all(j["status"] == "calibrated" and j["items"] == 40 for j in second["result"]["judges"])
    # a completed calibration is never a source: the next one measures the judge afresh
    before = len(mock_model.requests)
    assert calibrate(judged, golden["id"], consistency_items=5)["result"]["reused_judgments"] == 0
    assert len(mock_model.requests) - before == 110


def test_the_cost_of_a_calibration_is_known_before_it_starts(judged, mock_model):
    mock_model.judge = honest
    bare = [{"question": f"Open {i}?", "agent_answer": f"RIGHT {i}.", "human_verdict": "pass"} for i in range(5)]
    golden = upload(judged, rows(30, 10) + bare)["golden_set"]
    before = len(mock_model.requests)
    body = {"golden_set_id": golden["id"], "config": {"consistency_items": 5}}
    cost = judged.post("/ws/calibration-runs:estimate", json=body)
    assert len(mock_model.requests) == before                              # an estimate asks no model anything
    assert cost["answers"] == 40 and cost["excluded_without_reference"] == 5
    assert cost["calls_per_judge"] == 40 + 3 * 5 and cost["calls"] == 110 and cost["approx_input_tokens"] > 0
    assert [(j["role"], j["model"], j["leaves_network"]) for j in cost["judges"]] == [
        ("evaluator_primary", "judge-model", False), ("evaluator_secondary", "judge-model", False)]
    assert calibrate(judged, golden["id"], consistency_items=5)["result"]["usage"]["calls"] == cost["calls"]
    assert judged.get("/ws/calibration-runs")["total"] == 1                # the estimate did not create a run
    judged.post("/ws/calibration-runs:estimate", expect=409, json={"golden_set_id": golden["id"], "config": {"min_itmes": 5}})
    add_member(judged, "viewer").post("/ws/calibration-runs:estimate", json=body)   # reading a cost needs no write access


def test_a_judge_that_draws_the_line_elsewhere_gets_a_suggested_threshold(judged, mock_model):
    def grudging(inputs: dict[str, Any]) -> dict[str, Any]:
        # it tells right from wrong, but never gives a right answer more than 0.6
        good = "RIGHT" in inputs["response"]
        return {"scores": {d: 0.6 if good else 0.1 for d in inputs["dimensions"]}, "verdict": "fail", "confidence": 0.9,
                "rationale": "never fully satisfied"}

    mock_model.judge = grudging
    golden = upload(judged, rows(30, 10))["golden_set"]
    run = calibrate(judged, golden["id"], consistency=[])
    judge = run["result"]["judges"][0]
    assert judge["agreement"] == 0.25 and judge["false_fail"] == 30 and judge["status"] == "unreliable"
    better = judge["suggested_threshold"]
    assert better["threshold"] == 0.6 and better["direction"] == "more lenient"       # the nearest threshold that fits
    assert better["agreement"] == 1.0 and better["false_pass"] == 0 and better["current_agreement"] == 0.25
    scan = {point["threshold"]: point for point in judge["threshold_scan"]}
    assert len(scan) == 13 and scan[0.7]["agreement"] == 0.25 and scan[0.3]["false_pass"] == 0
    assert "threshold_scan" not in judged.get("/ws/calibration-runs")["items"][0]["result"]["judges"][0]
    # measured with that threshold the judge is as good as it looked, and nothing more is suggested
    again = calibrate(judged, golden["id"], consistency=[], pass_threshold=0.6)["result"]["judges"][0]
    assert again["status"] == "calibrated" and again["suggested_threshold"] is None
    # with almost nothing wrong in the set, a lower line always looks better: no suggestion is made
    few = upload(judged, rows(40, 4), "few")["golden_set"]
    judge = calibrate(judged, few["id"], consistency=[])["result"]["judges"][0]
    assert judge["suggested_threshold"] is None and len(judge["threshold_scan"]) == 13
    # a judge that accepts everything cannot be rescued by moving the line it never uses
    mock_model.judge = lenient
    judge = calibrate(judged, golden["id"], consistency=[])["result"]["judges"][0]
    assert judge["suggested_threshold"] is None


def test_the_answers_of_a_run_become_a_file_to_label(client, sample_agent):
    s = new_user(client)
    setup_fake_model(s)
    agent_id = setup_sample_agent(s, sample_agent)
    upload_kb(s)
    dataset_id = generate_dataset(s, agent_id, n_cases=20, holdout_fraction=0.3)
    run = run_eval(s, agent_id, dataset_id)
    raw = s.client.get(f"/api/v1/workspaces/{s.ws}/evaluation-runs/{run['id']}/labelling-file",
                       headers={"Authorization": f"Bearer {s.token}"})
    assert raw.status_code == 200 and raw.headers["content-type"].startswith("text/csv")
    assert raw.content.startswith(b"\xef\xbb\xbf") and "answers-to-label" in raw.headers["content-disposition"]
    table = list(csv.DictReader(io.StringIO(raw.content.decode("utf-8-sig"))))
    assert table and tuple(table[0]) == trust.LABELLING_COLUMNS
    assert all(row["question"] and row["agent_answer"] and row["human_verdict"] == "" for row in table)
    assert any(row["expected_answer"] or row["key_facts"] for row in table)
    assert not any("score" in column or "judge" in column for column in table[0])     # the labeller is not shown the reviewers' opinion
    # a person fills in part of it; the same file is the golden set, and the rest is skipped
    for row, verdict in zip(table, ("pass", "fail", "partial"), strict=False):
        row["human_verdict"] = verdict
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=trust.LABELLING_COLUMNS)
    writer.writeheader()
    writer.writerows(table)
    created = s.post("/ws/golden-sets:import", files={"file": ("labelled.csv", ("\ufeff" + out.getvalue()).encode("utf-8"), "text/csv")})
    assert created["import"]["imported"] == 3 and created["import"]["human_pass"] == 1 and created["import"]["human_fail"] == 2
    assert created["import"]["skipped"] == {"no readable human_verdict or human_score": len(table) - 3}
    assert "labelling_file.exported" in [e["action"] for e in s.get("/ws/audit")["items"]]
    # a holdout stays sealed
    sealed = run_eval(s, agent_id, dataset_id, split="holdout")
    assert s.get(f"/ws/evaluation-runs/{sealed['id']}/labelling-file", expect=409)["error"]["code"] == "NOT_AVAILABLE"
    new_user(client).get(f"/workspaces/{s.ws}/evaluation-runs/{run['id']}/labelling-file", expect=404)


def test_every_decision_says_what_happened_and_what_to_do_next():
    def words(decision: str, judges: list[dict[str, Any]], **over: Any) -> tuple[str, str]:
        facts = {"scored": 50, "passed": 41, "critical": 0, "needs_review": 0, "min_cases": 20, "synthetic": False,
                 "completed": True, "below_target": False, **over}
        return trust.plain_words(decision, ["reason"], judges, **facts)

    judge = {"role": "evaluator_primary", "model": "m", "reasons": ["only 3 answer(s) that people rejected"]}
    headline, step = words("INSUFFICIENT_EVIDENCE", [{**judge, "status": "not_calibrated"}])
    assert headline.startswith("The agent answered 41 of 50 questions acceptably (82%).")
    assert "never been checked against a person" in headline
    assert "Answers to label" in step and "30" in step and "10" in step
    headline, step = words("INSUFFICIENT_EVIDENCE", [{**judge, "status": "insufficient_evidence"}])
    assert "too few" in headline and "only 3 answer(s) that people rejected" in step
    headline, step = words("REVIEW_REQUIRED", [{**judge, "status": "unreliable", "suggested_threshold": {"threshold": 0.85}}])
    assert "A person should check it" in headline and "pass threshold of 0.85" in step
    headline, step = words("REVIEW_REQUIRED", [{**judge, "status": "unreliable"}])
    assert "different model" in step and "threshold" not in step
    headline, step = words("FAIL", [{**judge, "status": "calibrated"}], critical=2)
    assert "It does not pass: 2 critical question(s)" in headline and step.startswith("Read the 2 critical case(s)")
    headline, step = words("INSUFFICIENT_EVIDENCE", [], scored=4, passed=4)
    assert "too few" in headline and "at least 20" in step
    headline, step = words("INSUFFICIENT_EVIDENCE", [{**judge, "status": "insufficient_evidence"}], synthetic=True)
    assert "not real" in headline and "real model" in step
    headline, step = words("FAIL", [{**judge, "status": "calibrated"}], below_target=True)
    assert "below your target" in headline and "recommendations" in step
    headline, step = words("REVIEW_REQUIRED", [{**judge, "status": "calibrated"}], needs_review=3)
    assert "3 answer(s) need a person" in headline and step.startswith("Review the 3")
    headline, step = words("PASS", [{**judge, "status": "calibrated"}])
    assert "can be relied on" in headline and step.startswith("Nothing is required")
    assert "no model reviewer" in words("PASS", [])[0]
    assert words("PASS", [], scored=0, passed=0, min_cases=0)[0].startswith("No answer could be scored")
    for decision in ("PASS", "FAIL", "REVIEW_REQUIRED", "INSUFFICIENT_EVIDENCE"):   # always two sentences and one action
        headline, step = words(decision, [])
        assert headline and step and "\n" not in headline + step


# --- what a run is worth ------------------------------------------------------------------


def test_run_decision_follows_the_evidence(client, sample_agent, mock_model):
    s = new_user(client)
    fake_id = setup_fake_model(s)
    agent_id = setup_sample_agent(s, sample_agent)
    upload_kb(s)
    dataset_id = generate_dataset(s, agent_id, n_cases=30, holdout_fraction=0.0)
    synthetic_run = run_eval(s, agent_id, dataset_id)
    decision = s.get(f"/ws/evaluation-runs/{synthetic_run['id']}/trust")
    assert decision["decision"] in ("INSUFFICIENT_EVIDENCE", "FAIL")
    assert any("SYNTHETIC" in reason for reason in decision["reasons"])

    provider = s.post("/ws/model-providers", json={"name": "judge", "kind": "openai_compatible", "base_url": mock_model.url + "/v1",
                                                    "default_model": "judge-model"})
    assert s.post(f"/ws/model-providers/{provider['id']}/verify")["ok"] is True
    for role in ("evaluator_primary", "evaluator_secondary"):
        s.put(f"/ws/model-role-policies/{role}", json={"provider_id": provider["id"]})
    try:
        mock_model.judge = lenient
        run = run_eval(s, agent_id, dataset_id)
        assert run["status"] == "completed" and run["synthetic"] is False
        path = f"/ws/evaluation-runs/{run['id']}/trust"
        first = s.get(path)
        critical = first["critical_failures"]
        assert first["basis"] == "model judges" and first["judges"][0]["status"] == "not_calibrated"
        assert first["decision"] == ("FAIL" if critical else "INSUFFICIENT_EVIDENCE")
        assert any("never been compared with human labels" in reason for reason in first["reasons"])
        assert first["headline"].startswith("The agent answered ") and first["next_step"]
        if not critical:
            assert "never been checked against a person" in first["headline"] and "Answers to label" in first["next_step"]
        assert s.get(path, params={"min_cases": 500})["reasons"]

        # an unreliable judge sends the run to review
        bad = upload(s, rows(28, 12), "lenient")["golden_set"]
        calibrate(s, bad["id"], consistency=[])
        second = s.get(path)
        assert second["judges"][0]["status"] == "unreliable" and second["judges"][0]["agreement"] == 0.7
        if not critical:
            assert second["decision"] == "REVIEW_REQUIRED" and "unreliable on the golden set" in second["reasons"][0]

        # the newest calibration of the same judge wins
        mock_model.judge = honest
        good = upload(s, rows(30, 10), "honest")["golden_set"]
        calibrate(s, good["id"], consistency=[])
        third = s.get(path)
        assert third["judges"][0]["status"] == "calibrated" and third["judges"][0]["items"] == 40
        if not critical:
            assert third["decision"] == "PASS"
            assert s.get(path, params={"target": 1.01})["decision"] == "FAIL"
        report = s.get(f"/ws/reports/{run['id']}")
        assert report["trust"]["decision"] == third["decision"]
        markdown = s.client.get(f"/api/v1/workspaces/{s.ws}/reports/{run['id']}", params={"format": "md"},
                                headers={"Authorization": f"Bearer {s.token}"}).text
        assert "## How far to trust this result" in markdown and "| evaluator_primary | judge-model | calibrated |" in markdown
        assert markdown.index("## In short") < markdown.index("## Result") and "**Next step:**" in markdown
    finally:
        mock_model.judge = None
    assert fake_id and json.dumps(third)


def test_project_file_calibrates_once_and_reports_the_decision(tmp_path, client, live_server, sample_agent, monkeypatch):
    import shutil

    import yaml

    from conftest import KB_DIR
    from kaizeval.project import ProjectError, run_project

    monkeypatch.setenv("KAIZEVAL_TOKEN", new_user(client, workspace=False).token)
    (tmp_path / "docs").mkdir()
    for source in KB_DIR.glob("*.md"):
        shutil.copy(source, tmp_path / "docs" / source.name)
    (tmp_path / "golden.csv").write_bytes(golden_csv(rows(30, 10)))
    config = {"project": "trusted", "model": {"kind": "fake"}, "agent": {"url": sample_agent["url"] + "/chat"},
              "requirements": "answer from the documents", "knowledge": ["docs"],
              "tests": {"cases": 8, "testers": 1, "holdout_fraction": 0.0}, "evaluation": {"reviewers": 1},
              "trust": {"golden": "golden.csv", "min_cases": 4}}
    path = tmp_path / "kaizeval.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    lines: list[str] = []
    result = run_project(path, url=live_server, log=lines.append)
    assert any("reviewer evaluator_primary" in line and "of 40 labelled answer(s)" in line for line in lines), lines
    assert any("checking the reviewers against 40 labelled answer(s): up to 320 model call(s)" in line for line in lines), lines
    assert not (tmp_path / "kaizeval-labelling.csv").exists()            # there is a golden set already
    # the fake provider is not a real evaluator, whatever it scores
    assert result["trust"]["decision"] in ("INSUFFICIENT_EVIDENCE", "FAIL")
    assert any("fake provider" in reason or "SYNTHETIC" in reason for reason in result["trust"]["reasons"])
    assert "## How far to trust this result" in (tmp_path / "kaizeval-report.md").read_text(encoding="utf-8")
    state = json.loads((tmp_path / ".kaizeval" / "project-state.json").read_text(encoding="utf-8"))
    first = state["calibration"]["id"]
    run_project(path, url=live_server, log=lines.append)   # unchanged file and settings: no second calibration
    assert json.loads((tmp_path / ".kaizeval" / "project-state.json").read_text(encoding="utf-8"))["calibration"]["id"] == first
    # without labelled answers the run hands over its own answers to be judged, and never overwrites that file
    config["trust"] = {"min_cases": 4}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    result = run_project(path, url=live_server, log=lines.append)
    labelling = tmp_path / "kaizeval-labelling.csv"
    assert labelling.read_bytes().startswith(b"\xef\xbb\xbf") and b"human_verdict" in labelling.read_bytes()
    assert any("kaizeval-labelling.csv holds this run's answers" in note for note in result["notes"])
    labelling.write_text("my labels", encoding="utf-8")
    result = run_project(path, url=live_server, log=lines.append)
    assert labelling.read_text(encoding="utf-8") == "my labels"
    assert any("left as it is" in note for note in result["notes"])
    config["trust"] = {"golden": "missing.csv"}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ProjectError) as err:
        run_project(path, url=live_server, log=lines.append)
    assert "trust.golden" in str(err.value)
    config["trust"] = {"golden": "golden.csv", "threshold": 1}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ProjectError) as err:
        run_project(path, url=live_server, log=lines.append)
    assert "unknown setting" in str(err.value)
