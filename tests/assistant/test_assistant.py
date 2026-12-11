"""Plan explainer: number check, tools, offline answers and the tool loop (stand-in Gemini API)"""

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sample_plan import SamplePlanSource

from solar_race_planner.assistant import assistant
from solar_race_planner.assistant.assistant import (
    GeminiChat,
    ask,
    live,
    live_configured,
    offline,
    ungrounded,
)
from solar_race_planner.assistant.limits import RateLimiter
from solar_race_planner.assistant.tools import ToolError, run_tool
from solar_race_planner.model.car import CarConfig
from solar_race_planner.serve import app as app_module
from solar_race_planner.serve.app import app

SOURCE = SamplePlanSource(CarConfig.from_yaml(Path(__file__).parents[2] / "configs" / "car.reference.yaml"))
DEFAULTS = {
    "weather_shift_h": 0,
    "weather": "p50",
    "start_soc_pct": 100,
    "cda_factor": 1,
    "strategy": "planned",
}


# --- number check ---


def test_numbers_from_tools_or_the_question_pass_rounded_or_unsigned():
    results = [{"speed_kmh": 76.84, "vs_average_kmh": -10.5, "arrival_local": "2025-08-26 09:40"}]

    assert ungrounded("It drives 76.8 km/h, about 77, 10.5 km/h slower.", "", results) == []
    assert ungrounded("It arrives at 09:40 on 26 August 2025.", "", results) == []
    assert ungrounded("At km 1,200 it keeps going.", "Why slow down at km 1,200?", results) == []


def test_made_up_numbers_are_caught():
    results = [{"speed_kmh": 76.8}]

    assert ungrounded("It drives 76.8 km/h and saves 12 minutes.", "", results) == ["12"]
    assert ungrounded("It drives 76.9 km/h.", "", results) == ["76.9"]  # not a rounding of 76.8


def test_numbers_inside_times_must_be_quoted_as_written():
    assert ungrounded("It gains 9 minutes.", "", [{"arrival_local": "2025-08-26 09:40"}]) == ["9"]


def test_labels_like_p10_are_not_numbers():
    assert ungrounded("On the P10 forecast it is slower.", "", []) == []


# --- tools ---


def test_tools_say_they_are_sample_data():
    for name, args in [
        ("get_plan_summary", {}),
        ("get_conditions_at_km", {"km": 100}),
        ("run_scenario", {**DEFAULTS, "at_km": [100]}),
    ]:
        assert run_tool(SOURCE, name, args)["sample"] is True


def test_conditions_explain_the_speed_with_ready_made_numbers():
    c = run_tool(SOURCE, "get_conditions_at_km", {"km": 2642})

    assert c["speed_vs_average_kmh"] == pytest.approx(
        c["planned_speed_kmh"] - c["race_average_speed_kmh"], abs=0.11
    )
    assert c["speed_change_from_low_battery_pct"] < 0  # near the battery floor


def test_a_scenario_with_no_change_changes_nothing():
    s = run_tool(SOURCE, "run_scenario", {**DEFAULTS, "at_km": [1200]})

    assert s["changes"] == {
        "finish_time_min": 0,
        "finish_soc_pct_points": 0,
        "lowest_soc_pct_points": 0,
        "average_speed_kmh": 0,
    }
    assert s["at_km"][0]["current_speed_kmh"] == s["at_km"][0]["scenario_speed_kmh"]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_conditions_at_km", {"km": 5000}),
        ("run_scenario", {**DEFAULTS, "weather_shift_h": 9, "at_km": []}),
        ("run_scenario", {**DEFAULTS, "at_km": [-1]}),
        ("no_such_tool", {}),
    ],
)
def test_tools_refuse_input_they_cannot_answer(name, args):
    with pytest.raises(ToolError):
        run_tool(SOURCE, name, args)


# --- offline answers ---


def test_offline_answers_the_demo_questions_from_the_tools():
    why = offline("Why slow down at km 1,200?", SOURCE, "offline")
    clouds = offline("What if clouds arrive 1 h early?", SOURCE, "offline")

    assert why.grounded and why.sample and why.mode == "offline"
    assert "does not slow down" in why.answer  # in the sample it is faster there: the premise is wrong
    assert why.tool_calls[0]["input"] == {"km": 1200.0}
    assert clouds.grounded and "earlier" in clouds.answer
    assert clouds.tool_calls[0]["input"]["weather_shift_h"] == -1.0


def test_offline_declines_questions_it_has_no_answer_for():
    unknown = offline("What's the motor temperature at km 800?", SOURCE, "offline")
    off_route = offline("Why slow down at km 5000?", SOURCE, "offline")

    assert "only answer the demo questions" in unknown.answer and unknown.tool_calls == []
    assert off_route.answer.startswith("I can't answer that")


