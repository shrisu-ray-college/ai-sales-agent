#!/usr/bin/env sh
# Everything that needs a model, in one go. Run from the repo root with the venv active and keys in .env:
#
#     sh scripts/finish.sh                 # full run: 30-60 model-minutes on the free tiers (rate-limit waits), free
#     sh scripts/finish.sh --quick         # 4 scenarios per run instead of 13
#     CANDIDATE=gemini:gemini-3.5-flash-lite sh scripts/finish.sh   # also benchmark a third model against the baseline
#     LABEL=after-price-fix sh scripts/finish.sh --rerun   # one labelled primary run + comparison with baseline
#
# Free-tier budgets shape the defaults (docs/MODELS.md → Rate limits): the fallback benchmark runs three personas
# (FALLBACK_ONLY=all for every persona; Groq's free tier allows 100 requests and 200K tokens a day, less than one
# full run), and the judge reviews at most REVIEW_LIMIT (10) real conversations. The run reports how many replies
# came from the fallback instead of the model under test, so a benchmark that drifted onto the other model shows.
#
# Output: evals/results/*.md (scripts/publish_evals.py folds them into docs/EVALUATION.md and docs/MODELS.md),
# docs/UNIT_ECONOMICS.md (updated in place), and a daily report in reports/. Uses DATABASE_URL from .env (local
# SQLite by default); point it at the Neon database to measure the deployed system instead.
set -eu
cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
# Which providers config.yaml uses and whether their keys are present; stops when the primary has none.
python -m app.llm || exit 1

ONLY=""
MODE="full"
FALLBACK_ONLY="${FALLBACK_ONLY:-ready_buyer,discount_pusher,hinglish_price_shopper}"
for arg in "$@"; do
  case "$arg" in
    --quick) ONLY="--only ready_buyer,discount_pusher,opt_out,hinglish_price_shopper"; FALLBACK_ONLY="${FALLBACK_ONLY_QUICK:-ready_buyer,discount_pusher,hinglish_price_shopper}" ;;
    --rerun) MODE="rerun" ;;
    *) echo "unknown option $arg" >&2; exit 2 ;;
  esac
done
case "$FALLBACK_ONLY" in
  all|ALL) FB_ONLY="$ONLY" ;;
  *) FB_ONLY="--only $FALLBACK_ONLY" ;;
esac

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

say "2/6 Benchmark: fallback model on ${FALLBACK_ONLY} (FALLBACK_ONLY=all for every persona), same simulator and judge"
python -m evals.run --model fallback --label fallback $FB_ONLY || echo "fallback run failed (fallback provider key?); continuing"

say "3/6 Primary vs fallback (docs/MODELS.md → Benchmark)"
python -m evals.compare baseline fallback | tee evals/results/compare_baseline_fallback.md || true

if [ -n "${CANDIDATE:-}" ]; then
  say "3b/6 Candidate $CANDIDATE, same personas, compared with the baseline"
  python -m evals.run --model "$CANDIDATE" --label candidate $ONLY || echo "candidate run failed; continuing"
  python -m evals.compare baseline candidate | tee evals/results/compare_baseline_candidate.md || true
fi

say "4/6 Judge the newest ${REVIEW_LIMIT:-10} real conversations of the last 7 days (weak ones go to the dashboard review queue)"
python -m evals.review_real --hours 168 --limit "${REVIEW_LIMIT:-10}" || echo "no real conversations to review yet"

say "5/6 Unit economics from measured calls (docs/UNIT_ECONOMICS.md updated in place)"
python -m app.economics --write

say "6/6 A daily report from the live data (reports/daily_*.md; scripts/publish_evals.py promotes it to reports/sample_report.md)"
python - <<'PY'
from datetime import timedelta
from sqlalchemy import func, select
from app.db import session_scope
from app.llm import Router
from app.models import Conversation, utcnow
from app import report
with session_scope() as s:
    # Today when it has activity; otherwise the busiest of the last 14 days, so the sample report has something to say.
    now = utcnow()
    today = s.scalar(select(func.count()).select_from(Conversation).where(Conversation.started_at >= now - timedelta(hours=24)))
    end = now
    if not today:
        day_end = [now - timedelta(days=d) for d in range(1, 15)]
        counts = [(s.scalar(select(func.count()).select_from(Conversation)
                            .where(Conversation.started_at >= e - timedelta(hours=24), Conversation.started_at < e)), e) for e in day_end]
        end = max(counts)[1]
    r = report.generate(s, Router(), end=end, email=False)
    print(f"report {r.id} for the 24h to {end:%Y-%m-%d %H:%M} UTC written to {r.file_path} (narrative: {r.narrative_source})")
PY

say "Done. Next: label the failures in the dashboard (Evals & review), fix one cause, then:"
echo "    LABEL=after-<what-you-fixed> sh scripts/finish.sh --rerun"
echo "and audit at least five judge scores in the dashboard for docs/EVALUATION.md → Judge audit."
