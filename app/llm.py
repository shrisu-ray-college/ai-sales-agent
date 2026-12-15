"""LLM router: primary model with retries, then a fallback on a different provider.

Providers are any OpenAI-compatible chat endpoint, declared in config.yaml -> llm.providers
(base URL + the environment variable holding the key), so a model or provider change is a
config edit. A 429 with a short Retry-After is waited out before the fallback is tried.

Every attempt (success or failure) is written to llm_calls. Responses are
normalised into LLMResult so the agent does not depend on one SDK's types.
"""
import json
import os
import re
import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app import settings
from app.models import LLMCall

# Built-in providers; config.yaml -> llm.providers adds to or overrides these.
PROVIDERS = {
    "openai": {"base_url": None, "key_env": "OPENAI_API_KEY"},
    "groq": {"base_url": "https://api.groq.com/openai/v1", "key_env": "GROQ_API_KEY"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "key_env": "GEMINI_API_KEY"},
    "nvidia": {"base_url": "https://integrate.api.nvidia.com/v1", "key_env": "NVIDIA_API_KEY"},
    "deepseek": {"base_url": "https://api.deepseek.com", "key_env": "DEEPSEEK_API_KEY"},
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
    # Provider-only fields of the call, sent back verbatim on the next request. Gemini 3+ signs each step's
    # function call (extra_content.google.thought_signature) and rejects the follow-up request without it.
    extra: dict = field(default_factory=dict)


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
                 "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}, **(tc.extra or {})}
                for tc in self.tool_calls
            ]
        return msg


def provider(name: str) -> dict:
    """base_url and key_env for a provider name (config.yaml overrides the built-ins)."""
    configured = (settings.config()["llm"].get("providers") or {}).get(name) or {}
    known = PROVIDERS.get(name) or {"base_url": None, "key_env": f"{name.upper()}_API_KEY"}
    return {**known, **configured}


def _api_key(provider_name: str) -> str:
    return settings.api_key(provider(provider_name)["key_env"])


def fallback_targets(cfg: dict | None = None) -> list[dict]:
    """The configured fallback chain, in order (config.yaml llm.fallbacks; a single llm.fallback still works)."""
    cfg = cfg or settings.config()["llm"]
    chain = cfg.get("fallbacks")
    if chain is None:
        chain = [cfg["fallback"]] if cfg.get("fallback") else []
    return list(chain)


SKIP_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def _with_thought_signatures(messages: list[dict]) -> list[dict]:
    """Gemini requires every assistant tool call in the history to carry its thought signature. Calls made by
    another model (the fallback answered the previous round) have none: they get Google's documented dummy,
    which tells the validator to skip them. Returns new message dicts; the input is not changed."""
    out = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                if not ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature"):
                    tc = {**tc, "extra_content": SKIP_SIGNATURE}
                calls.append(tc)
            m = {**m, "tool_calls": calls}
        out.append(m)
    return out


