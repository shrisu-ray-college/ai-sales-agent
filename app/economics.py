"""Unit economics from measured model usage (llm_calls) plus stated assumptions (config.yaml → economics).

    python -m app.economics            # print the estimate and the measured numbers
    python -m app.economics --write    # also update both blocks of docs/UNIT_ECONOMICS.md

Only real model calls count. Generated history (seed.py --history) has no llm_calls rows,
and its leads are excluded from the conversion rate.
"""
import argparse
import re
import statistics

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import settings
from app.models import Conversation, LLMCall, Payment, Product

AGENT = ("chat", "slots", "analyzer")
OVERHEAD = ("followup", "embed", "report")


def measure(s: Session) -> dict:
    calls = list(s.scalars(select(LLMCall).where(LLMCall.purpose.in_(AGENT + OVERHEAD))))
    per_conv: dict[int, list[LLMCall]] = {}
    for c in calls:
        if c.conversation_id and c.purpose in AGENT:
            per_conv.setdefault(c.conversation_id, []).append(c)
    n = len(per_conv)
    overhead = sum(c.cost_usd for c in calls if c.purpose in OVERHEAD or not c.conversation_id)

    lead_ids = set(s.scalars(select(Conversation.lead_id).where(Conversation.id.in_(per_conv)))) if per_conv else set()
    paid = list(s.scalars(select(Payment).where(Payment.status == "paid", Payment.lead_id.in_(lead_ids)))) if lead_ids else []
    converted = len({p.lead_id for p in paid})
    catalogue = [p.price for p in s.scalars(select(Product).where(Product.plan.in_(("elite", "pro")), Product.duration_months.in_((3, 6, 12))))]
    return {
        "conversations": n,
        "leads": len(lead_ids),
        "conversions": converted,
        "conversion_rate": converted / len(lead_ids) if lead_ids else None,
        "calls_per_conversation": statistics.mean(len(v) for v in per_conv.values()) if n else None,
        "failed_calls_pct": 100 * sum(1 for v in per_conv.values() for c in v if not c.ok) / sum(len(v) for v in per_conv.values()) if n else None,
        "input_tokens_per_conversation": statistics.mean(sum(c.input_tokens for c in v) for v in per_conv.values()) if n else None,
        "output_tokens_per_conversation": statistics.mean(sum(c.output_tokens for c in v) for v in per_conv.values()) if n else None,
        "direct_cost_per_conversation_usd": statistics.mean(sum(c.cost_usd for c in v) for v in per_conv.values()) if n else None,
        "overhead_cost_per_conversation_usd": overhead / n if n else None,
        "avg_membership_value_inr": statistics.mean(p.amount for p in paid) if paid else None,
        "catalogue_avg_inr": statistics.mean(catalogue) if catalogue else None,
    }


def estimate(a: dict, pricing: dict, model: str, catalogue_avg: float | None, aux_model: str | None = None) -> dict:
    """Same shape as measure(), from the token assumptions in config.yaml → economics.estimate.

    Used until real conversations exist; the doc labels it as an estimate and the measured block replaces it.
    Chat calls are priced at `model`; slot extraction and the analysis at `aux_model` (config.yaml llm.by_purpose)
    when one is set, else at `model` too.
    """
    e = a["estimate"]
    turns = e["turns_per_conversation"]
    chat_calls = turns * (1 + e["tool_rounds_per_turn"])
    chat_in, chat_out = chat_calls * e["chat_input_tokens_per_turn"], chat_calls * e["chat_output_tokens_per_turn"]
    aux_in = turns * e["slots_input_tokens_per_turn"] + e["analyzer_input_tokens"]
    aux_out = turns * e["slots_output_tokens_per_turn"] + e["analyzer_output_tokens"]
    inp, out = chat_in + aux_in, chat_out + aux_out
    price = pricing.get(model) or {"input": 0, "output": 0}
    aux_price = pricing.get(aux_model or model) or {"input": 0, "output": 0}
    cost = (chat_in * price["input"] + chat_out * price["output"] + aux_in * aux_price["input"] + aux_out * aux_price["output"]) / 1_000_000
    if aux_model and aux_model != model:
        model = f"{model} for chat, {aux_model} for slot extraction and analysis"
    return {
        "conversations": 0, "leads": 0, "conversions": 0,
        "conversion_rate": e["conversion_rate_pct"] / 100,
        "calls_per_conversation": chat_calls + turns + 1,
        "failed_calls_pct": None,
        "input_tokens_per_conversation": inp,
        "output_tokens_per_conversation": out,
        "direct_cost_per_conversation_usd": cost,
        "overhead_cost_per_conversation_usd": cost * e["overhead_pct"] / 100,
        "avg_membership_value_inr": None,
        "catalogue_avg_inr": catalogue_avg,
        "estimate_model": model,
    }


