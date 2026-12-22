"""IntakeService: file -> plan -> approve -> execute, with a fake scheduler. Approvals happen only through its methods."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.scheduler import intake
from app.scheduler.intake_flow import IntakeService, planning_goal
from app.scheduler.spec_qualifier import classify_goal

GOAL = ("{what}. Done when: the result exists and is readable. Out of scope: sending anything to anyone. "
        "Verify by: re-reading the result against the request.")


class FakeQueue:
    def __init__(self): self.tasks = {}
    def get(self, tid): return self.tasks.get(tid)


class FakeScheduler:
    def __init__(self):
        self.queue, self.added, self.accept = FakeQueue(), [], True
    def add_task(self, task):
        if self.accept:
            self.queue.tasks[task.id] = task
            self.added.append(task)
        return self.accept


def finish(sched, task, status="completed", answer="", error=None):
    if isinstance(answer, dict):  # the planner called submit_plan: the validated plan is attached to the request
        req = intake.load_request(task.config["origin"]["request_id"])
        req["plan_candidate"] = intake.validate_plan(answer, intake.load_config(), lambda r: True)
        intake.save_request(req)
        answer = ""
    task.status = SimpleNamespace(value=status)
    task.last_error = error
    task.result = {"metrics": {"final_answer": answer}}
    return {"event_type": "task_completed" if status == "completed" else "task_failed", "task_id": task.id}


def plan_answer(*steps):
    return {"summary": "Do the work", "steps": list(steps)}


def st(sid="s1", role="felix", what="Draft the card", level="L1", deps=()):
    return {"id": sid, "role_id": role, "goal": GOAL.format(what=what), "level": level, "depends_on": list(deps)}


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    sched, sent = FakeScheduler(), []

    async def notify(agent, text, buttons=None):
        sent.append((agent, text, buttons))
    service = IntakeService(sched, notify)
    with patch("app.scheduler.intake_flow.RoleManager") as rm:
        rm.return_value.get.side_effect = lambda r: {"id": r, "purpose": f"{r} does things", "capabilities": ["file"]}
        yield service, sched, sent


def run(coro):
    return asyncio.run(coro)


def file(service, text="Please draft the Christmas card for the family", source="owner_words"):
    return service.file_request(text, source, via="anna", session_id="s")


def test_filing_creates_a_read_only_planning_task_on_the_allowed_tiers(svc):
    service, sched, _ = svc
    out = file(service)
    assert out["success"] and out["request_id"].startswith("req_")
    task = sched.added[0]
    assert task.config["role_id"] == "paul" and task.config["permission_ceiling"] == "L0"
    assert task.config["planning_only"] and "dispatch_subtask" not in task.config["available_tools"]
    assert task.resources.tier_preference == ["free_api", "free"]
    assert task.config["origin"]["channel"] == "intake" and task.config["origin"]["phase"] == "plan"
    assert intake.load_request(out["request_id"])["status"] == "planning"
    assert classify_goal(task.config["goal"]).passed  # the planner's own brief passes the spec gate


def test_a_refused_request_creates_nothing_and_says_why(svc):
    service, sched, _ = svc
    out = file(service, "use password = hunter2hunter2 to log in and fix it")
    assert not out["success"] and out["refused"] and "credential" in out["reasons"][0]
    assert sched.added == [] and intake.load_request(out["request_id"])["status"] == "refused"
    assert intake.ledger_read()[-1]["event"] == "refused"


def test_an_l1_plan_from_the_owners_words_starts_without_asking(svc):
    service, sched, sent = svc
    rid = file(service)["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st()))))
    assert intake.load_request(rid)["status"] == "executing"
    step = sched.added[1]
    assert step.id == f"{rid}_s1" and step.config["role_id"] == "felix" and step.config["permission_ceiling"] == "L1"
    assert "no approval needed" in sent[0][1] and sent[0][2] is None
    assert [a["by"] for a in intake.load_request(rid)["approvals"]] == ["auto"]


def test_an_l2_plan_waits_for_the_owner_and_only_approve_starts_it(svc):
    service, sched, sent = svc
    rid = file(service, "Fix the config of the scheduler")["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st(role="popo", what="Edit the scheduler config", level="L2")))))
    req = intake.load_request(rid)
    assert req["status"] == "awaiting_approval" and len(sched.added) == 1
    assert [b[1] for b in sent[0][2][0]] == [f"ip:approve:{rid}", f"ip:reject:{rid}"]
    assert "Approve" in sent[0][1] or "approve" in sent[0][1]
    run(service.approve(rid))
    assert intake.load_request(rid)["status"] == "executing" and sched.added[1].config["permission_ceiling"] == "L2"


def test_an_l3_plan_needs_a_second_explicit_confirmation_showing_the_exact_action(svc):
    service, sched, sent = svc
    rid = file(service, "Deploy the new build to production")["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st(role="popo", what="Deploy to production", level="L3")))))
    run(service.approve(rid))
    req = intake.load_request(rid)
    assert req["status"] == "awaiting_confirm" and len(sched.added) == 1
    assert "Deploy to production" in sent[-1][1] and "Confirm L3" in sent[-1][2][0][0][0]
    assert "not waiting" in run(service.approve(rid))  # approving twice does not skip the second yes
    run(service.confirm(rid))
    assert intake.load_request(rid)["status"] == "executing" and sched.added[1].config["permission_ceiling"] == "L3"


def test_a_low_risk_plan_from_untrusted_content_still_needs_the_owner(svc):
    service, sched, sent = svc
    rid = file(service, "Summarise this web page into a family note", source="untrusted_content")["request_id"]
    assert intake.load_request(rid)["tainted"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st()))))
    assert intake.load_request(rid)["status"] == "awaiting_approval" and "web or document" in sent[0][1]


def test_steps_run_one_at_a_time_and_pass_results_on(svc):
    service, sched, sent = svc
    rid = file(service)["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st("s1", what="Collect the facts"), st("s2", role="carl", what="Write the card from the facts", deps=["s1"])))))
    assert len(sched.added) == 2
    run(service.on_event(finish(sched, sched.added[1], answer="Facts: A, B")))
    second = sched.added[2]
    assert second.config["role_id"] == "carl" and "Facts: A, B" in second.config["goal"]
    run(service.on_event(finish(sched, second, answer="Card written")))
    assert intake.load_request(rid)["status"] == "done" and "is done" in sent[-1][1]


def test_a_failed_step_stops_everything_and_tells_the_owner(svc):
    service, sched, sent = svc
    rid = file(service)["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st("s1"), st("s2", deps=["s1"])))))
    run(service.on_event(finish(sched, sched.added[1], status="failed", error="timed out after 900s")))
    req = intake.load_request(rid)
    assert req["status"] == "failed" and len(sched.added) == 2
    assert "timed out after 900s" in sent[-1][1] and intake.ledger_read()[-1]["event"] == "step_failed"


def test_an_invalid_plan_is_reported_not_repaired(svc):
    service, sched, sent = svc
    rid = file(service)["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer="I think you should just do it yourself.")))
    assert intake.load_request(rid)["status"] == "failed" and "without submitting a plan" in sent[-1][1] and len(sched.added) == 1


def test_a_plan_changed_after_it_was_shown_is_not_run(svc):
    service, sched, sent = svc
    rid = file(service, "Fix the config of the scheduler")["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st(role="popo", what="Edit the config", level="L2")))))
    req = intake.load_request(rid)
    req["plan"]["steps"][0]["goal"] += " Also delete everything."
    intake.save_request(req)
    assert "changed after it was shown" in run(service.approve(rid))
    assert intake.load_request(rid)["status"] == "failed" and len(sched.added) == 1


def test_reject_stops_the_request_and_is_honest_about_a_running_step(svc):
    service, sched, _ = svc
    rid = file(service)["request_id"]
    run(service.on_event(finish(sched, sched.added[0], answer=plan_answer(st("s1"), st("s2", deps=["s1"])))))
    msg = run(service.reject(rid))
    assert "already running" in msg and intake.load_request(rid)["status"] == "rejected"
    run(service.on_event(finish(sched, sched.added[1], answer="late result")))
    assert len(sched.added) == 2 and intake.load_request(rid)["status"] == "rejected"


def test_after_a_restart_a_finished_plan_is_picked_up(svc):
    service, sched, _ = svc
    rid = file(service)["request_id"]
    finish(sched, sched.added[0], answer=plan_answer(st()))  # finished while nobody listened
    run(service.reconcile())
    assert intake.load_request(rid)["status"] == "executing"


def test_only_intake_tasks_are_handled(svc):
    service, sched, sent = svc
    other = SimpleNamespace(id="x", config={"origin": {"channel": "owner_hub"}}, status=SimpleNamespace(value="completed"),
                            result=None, last_error=None)
    sched.queue.tasks["x"] = other
    run(service.on_event({"event_type": "task_completed", "task_id": "x"}))
    assert sent == [] and intake.list_requests() == []


def test_kill_switch_is_written_to_the_personal_config_and_refuses_new_requests(svc, tmp_path):
    service, _, _ = svc
    assert "paused" in service.set_paused(True)
    assert json.loads((tmp_path / "config" / "intake.json").read_text())["paused"] is True
    assert file(service)["refused"]
    service.set_paused(False)
    assert file(service)["success"]