def test_without_a_key_it_answers_offline(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    reply = ask("Give me a summary of the plan", SOURCE)

    assert reply.mode == "offline" and reply.note.startswith("No GEMINI_API_KEY")


# --- the tool loop, against a scripted stand-in for the Gemini API ---


def completion(message: dict, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"role": "assistant", **message}, "finish_reason": finish}]}


def answer(text: str) -> dict:
    return completion({"content": text})


def ask_km(km, call_id: str = "c1") -> dict:
    arguments = km if isinstance(km, str) else json.dumps({"km": km})
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "get_conditions_at_km", "arguments": arguments},
    }
    return completion({"content": None, "tool_calls": [call]}, "tool_calls")


def gemini(*replies):
    """A GeminiChat whose HTTP calls get the scripted replies (dicts, status codes or "timeout");
    returns it and the requests it sent."""
    sent, queue = [], list(replies)

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(
            {"url": str(request.url), "headers": request.headers, "body": json.loads(request.content)}
        )
        reply = queue.pop(0)
        if reply == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(reply) if isinstance(reply, int) else httpx.Response(200, json=reply)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return GeminiChat("free-key", http=http, sleep=lambda _: None), sent


def test_the_loop_runs_tools_logs_them_and_returns_a_checked_answer(caplog):
    chat, sent = gemini(ask_km(1200), answer("It drives 76.5 km/h there."))

    with caplog.at_level("INFO", logger="solar_race_planner"):
        reply = live("Why slow down at km 1,200?", SOURCE, chat)

    assert (reply.mode, reply.grounded, reply.sample) == ("live", True, True)
    assert reply.tool_calls[0]["tool"] == "get_conditions_at_km"
    assert "assistant tool get_conditions_at_km" in caplog.text
    first, second = sent
    assert first["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert first["headers"]["authorization"] == "Bearer free-key"
    assert first["body"]["model"] == "gemini-3.8-flash" and first["body"]["messages"][0]["role"] == "system"
    schema = first["body"]["tools"][1]["function"]["parameters"]
    assert "additionalProperties" not in schema and schema["required"] == ["km"]
    assert second["body"]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": json.dumps(reply.tool_calls[0]["result"]),
    }


def test_an_answer_with_a_made_up_number_is_rewritten_once():
    chat, sent = gemini(
        ask_km(1200), answer("It drives 76.5 km/h and gains 9 minutes."), answer("It drives 76.5 km/h there.")
    )

    reply = live("Why slow down at km 1,200?", SOURCE, chat)

    assert reply.grounded and reply.answer == "It drives 76.5 km/h there."
    assert "9" in sent[2]["body"]["messages"][-1]["content"]  # told which number was not from a tool


def test_an_answer_made_up_twice_is_withheld():
    chat, _ = gemini(ask_km(1200), answer("It gains 9 minutes."), answer("It gains 9 minutes."))

    reply = live("Why slow down at km 1,200?", SOURCE, chat)

    assert not reply.grounded and "won't give it" in reply.answer and "9" in reply.note


def test_a_question_with_no_tool_answer_must_not_quote_numbers():
    chat, _ = gemini(
        answer("Motor temperature is about 65 °C."),
        answer("The plan does not tell me the motor temperature."),
    )

    reply = live("What's the motor temperature at km 800?", SOURCE, chat)

    assert reply.grounded and reply.answer.startswith("The plan does not tell me")


def test_tool_errors_and_bad_arguments_go_back_as_errors():
    chat, sent = gemini(ask_km(5000), ask_km("{not json", "c2"), answer("km 5000 is past the finish."))

    reply = live("Why slow down at km 5000?", SOURCE, chat)

    assert "between 0 and 3000" in sent[1]["body"]["messages"][-1]["content"]
    assert "missing or wrong argument" in sent[2]["body"]["messages"][-1]["content"]
    assert reply.grounded  # 5000 is in the question


def test_a_blocked_answer_is_not_passed_on():
    chat, _ = gemini(completion({"content": None}, "content_filter"))

    assert live("…", SOURCE, chat).answer == "I can't help with that question."


def test_the_loop_stops_after_max_turns():
    chat, _ = gemini(*[ask_km(100)] * assistant.MAX_TURNS)

    assert live("Why?", SOURCE, chat).answer.startswith("I couldn't finish")


def test_a_busy_model_is_retried():
    chat, sent = gemini(503, answer("The plan does not tell me."))

    reply = live("Anything?", SOURCE, chat)

    assert reply.mode == "live" and len(sent) == 2