def compute(m: dict, a: dict) -> dict:
    """Derived numbers; None where the measurement is missing."""
    fx = a["usd_to_inr"]
    out = {"sdr_cost_per_conversion_inr": a["sdr_monthly_cost_inr"] / a["sdr_conversions_per_month"]}
    if m["direct_cost_per_conversation_usd"] is None:
        return out
    conv_cost = (m["direct_cost_per_conversation_usd"] + (m["overhead_cost_per_conversation_usd"] or 0)) * fx
    out["llm_cost_per_conversation_inr"] = conv_cost
    rate = m["conversion_rate"]
    value = m["avg_membership_value_inr"] or m["catalogue_avg_inr"]
    out["membership_value_inr"] = value
    out["membership_value_source"] = "measured (paid links)" if m["avg_membership_value_inr"] else "catalogue average, Elite/Pro 3-12 months (assumption)"

    def per_conversion(r):
        if not r:
            return None
        llm = conv_cost / r
        infra = a["infra_inr_per_month"] / (a["leads_per_month"] * r)
        return {"llm": llm, "infra": infra, "total": llm + infra}

    out["per_conversion"] = per_conversion(rate)
    if out["per_conversion"]:
        pc = out["per_conversion"]
        out["ai_cost_pct_of_revenue"] = 100 * pc["total"] / value if value else None
        saving = out["sdr_cost_per_conversion_inr"] - pc["llm"]
        out["break_even_conversions_per_month"] = a["infra_inr_per_month"] / saving if saving > 0 else None
    out["sensitivity"] = {r: per_conversion(r / 100) for r in a["sensitivity_conversion_rates_pct"]}
    return out


def _f(v, unit="", digits=2):
    if v is None:
        return "not measured yet"
    return f"{unit}{v:,.{digits}f}"


