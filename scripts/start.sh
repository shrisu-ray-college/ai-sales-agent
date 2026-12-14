#!/bin/sh
# Container entry point. APP_ROLE picks the process; PORT is set by the host (Render/Railway) or defaults.
set -e
PORT="${PORT:-8000}"
if [ "$APP_ROLE" = "dashboard" ]; then
  exec streamlit run dashboard.py --server.port "$PORT" --server.address 0.0.0.0
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