def parse_json(text: str | None) -> dict:
    """The JSON object in a model reply. Models in JSON mode without schema enforcement (Gemma, GPT-OSS) sometimes
    wrap it in a code fence or add a sentence; take the outermost {...}. Raises json.JSONDecodeError like json.loads."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    try:
        data = json.loads(text or "{}")
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(text[start:end + 1])
    return data if isinstance(data, dict) else {}


def _overloaded(exc: Exception) -> bool:
    """A capacity error (503, UNAVAILABLE, 'high demand', 'overloaded') rather than a bad request or a quota."""
    if getattr(exc, "status_code", None) in (502, 503, 529):
        return True
    text = str(exc).lower()
    return "unavailable" in text or "high demand" in text or "overloaded" in text


def _retry_after(exc: Exception) -> float | None:
    """Seconds a 429 asked us to wait (Retry-After header, or Gemini's retryDelay in the body); None if not a rate limit."""
    if getattr(exc, "status_code", None) != 429:
        return None
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            return float(headers.get(name)) * scale
        except (TypeError, ValueError):
            continue
    m = re.search(r"retryDelay[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)s", str(getattr(exc, "body", None) or exc))
    return float(m.group(1)) if m else 20.0


def key_status() -> dict:
    """Which configured providers have a key (for /health and the pre-flight check)."""
    cfg = settings.config()
    names = {cfg["llm"]["primary"]["provider"], cfg["embeddings"]["provider"],
             cfg["evals"]["simulator"]["provider"], cfg["evals"]["judge"]["provider"],
             *(t["provider"] for t in fallback_targets(cfg["llm"])),
             *(t["provider"] for t in (cfg["llm"].get("by_purpose") or {}).values())}
    return {n: bool(_api_key(n)) for n in sorted(names)}


def _cost(model: str, tokens_in: int, tokens_out: int) -> float:
    price = settings.config()["llm"]["pricing_per_million"].get(model, {})
    return (tokens_in * price.get("input", 0) + tokens_out * price.get("output", 0)) / 1_000_000


class Router:
    def __init__(self, primary: dict | None = None, fallback: dict | list[dict] | None = None):
        """By default the models come from config.yaml; evals pass explicit ones. `fallback` is one target or an
        ordered list of them."""
        self.primary = primary
        self.fallback = [fallback] if isinstance(fallback, dict) else fallback

    def fallbacks(self, cfg: dict | None = None) -> list[dict]:
        """This router's fallback chain: the explicit one, else config.yaml's. Targets without a key are skipped."""
        chain = self.fallback if self.fallback is not None else fallback_targets(cfg)
        return [t for t in chain if _api_key(t["provider"])] or chain[:1]

    def target_for(self, purpose: str, cfg: dict | None = None) -> dict:
        """The model a call goes to first: config.yaml llm.by_purpose[purpose] when set (structured side jobs on
        a smaller model with its own quota), else this router's primary (the model under test, in an eval)."""
        cfg = cfg or settings.config()["llm"]
        return (cfg.get("by_purpose") or {}).get(purpose) or self.primary or cfg["primary"]

    def chat(self, session: Session, messages: list[dict], *, purpose: str,
             conversation_id: int | None = None, tools: list[dict] | None = None,
             json_mode: bool = False, tool_choice: str | None = None,
             prompt_version: str | None = None) -> LLMResult:
        cfg = settings.config()["llm"]
        targets = [("primary", self.target_for(purpose, cfg), 1 + cfg["max_retries"])]
        targets += [("fallback", t, 1) for t in self.fallbacks(cfg)]
        # Free tiers rate-limit per minute: a short Retry-After is waited out (a few times per call) instead of
        # giving the turn to the fallback. A long one (daily quota) falls through at once.
        waits_left, max_wait = cfg.get("rate_limit_max_waits", 3), cfg.get("rate_limit_wait_seconds", 45)
        last_error, errors = "no model configured", []
        for role, target, attempts in targets:
            attempt = 0
            while attempt < attempts:
                attempt += 1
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
                    wait = _retry_after(exc)
                    if wait is None and _overloaded(exc):      # 503 "high demand": a short wait beats burning the fallback's quota
                        wait = cfg.get("overload_wait_seconds", 5)
                    if wait is not None and wait <= max_wait and waits_left > 0:
                        waits_left -= 1
                        attempt -= 1                      # a rate-limit wait does not use up an attempt
                        time.sleep(wait + 0.5)
                    elif attempt < attempts and not simulated:
                        time.sleep(0.5 * 2 ** (attempt - 1))
                    elif simulated:
                        break
        raise LLMUnavailable("; ".join(dict.fromkeys(errors)) or last_error)

    def _call(self, session, target, messages, purpose, conversation_id, tools, json_mode, tool_choice,
              prompt_version=None) -> LLMResult:
        from openai import OpenAI

        key = _api_key(target["provider"])
        if not key:
            raise RuntimeError(f"missing API key for {target['provider']}")
        base_url = provider(target["provider"])["base_url"] or ""
        client = OpenAI(api_key=key, base_url=base_url or None,
                        timeout=settings.config()["llm"]["timeout_seconds"], max_retries=0)
        if "googleapis.com" in base_url:
            messages = _with_thought_signatures(messages)
        kwargs = {"model": target["model"], "messages": messages, "temperature": target.get("temperature", 0.3)}
        extra = dict(target.get("extra_body") or {})   # provider-specific fields from config (e.g. Gemini thinking_config)
        if target.get("reasoning_effort"):            # reasoning models (gpt-oss, Gemini 3+): keep the chat snappy
            extra["reasoning_effort"] = target["reasoning_effort"]                       # works on every SDK version
        if extra:
            kwargs["extra_body"] = extra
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
            extra = {k: v for k, v in (getattr(tc, "model_extra", None) or {}).items() if v is not None}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args, extra=extra))
        return LLMResult(content=msg.content, tool_calls=calls, model=target["model"])


router = Router()


def main() -> None:
    """`python -m app.llm`: show the configured models and which keys are present; exit 1 if the primary has none."""
    cfg = settings.config()
    jobs = [("primary", cfg["llm"]["primary"]),
            *((f"fallback {i}", t) for i, t in enumerate(fallback_targets(cfg["llm"]), 1)), ("embeddings", cfg["embeddings"]),
            *((f"{purpose} calls", t) for purpose, t in (cfg["llm"].get("by_purpose") or {}).items()),
            ("eval simulator", cfg["evals"]["simulator"]), ("eval judge", cfg["evals"]["judge"])]
    missing = []
    for job, target in jobs:
        env = provider(target["provider"])["key_env"]
        has = bool(_api_key(target["provider"]))
        print(f"{job:15} {target['provider']:8} {target['model']:28} {env}: {'set' if has else 'MISSING'}")
        if not has:
            missing.append(job)
    if "primary" in missing:
        env = provider(cfg["llm"]["primary"]["provider"])["key_env"]
        msg = f"no key for the primary model ({cfg['llm']['primary']['model']}): set {env}"
        if os.getenv("GITHUB_ACTIONS"):                # show it in the run's annotations, not only the log
            print(f"::error title={env} missing::{msg} as a repository secret (Settings → Secrets and variables → Actions)")
        raise SystemExit(msg)
    if missing:
        print(f"without a key: {', '.join(missing)} (those jobs fall back or run locally)")


if __name__ == "__main__":
    main()