def render(m: dict, d: dict, a: dict) -> str:
    rate = f"{100 * m['conversion_rate']:.1f}%" if m["conversion_rate"] is not None else "not measured yet"
    pc = d.get("per_conversion") or {}
    if m.get("estimate_model"):
        e = a["estimate"]
        head = (f"Estimated for {m['estimate_model']} from `config.yaml` → `economics.estimate` "
                f"({e['turns_per_conversation']} turns per conversation, {e['conversion_rate_pct']}% conversion assumed). "
                "No real calls are involved; the measured block below replaces this.")
        rate += " (assumed)"
    else:
        head = f"Measured from `llm_calls`: {m['conversations']} conversations, {m['leads']} leads, {m['conversions']} conversions."
    lines = [
        head,
        "",
        "| Quantity | Value |", "|---|---|",
        f"| Avg model calls per conversation (A) | {_f(m['calls_per_conversation'], digits=1)} |",
        f"| Avg tokens per conversation, in / out (B / C) | {_f(m['input_tokens_per_conversation'], digits=0)} / {_f(m['output_tokens_per_conversation'], digits=0)} |",
        f"| Failed calls (retried or covered by fallback) | {_f(m['failed_calls_pct'], digits=1)}{'%' if m['failed_calls_pct'] is not None else ''} |",
        f"| Cost per conversation, direct (USD) | {_f(m['direct_cost_per_conversation_usd'], '$', 5)} |",
        f"| + follow-ups, embeddings, reports per conversation (USD) | {_f(m['overhead_cost_per_conversation_usd'], '$', 5)} |",
        f"| Cost per conversation (INR) | {_f(d.get('llm_cost_per_conversation_inr'), '₹', 2)} |",
        f"| Conversion rate (paid / leads that chatted) | {rate} |",
        f"| AI model cost per conversion (INR) | {_f(pc.get('llm'), '₹', 2)} |",
        f"| Infra cost per conversion (INR) | {_f(pc.get('infra'), '₹', 2)} |",
        f"| **AI total cost per conversion (INR)** | **{_f(pc.get('total'), '₹', 2)}** |",
        f"| Human SDR cost per conversion (INR, assumption) | {_f(d['sdr_cost_per_conversion_inr'], '₹', 0)} |",
        f"| Avg membership value (INR) | {_f(d.get('membership_value_inr'), '₹', 0)}"
        + (f" ({d['membership_value_source']})" if d.get("membership_value_source") else "") + " |",
        f"| AI cost as % of revenue per conversion | {_f(d.get('ai_cost_pct_of_revenue'), digits=2)}{'%' if d.get('ai_cost_pct_of_revenue') is not None else ''} |",
        f"| Break-even: conversions per month where AI is cheaper than an SDR | {_f(d.get('break_even_conversions_per_month'), digits=1)} |",
        "",
    ]
    sens = d.get("sensitivity") or {}
    if sens and any(sens.values()):
        lines.append("Sensitivity: " + "; ".join(
            f"at {r}% conversion, AI cost per conversion is ₹{v['total']:,.2f}" for r, v in sens.items() if v) + ".")
    else:
        lines.append("Sensitivity: not measured yet.")
    shown = {k: v for k, v in a.items() if k != "estimate"}
    lines += ["", "Assumptions used (config.yaml → `economics`): " + ", ".join(f"{k} = {v}" for k, v in shown.items())]
    return "\n".join(lines)


START, END = "<!-- measured:start -->", "<!-- measured:end -->"
EST_START, EST_END = "<!-- estimate:start -->", "<!-- estimate:end -->"


def _replace_block(body: str, start: str, end: str, text: str) -> str:
    return re.sub(f"{re.escape(start)}.*?{re.escape(end)}", lambda _: f"{start}\n{text}\n{end}", body, flags=re.S)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true", help="update both blocks of docs/UNIT_ECONOMICS.md")
    args = ap.parse_args()
    from app.db import session_scope

    cfg = settings.config()
    a = cfg["economics"]
    with session_scope() as s:
        m = measure(s)
    by_purpose = cfg["llm"].get("by_purpose") or {}
    est = estimate(a, cfg["llm"]["pricing_per_million"], cfg["llm"]["primary"]["model"], m["catalogue_avg_inr"],
                   aux_model=(by_purpose.get("slots") or by_purpose.get("analyzer") or {}).get("model"))
    est_text = render(est, compute(est, a), a)
    real = m["conversations"] and (m["direct_cost_per_conversation_usd"] or 0) > 0   # failed calls alone cost nothing
    measured_text = render(m, compute(m, a), a) if real else (
        "_Not measured yet: run real conversations (or `python -m evals.run`) with API keys, then `python -m app.economics --write`._")
    print("## Estimate\n\n" + est_text + "\n\n## Measured\n\n" + measured_text)
    if args.write:
        doc = settings.ROOT / "docs" / "UNIT_ECONOMICS.md"
        body = doc.read_text(encoding="utf-8")
        body = _replace_block(body, EST_START, EST_END, est_text)
        body = _replace_block(body, START, END, measured_text)
        doc.write_text(body, encoding="utf-8")
        print(f"\nUpdated {doc.relative_to(settings.ROOT)}")


if __name__ == "__main__":
    main()