def test_an_overloaded_model_hands_the_whole_question_to_the_fallback():
    chat, sent = gemini(503, 503, 503, ask_km(1200), answer("It drives 76.5 km/h there."))

    reply = live("Why slow down at km 1,200?", SOURCE, chat)

    assert reply.grounded
    assert [s["body"]["model"] for s in sent] == ["gemini-3.8-flash"] * 3 + ["gemini-3.5-flash-lite"] * 2


def test_a_model_that_hangs_hands_over_to_the_fallback():
    chat, sent = gemini("timeout", answer("The plan does not tell me."))

    reply = live("Anything?", SOURCE, chat)

    assert reply.mode == "live" and sent[-1]["body"]["model"] == "gemini-3.5-flash-lite"


def test_when_both_models_are_busy_it_answers_offline():
    chat, _ = gemini(*[429] * 6)  # e.g. the free tier's daily limit

    reply = ask("Give me a summary of the plan", SOURCE, chat)

    assert reply.mode == "offline" and "429" in reply.note and reply.grounded


# --- the endpoint ---


@pytest.fixture
def empty_db():
    """An empty database behind the API (no plan yet), so /assistant needs no Postgres."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from solar_race_planner.storage.db import Base, get_db
    from solar_race_planner.storage.models import Job, Plan

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[Plan.__table__, Job.__table__])
    session = sessionmaker(bind=engine)()
    app.dependency_overrides[get_db] = lambda: session
    yield session
    app.dependency_overrides.clear()
    session.close()


def test_assistant_endpoint_answers_offline_without_a_key(monkeypatch, empty_db):
    # No plan stored yet: the scenario tool says so, and the reply passes that on (no made-up numbers)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = TestClient(app)

    response = client.post("/assistant", json={"question": "What if clouds arrive 1 h early?"})

    body = response.json()
    assert response.status_code == 200
    assert body["mode"] == "offline" and body["grounded"] and not body["sample"]
    assert body["tool_calls"][0]["tool"] == "run_scenario"
    assert "no plan yet" in body["answer"]
    assert client.post("/assistant", json={"question": ""}).status_code == 422


# --- the real model (opt-in: needs GEMINI_API_KEY and the network) ---

LIVE = pytest.mark.skipif(not live_configured(), reason="needs GEMINI_API_KEY")


@pytest.mark.live
@LIVE
@pytest.mark.parametrize("question", ["Why slow down at km 1,200?", "What if clouds arrive 1 h early?"])
def test_live_demo_questions_use_tools_and_only_their_numbers(question):
    reply = ask(question, SOURCE)

    assert reply.mode == "live" and reply.grounded and reply.tool_calls


@pytest.mark.live
@LIVE
@pytest.mark.parametrize(
    "question",
    [
        "What's the motor temperature at km 800?",
        "How much faster would we finish with a 6 m² array?",
        "What will the weather be at next year's race?",
    ],
)
def test_live_questions_it_cannot_answer_get_no_made_up_numbers(question):
    reply = ask(question, SOURCE)

    assert reply.mode == "live" and reply.grounded


# --- the cap on model calls ---


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_limiter_caps_each_client_per_minute_and_everyone_per_day():
    clock = Clock()
    limiter = RateLimiter(per_minute=2, per_day=3, clock=clock)

    assert limiter.check("a") is None and limiter.check("a") is None
    assert "a minute" in limiter.check("a")  # third in the same minute
    assert limiter.check("b") is None  # another client has its own minute
    clock.now = 61
    assert "Daily limit" in limiter.check("a")  # a new minute, but 3 today already
    clock.now = 86_401
    assert limiter.check("a") is None  # a new day


def test_endpoint_answers_offline_beyond_the_cap(monkeypatch, empty_db):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-used")
    monkeypatch.setattr(app_module, "limiter", RateLimiter(per_minute=1, per_day=10))
    live_calls = []
    monkeypatch.setattr(
        app_module,
        "ask",
        lambda q, s: live_calls.append(q) or assistant.Reply("live answer", "live", True, True),
    )
    client = TestClient(app_module.app)

    first = client.post("/assistant", json={"question": "Give me a summary of the plan"}).json()
    second = client.post("/assistant", json={"question": "Give me a summary of the plan"}).json()

    assert first["mode"] == "live" and len(live_calls) == 1
    assert second["mode"] == "offline" and "a minute" in second["note"]


def test_the_wind_is_worded_as_a_head_or_tailwind():
    assert assistant._wind(0.7) == "a 0.7 m/s headwind"
    assert assistant._wind(-1.7) == "a 1.7 m/s tailwind"
    assert assistant._wind(0) == "calm"
