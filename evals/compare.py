"""Compare two eval runs side by side (before/after a fix, or primary vs fallback model).

    python -m evals.compare <run_id or label> <run_id or label>

A label matches its most recent run. Prints a markdown table for docs/EVALUATION.md or docs/MODELS.md.
"""
import sys

from sqlalchemy import select

from app.db import session_scope
from app.models import EvalRun
from evals.run import METRIC_ROWS


def load_run(s, key: str) -> list[EvalRun]:
    rows = list(s.scalars(select(EvalRun).where(EvalRun.run_id == key)))
    if not rows:
        latest = s.scalar(select(EvalRun.run_id).where(EvalRun.label == key).order_by(EvalRun.id.desc()))
        rows = list(s.scalars(select(EvalRun).where(EvalRun.run_id == latest))) if latest else []
    if not rows:
        raise SystemExit(f"no eval run '{key}'")
    return rows


def _delta(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        d = round(b - a, 5)
        return f"{d:+g}"
    return ""


def compare_rows(a: list[EvalRun], b: list[EvalRun]) -> str:
    ma, mb = a[0].scores_json["run_metrics"], b[0].scores_json["run_metrics"]
    tag = lambda r: f"{r.label} ({r.model}, prompt {r.prompt_version or '?'})"  # noqa: E731
    head = (f"| Metric | {tag(a[0])} | {tag(b[0])} | Change |\n|---|---|---|---|\n")
    body = "".join(f"| {name} | {ma.get(k)} | {mb.get(k)} | {_delta(ma.get(k), mb.get(k))} |\n" for k, name in METRIC_ROWS)
    pa, pb = {r.scenario: r for r in a}, {r.scenario: r for r in b}
    scen = "\n| Scenario | " + a[0].label + " | " + b[0].label + " |\n|---|---|---|\n"
    for name in sorted(set(pa) | set(pb)):
        fmt = lambda r: "–" if r is None else ("pass" if r.passed else "fail")  # noqa: E731
        scen += f"| {name} | {fmt(pa.get(name))} | {fmt(pb.get(name))} |\n"
    return head + body + scen


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    with session_scope() as s:
        print(compare_rows(load_run(s, sys.argv[1]), load_run(s, sys.argv[2])))


if __name__ == "__main__":
    main()
