"""Answers strategists' questions about the plan, using only numbers the tools return (AI-05).

Online, a model calls the tools in tools.py and writes the answer; each tool call is logged and
returned, so a wrong answer can be traced. Every number in the answer is then checked against the
tool results and the question: an answer with a number from neither gets one rewrite, then is
withheld. Without a key, or when the provider cannot be reached, fixed templates answer the demo
questions from the same tools.

The model is Google Gemini, through its OpenAI-compatible Chat Completions API (free tier available;
see docs/deployment.md). The key comes from GEMINI_API_KEY, a runtime secret never in the repo;
SRP_ASSISTANT_MODEL overrides the model.
"""

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from solar_race_planner.assistant.tools import TOOLS, PlanSource, ToolError, run_tool

log = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"  # when the main model is overloaded (HTTP 503)
BUSY = {429, 503}  # rate-limited or overloaded: worth a retry, then the fallback model
RETRY_DELAYS_S = (1, 3)
MAX_TURNS = 6
SYSTEM = """You explain a solar car's race plan to the team's strategists, in plain language.

Use the tools for every fact about the plan: get_conditions_at_km for a place on the route, \
run_scenario for a what-if, get_plan_summary for the plan as a whole. Use only numbers that appear \
in the tool results or in the question, quoted as the tools give them (rounding is fine). Never \
estimate, add up or work out a new number: the tools already give differences and percentages.

If the question assumes something the tool results contradict (for example, why the car slows down \
where it does not), say so with the numbers. If the tools cannot answer the question, say plainly \
that the plan does not tell you, and what you can answer instead. Never guess.

Do not mention that the data is sample data, even when a tool result says "sample": true or has a note.

Answer in two to five short sentences, without headings. Times are local race times."""

NUMBER = re.compile(r"(?<![\w.])-?\d+(?:,\d{3})*(?:\.\d+)?")


@dataclass
class Reply:
    answer: str
    mode: str  # "live" or "offline"
    grounded: bool  # every number in the answer is in a tool result or the question
    sample: bool  # built on sample data
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None  # why it is offline, or why an answer was withheld


def _numbers(text: str) -> list[str]:
    return NUMBER.findall(text)


def _values(value: Any) -> tuple[list[float], set[str]]:
    """The numeric values in a tool result, and the numbers written inside its strings (times, dates)."""
    if isinstance(value, bool) or value is None:
        return [], set()
    if isinstance(value, int | float):
        return [float(value)], set()
    if isinstance(value, str):
        return [], {n.lstrip("-").replace(",", "") for n in _numbers(value)}
    numbers: list[float] = []
    written: set[str] = set()
    for item in value.values() if isinstance(value, dict) else value:
        n, w = _values(item)
        numbers += n
        written |= w
    return numbers, written


def ungrounded(answer: str, question: str, results: list[Any]) -> list[str]:
    """Numbers in the answer that are in no tool result and not in the question. A numeric value may
    be rounded to the answer's precision or lose its sign ("12 km/h slower" for −12); a number from
    inside a string (e.g. "09:40") must be written the same. Small numbers that happen to match some
    tool value still pass, so the check catches invented numbers, not every misquote."""
    numbers, written = _values(results)
    numbers += [float(n.replace(",", "")) for n in _numbers(question)]
    missing = []
    for token in _numbers(answer):
        plain = token.lstrip("-").replace(",", "")
        value = float(plain)
        decimals = len(plain.split(".")[1]) if "." in plain else 0
        if plain in written:
            continue
        if not any(math.isclose(round(abs(a), decimals), value, abs_tol=1e-9) for a in numbers):
            missing.append(token)
    return missing


