"""LLM router: primary model with retries, then a fallback on a different provider.

Every attempt (success or failure) is written to llm_calls. Responses are
normalised into LLMResult so the agent does not depend on one SDK's types.
"""
import json
import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import settings
from app.models import LLMCall

BASE_URLS = {
    "openai": None,
    "groq": "https://api.groq.com/openai/v1",
}

# Toggled from the UI / admin endpoint to demo the fallback path.
FAILURE_INJECTION = {"primary_down": False}


class LLMUnavailable(Exception):
    """Primary and fallback both failed."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResult:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    used_fallback: bool = False

    def as_message(self) -> dict:
        """The assistant message in chat-completions format, for the next request."""
        msg = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            msg["tool_calls"] = [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                for tc in self.tool_calls
            ]
        return msg


def _api_key(provider: str) -> str:
    return {"openai": settings.OPENAI_API_KEY, "groq": settings.GROQ_API_KEY}.get(provider, "")


def _cost(model: str, tokens_in: int, tokens_out: int) -> float:
    price = settings.config()["llm"]["pricing_per_million"].get(model, {})
    return (tokens_in * price.get("input", 0) + tokens_out * price.get("output", 0)) / 1_000_000


class Router:
    def __init__(self, primary: dict | None = None, fallback: dict | None = None):
        """By default the models come from config.yaml; evals pass explicit ones."""
        self.primary, self.fallback = primary, fallback

    def chat(self, session: Session, messages: list[dict], *, purpose: str,
             conversation_id: int | None = None, tools: list[dict] | None = None,
             json_mode: bool = False, tool_choice: str | None = None,
             prompt_version: str | None = None) -> LLMResult:
        cfg = settings.config()["llm"]
        targets = [("primary", self.primary or cfg["primary"], 1 + cfg["max_retries"]),
                   ("fallback", self.fallback or cfg["fallback"], 1)]
        last_error, errors = "no model configured", []
        for role, target, attempts in targets:
            for attempt in range(attempts):
                try:
                    if role == "primary" and FAILURE_INJECTION["primary_down"]:
                        raise RuntimeError("simulated primary outage")
                    result = self._call(session, target, messages, purpose, conversation_id, tools, json_mode, tool_choice,
                                        prompt_version)
                    result.used_fallback = role == "fallback"
                    return result
                except Exception as exc:  # noqa: BLE001 - any provider error triggers retry/fallback
                    last_error = f"{type(exc).__name__}: {exc}"
                    errors.append(f"{target['model']}: {last_error}")
                    session.add(LLMCall(
                        conversation_id=conversation_id, purpose=purpose, model=target["model"],
                        ok=False, error=last_error[:2000], prompt_version=prompt_version,
                    ))
                    session.flush()
                    simulated = "simulated" in last_error or "missing API key" in last_error
                    if attempt < attempts - 1 and not simulated:
                        time.sleep(0.5 * 2 ** attempt)
                    elif simulated:
                        break
        raise LLMUnavailable("; ".join(dict.fromkeys(errors)) or last_error)

    def _call(self, session, target, messages, purpose, conversation_id, tools, json_mode, tool_choice,
              prompt_version=None) -> LLMResult:
        from openai import OpenAI

        key = _api_key(target["provider"])
        if not key:
            raise RuntimeError(f"missing API key for {target['provider']}")
        client = OpenAI(api_key=key, base_url=BASE_URLS[target["provider"]],
                        timeout=settings.config()["llm"]["timeout_seconds"], max_retries=0)
        kwargs = {"model": target["model"], "messages": messages, "temperature": 0.3}
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        start = time.perf_counter()
        resp = client.chat.completions.create(**kwargs)
        latency = int((time.perf_counter() - start) * 1000)

        usage = resp.usage
        tin, tout = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
        session.add(LLMCall(
            conversation_id=conversation_id, purpose=purpose, model=target["model"],
            input_tokens=tin, output_tokens=tout, latency_ms=latency,
            cost_usd=_cost(target["model"], tin, tout), ok=True, prompt_version=prompt_version,
        ))
        session.flush()

        msg = resp.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))
        return LLMResult(content=msg.content, tool_calls=calls, model=target["model"])


router = Router()
