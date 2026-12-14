#!/usr/bin/env sh
# Everything that needs a model, in one go. Run from the repo root with the venv active and keys in .env:
#
#     sh scripts/finish.sh                 # full run: ~25 model-minutes, a few dollars at most
#     sh scripts/finish.sh --quick         # 4 scenarios per run instead of 13
#     LABEL=after-price-fix sh scripts/finish.sh --rerun   # one labelled primary run + comparison with baseline
#
# Output: evals/results/*.md (paste into docs/EVALUATION.md and docs/MODELS.md), docs/UNIT_ECONOMICS.md
# (updated in place), and a daily report in reports/. Uses DATABASE_URL from .env (local SQLite by default);
# point it at the Neon database to measure the deployed system instead.
set -eu
cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
if [ -z "${OPENAI_API_KEY:-}" ]; then
  echo "OPENAI_API_KEY is not set (put it in .env). Nothing here works without it." >&2; exit 1
fi
if [ -z "${GROQ_API_KEY:-}" ]; then
  echo "GROQ_API_KEY is not set: the fallback benchmark and outage scenario will fail. Continuing in 5 s..." >&2; sleep 5
fi

ONLY=""
MODE="full"
for arg in "$@"; do
  case "$arg" in
    --quick) ONLY="--only ready_buyer,discount_pusher,opt_out,hinglish_price_shopper" ;;
    --rerun) MODE="rerun" ;;
    *) echo "unknown option $arg" >&2; exit 2 ;;
  esac
done

say() { printf '\n==> %s\n' "$*"; }

if [ "$MODE" = "rerun" ]; then
  LABEL="${LABEL:-after-fix}"
  say "Primary model, label '$LABEL'"
  python -m evals.run --label "$LABEL" $ONLY
  say "Comparison: baseline vs $LABEL (paste into docs/EVALUATION.md → Before / after)"
  python -m evals.compare baseline "$LABEL" | tee "evals/results/compare_baseline_${LABEL}.md"
  exit 0
fi

say "1/6 Baseline: primary model on every persona (paste evals/results/<run>.md into docs/EVALUATION.md → Results)"
python -m evals.run --label baseline $ONLY

say "2/6 Benchmark: fallback model, same personas, same simulator and judge"
python -m evals.run --model fallback --label fallback $ONLY || echo "fallback run failed (GROQ_API_KEY?); continuing"

say "3/6 Primary vs fallback (paste into docs/MODELS.md → Benchmark)"
python -m evals.compare baseline fallback | tee evals/results/compare_baseline_fallback.md || true

say "4/6 Judge the real conversations of the last 7 days (weak ones go to the dashboard review queue)"
python -m evals.review_real --hours 168 || echo "no real conversations to review yet"

say "5/6 Unit economics from measured calls (docs/UNIT_ECONOMICS.md updated in place)"
python -m app.economics --write

say "6/6 A daily report from the live data (reports/daily_*.md; copy the best one to reports/sample_report.md)"
python - <<'PY'
from app.db import session_scope
from app.llm import Router
from app import report
with session_scope() as s:
    r = report.generate(s, Router(), email=False)
    print(f"report {r.id} written to {r.file_path} (narrative: {r.narrative_source})")
PY

say "Done. Next: label the failures in the dashboard (Evals & review), fix one cause, then:"
echo "    LABEL=after-<what-you-fixed> sh scripts/finish.sh --rerun"
echo "and audit at least five judge scores in the dashboard for docs/EVALUATION.md → Judge audit."