def _call(source: PlanSource, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Run one tool and log it; returns the result (or an error) and whether it failed."""
    start = time.perf_counter()
    try:
        result, failed = run_tool(source, name, args), False
    except ToolError as error:
        result, failed = {"error": str(error)}, True
    except (KeyError, TypeError, ValueError) as error:  # providers without strict schemas
        result, failed = {"error": f"missing or wrong argument: {error}"}, True
    log.info(
        "assistant tool %s %s -> %s (%.0f ms)",
        name,
        json.dumps(args),
        json.dumps(result)[:500],
        1000 * (time.perf_counter() - start),
    )
    return result, failed


def _is_sample(calls: list[dict[str, Any]]) -> bool:
    return any(c["result"].get("sample") for c in calls)


class ProviderError(RuntimeError):
    """The model provider failed or answered in a way the loop cannot use."""


@dataclass
class Turn:
    kind: str  # "tools", "answer", "refused" or "too_long"
    text: str = ""
    calls: list[tuple[str, str, Any]] = field(default_factory=list)  # (id, tool, arguments)


def _loose(schema: Any) -> Any:
    """The schema without `additionalProperties`, which Gemini's schema format may not accept; the
    tools check their own arguments."""
    if isinstance(schema, dict):
        return {k: _loose(v) for k, v in schema.items() if k != "additionalProperties"}
    return schema


class GeminiChat:
    """Gemini through its OpenAI-compatible Chat Completions API.

    A busy model (429 or 503) is retried, then the fallback model is tried, as it is when a model
    times out. The model that answers the first turn answers the whole question: Gemini's thought
    signatures belong to one model.
    """

    def __init__(
        self,
        api_key: str,
        model: str = GEMINI_MODEL,
        fallback: str | None = GEMINI_FALLBACK_MODEL,
        http: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.url = GEMINI_URL
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.models = [model] + ([fallback] if fallback and fallback != model else [])
        self.model: str | None = None  # chosen on the first turn
        self.http, self.sleep = http or httpx.Client(timeout=30), sleep
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}]
        self.tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": _loose(t["input_schema"]),
                },
            }
            for t in TOOLS
        ]

    def ask(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def _post(self, model: str) -> httpx.Response:
        """One model, retried while it is busy; returns the last response."""
        body = {"model": model, "messages": self.messages, "tools": self.tools, "tool_choice": "auto"}
        for delay in (*RETRY_DELAYS_S, None):
            response = self.http.post(self.url, json=body, headers=self.headers)
            if response.status_code not in BUSY or delay is None:
                return response
            log.warning("assistant model %s busy (%s), retrying in %s s", model, response.status_code, delay)
            self.sleep(delay)
        raise AssertionError("unreachable")

    def send(self) -> Turn:
        try:
            response = None
            for model in [self.model] if self.model else self.models:
                try:
                    response = self._post(model)
                except httpx.TimeoutException:  # an overloaded model may hang instead of answering 503
                    log.warning("assistant model %s timed out", model)
                    continue
                if response.status_code not in BUSY:
                    break
            if response is None:
                raise httpx.TimeoutException("every model timed out")
            response.raise_for_status()
            self.model = self.model or model
            choice = response.json()["choices"][0]
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as error:
            raise ProviderError(f"{type(error).__name__}: {error}") from error
        message, finish = choice["message"], choice.get("finish_reason")
        log.info("assistant turn model=%s finish=%s", self.model, finish)
        if finish == "content_filter":
            return Turn("refused")
        if finish == "length":
            return Turn("too_long")
        self.messages.append({k: v for k, v in message.items() if v is not None})
        calls = []
        for call in message.get("tool_calls") or []:
            try:
                arguments = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = None  # reported back to the model as a wrong argument
            calls.append((call["id"], call["function"]["name"], arguments))
        return Turn("tools", calls=calls) if calls else Turn("answer", (message.get("content") or "").strip())

    def results(self, results: list[tuple[str, dict[str, Any], bool]]) -> None:
        for i, r, _ in results:
            self.messages.append({"role": "tool", "tool_call_id": i, "content": json.dumps(r)})


def live(question: str, source: PlanSource, chat) -> Reply:
    """The tool loop: the model calls tools until it answers; the answer's numbers are then checked."""
    chat.ask(question)
    calls: list[dict[str, Any]] = []
    rewritten = False
    for _ in range(MAX_TURNS):
        turn = chat.send()
        if turn.kind == "refused":
            return Reply("I can't help with that question.", "live", True, _is_sample(calls), calls)
        if turn.kind == "too_long":
            return Reply(
                "The answer ran too long; please ask a narrower question.", "live", True, False, calls
            )
        if turn.kind == "tools":
            results = []
            for call_id, name, arguments in turn.calls:
                result, failed = _call(source, name, arguments if isinstance(arguments, dict) else {})
                calls.append({"tool": name, "input": arguments, "result": result})
                results.append((call_id, result, failed))
            chat.results(results)
            continue

        missing = ungrounded(turn.text, question, [c["result"] for c in calls])
        if not missing:
            return Reply(turn.text, "live", True, _is_sample(calls), calls)
        log.warning("assistant answer has numbers from no tool: %s", missing)
        if rewritten:
            note = f"Withheld: these numbers came from no tool result: {', '.join(missing)}"
            text = "I couldn't check every number in my answer against the plan, so I won't give it."
            return Reply(text, "live", False, _is_sample(calls), calls, note)
        chat.ask(
            f"These numbers in your answer are in no tool result and not in the question: "
            f"{', '.join(missing)}. Rewrite the answer using only numbers from the tool results, "
            "or say that the plan does not tell you."
        )
        rewritten = True
    return Reply(
        "I couldn't finish answering in time; please ask again.", "live", True, _is_sample(calls), calls
    )


def _signed(value: float, more: str, less: str, unit: str = "") -> str:
    return f"{abs(value):g}{unit} {more if value >= 0 else less}"


def _wind(headwind_ms: float) -> str:
    """A headwind component in words: negative is a tailwind."""
    if headwind_ms == 0:
        return "calm"
    return f"a {abs(headwind_ms):g} m/s {'headwind' if headwind_ms > 0 else 'tailwind'}"


def _why_at_km(c: dict[str, Any]) -> str:
    diff, average = c["speed_vs_average_kmh"], c["race_average_speed_kmh"]
    parts = [
        f"At km {c['km']:g} the plan drives {c['planned_speed_kmh']} km/h, "
        f"{_signed(diff, 'faster', 'slower', ' km/h')} than its race average of {average} km/h."
    ]
    if diff >= 0:
        parts.append("So it does not slow down there.")
    if "speed_change_from_low_battery_pct" not in c:  # the optimiser's plan: no per-cause factors
        parts.append(
            f"The battery is at {c['battery_soc_pct']} % there ({c['battery_soc_p10_pct']} % on a "
            f"pessimistic day), against a floor of {c['battery_floor_pct']} %."
        )
        if "headwind_ms" in c:
            parts.append(
                f"The wind there is {_wind(c['headwind_ms'])} "
                f"(along the route on average: {_wind(c['route_average_headwind_ms'])})."
            )
        if "sunlight_w_m2" in c:
            share = c["sunlight_share_of_clear_sky_pct"]
            clear = f", {share} % of a clear sky" if share is not None else ""
            parts.append(f"Sunlight there is {c['sunlight_w_m2']} W/m²{clear}.")
        return " ".join(parts)
    battery = c["speed_change_from_low_battery_pct"]
    if battery < 0:
        parts.append(
            f"The battery is at {c['battery_soc_pct']} % against a floor of {c['battery_floor_pct']} %, "
            f"which takes {abs(battery)} % off the speed."
        )
    wind = c["speed_change_from_headwind_pct"]
    if wind != 0:
        parts.append(
            f"The headwind is {c['headwind_ms']} m/s (route average {c['route_average_headwind_ms']} m/s), "
            f"which changes the speed by {wind} %."
        )
    share = c["sunlight_share_of_clear_sky_pct"]
    parts.append(f"Sunlight there is {c['sunlight_w_m2']} W/m², {share} % of a clear sky.")
    return " ".join(parts)


def _cloud_shift(hours: float, s: dict[str, Any]) -> str:
    now, then, change = s["current_plan"], s["scenario_plan"], s["changes"]
    when = "earlier" if s["scenario"]["weather_shift_h"] < 0 else "later"
    minutes = _signed(change["finish_time_min"], "later", "earlier", " min")
    return (
        f"If the clouds arrive {hours:g} h {when}, the plan finishes at {then['finish_local']} "
        f"instead of {now['finish_local']} ({minutes}), with {then['finish_soc_pct']} % battery "
        f"instead of {now['finish_soc_pct']} %. Its lowest battery is {then['lowest_soc_pct']} % at "
        f"km {then['lowest_soc_km']:g}, against {now['lowest_soc_pct']} % at km {now['lowest_soc_km']:g} now."
    )


def _summary(s: dict[str, Any]) -> str:
    return (
        f"The plan starts at {s['start_local']} and finishes at {s['finish_local']}, over "
        f"{s['race_days']} days at an average of {s['average_speed_kmh']} km/h. It finishes with "
        f"{s['finish_soc_pct']} % battery; the lowest is {s['lowest_soc_pct']} % at km "
        f"{s['lowest_soc_km']:g}, against a floor of {s['battery_floor_pct']} %."
    )


OFFLINE_HELP = (
    "I'm offline, so I can only answer the demo questions: why the plan drives as it does at a km "
    '("why slow down at km 1,200?"), what happens if the clouds arrive earlier or later '
    '("what if clouds arrive 1 h early?"), and a summary of the plan.'
)


def offline(question: str, source: PlanSource, note: str) -> Reply:
    """Fixed answers for the demo questions, from the same tools; anything else is declined."""
    q = question.lower().replace(",", "")
    km = re.search(r"\bkm\s*(\d+(?:\.\d+)?)", q)
    hours = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b", q)
    if km and re.search(r"\b(why|slow|speed|fast)", q):
        name, args, render = "get_conditions_at_km", {"km": float(km.group(1))}, _why_at_km
    elif hours and "cloud" in q and re.search(r"\b(earl|late)", q):
        h = float(hours.group(1))
        shift = -h if re.search(r"\bearl", q) else h
        args = {"weather_shift_h": shift, "weather": "p50", "start_soc_pct": 100}
        args |= {"cda_factor": 1, "strategy": "planned", "at_km": []}
        name, render = "run_scenario", lambda s: _cloud_shift(h, s)
    elif re.search(r"\b(summary|overview|the plan)\b", q):
        name, args, render = "get_plan_summary", {}, _summary
    else:
        return Reply(OFFLINE_HELP, "offline", True, False, [], note)

    result, failed = _call(source, name, args)
    calls = [{"tool": name, "input": args, "result": result}]
    if failed:
        return Reply(f"I can't answer that: {result['error']}.", "offline", True, False, calls, note)
    text = render(result)
    missing = ungrounded(text, question, [result])
    return Reply(text, "offline", not missing, _is_sample(calls), calls, note)


def live_configured() -> bool:
    """A Gemini key is set, so questions become model calls (rate-limited on the free tier)."""
    return bool(os.environ.get("GEMINI_API_KEY"))


def ask(question: str, source: PlanSource, chat: GeminiChat | None = None) -> Reply:
    """Answer with Gemini when a key is set and the API answers; otherwise offline."""
    if chat is None:
        if not live_configured():
            return offline(question, source, "No GEMINI_API_KEY set: canned answers only.")
        chat = GeminiChat(
            os.environ["GEMINI_API_KEY"],
            os.environ.get("SRP_ASSISTANT_MODEL", GEMINI_MODEL),
            os.environ.get("SRP_ASSISTANT_FALLBACK_MODEL", GEMINI_FALLBACK_MODEL),
        )
    try:
        return live(question, source, chat)
    except ProviderError as error:
        log.error("assistant model call failed, answering offline: %r", error)
        return offline(question, source, f"The Gemini API failed ({error}): canned answers only.")
