"""Check that the models in config.yaml can do what the app needs, before anything depends on them.

    python -m scripts.probe_provider                       # every provider/model used by a role in config.yaml
    python -m scripts.probe_provider deepseek:deepseek-chat groq:openai/gpt-oss-120b

For each model it checks: the model id is listed by the provider, a plain reply works, JSON mode returns valid
JSON, and a tool call round-trips (the model asks for a tool, gets a result, then answers). Keys are read from
the environment or .env and are never printed. Exit code 1 when a model used for chat or side jobs fails a check
it needs; the eval judge and simulator need only a plain reply and JSON.
"""
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import settings  # noqa: E402
from app.llm import parse_json, provider  # noqa: E402

TOOL = {"type": "function", "function": {
    "name": "get_price", "description": "Price in INR of a membership plan.",
    "parameters": {"type": "object", "properties": {"plan": {"type": "string", "enum": ["elite", "pro"]}}, "required": ["plan"]}}}


def roles() -> dict[tuple[str, str], set[str]]:
    """(provider, model) -> the roles that use it."""
    cfg = settings.config()
    llm, ev = cfg["llm"], cfg["evals"]
    found: dict[tuple[str, str], set[str]] = {}
    for role, target in [("primary", llm["primary"]), ("fallback", llm["fallback"]), ("simulator", ev["simulator"]),
                         ("judge", ev["judge"])] + [(f"{k}", v) for k, v in (llm.get("by_purpose") or {}).items()]:
        found.setdefault((target["provider"], target["model"]), set()).add(role)
    emb = cfg.get("embeddings") or {}
    if emb.get("model"):
        found.setdefault((emb["provider"], emb["model"]), set()).add("embeddings")
    return found


def clean(text: object) -> str:
    return re.sub(r"(sk-|gsk_|AIza)[A-Za-z0-9_-]{6,}", r"\1<redacted>", str(text)).replace("\n", " ")[:160]


def run_check(fn):
    start = time.perf_counter()
    try:
        detail = fn()
        return True, f"{detail} ({time.perf_counter() - start:.1f}s)"
    except Exception as exc:  # noqa: BLE001 - a probe reports every failure
        return False, f"{type(exc).__name__}: {clean(exc)}"


def probe(prov: str, model: str, used_by: set[str]) -> dict[str, tuple[bool, str]]:
    from openai import OpenAI

    info = provider(prov)
    key = settings.api_key(info["key_env"])
    if not key:
        return {"key": (False, f"{info['key_env']} is not set")}
    client = OpenAI(api_key=key, base_url=info["base_url"], timeout=90, max_retries=0)
    out: dict[str, tuple[bool, str]] = {"key": (True, f"{info['key_env']} set")}

    if "embeddings" in used_by:
        def emb():
            r = client.embeddings.create(model=model, input=["pause my membership"])
            return f"vector of {len(r.data[0].embedding)} numbers"
        out["embeddings"] = run_check(emb)
        return out

    def listed():
        ids = {m.id for m in client.models.list().data}
        bare = {i.split("/", 1)[-1] for i in ids}
        if model in ids or model in bare:
            return "listed"
        raise RuntimeError(f"not in the provider's model list; it lists: {', '.join(sorted(ids)[:12])}")
    out["model id"] = run_check(listed)

    def plain():
        r = client.chat.completions.create(model=model, messages=[{"role": "user", "content": "Reply with the single word: ok"}])
        return clean(r.choices[0].message.content)
    out["plain reply"] = run_check(plain)

    def js():
        """Three tries: an occasional bad reply matters because slots and analysis call this after every message."""
        bad = []
        for _ in range(3):
            raw = client.chat.completions.create(model=model, response_format={"type": "json_object"}, messages=[
                {"role": "user", "content": 'Return JSON with keys "ok" (true) and "plan" ("elite").'}]).choices[0].message.content
            try:
                if parse_json(raw).get("ok") is True:
                    continue
                bad.append(f"wrong content {clean(raw)!r}")
            except ValueError:                                  # JSONDecodeError is a ValueError
                bad.append(f"not JSON: {clean(raw)!r}")
        if bad:
            raise RuntimeError(f"{len(bad)}/3 replies failed; first: {bad[0]}")
        return "valid JSON 3/3"
    out["JSON mode"] = run_check(js)

    def tools():
        msgs = [{"role": "user", "content": "How much is the Elite plan? Use the tool, then answer in one sentence."}]
        r = client.chat.completions.create(model=model, messages=msgs, tools=[TOOL])
        m = r.choices[0].message
        if not m.tool_calls:
            raise RuntimeError("the model did not call the tool")
        call = m.tool_calls[0]
        args = json.loads(call.function.arguments or "{}")
        assistant = {"role": "assistant", "content": m.content or "", "tool_calls": [{
            "id": call.id, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments}}]}
        extra = getattr(call, "model_extra", None) or {}
        if extra.get("extra_content"):                      # Gemini: the signed step must be sent back
            assistant["tool_calls"][0]["extra_content"] = extra["extra_content"]
        msgs += [assistant, {"role": "tool", "tool_call_id": call.id, "content": json.dumps({"price_inr": 24999})}]
        r2 = client.chat.completions.create(model=model, messages=msgs, tools=[TOOL])
        answer = r2.choices[0].message.content or ""
        if "24" not in answer:
            raise RuntimeError(f"final answer ignores the tool result: {clean(answer)}")
        return f"called get_price({args.get('plan')}) then answered"
    out["tool calling"] = run_check(tools)
    return out


def main() -> int:
    wanted = {}
    if len(sys.argv) > 1:
        for arg in sys.argv[1:]:
            prov, _, model = arg.partition(":")
            wanted[(prov, model)] = {"chat"}
    else:
        wanted = roles()
    failed = False
    for (prov, model), used_by in sorted(wanted.items()):
        print(f"\n{prov} / {model}   used by: {', '.join(sorted(used_by))}")
        results = probe(prov, model, used_by)
        needs_tools = bool(used_by & {"primary", "fallback", "chat"})
        needs_json = bool(used_by - {"embeddings"})
        for name, (ok, detail) in results.items():
            required = name in ("key", "model id", "plain reply", "embeddings") or (name == "JSON mode" and needs_json) \
                or (name == "tool calling" and needs_tools)
            mark = "PASS" if ok else ("FAIL" if required else "n/a ")
            print(f"  {mark}  {name:12} {detail}")
            if not ok and required:
                failed = True
    print("\nAll required checks passed." if not failed else "\nSome required checks failed; see above.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
