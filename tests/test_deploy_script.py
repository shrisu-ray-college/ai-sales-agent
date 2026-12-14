"""scripts/deploy.py against a fake Render + Neon: request flow, idempotence, payload shape, fallback."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class Fake(BaseHTTPRequestHandler):
    state = {"services": {}, "projects": [], "log": [], "reject_runtime": False}

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_GET(self):
        p, st = self.path, self.state
        st["log"].append(("GET", p))
        if p.startswith("/v1/owners"):
            return self._send(200, [{"owner": {"id": "tea-1", "name": "Team", "type": "team"}}, {"owner": {"id": "usr-1", "email": "me@x", "type": "user"}}])
        if p.startswith("/v1/services?"):
            name = p.split("name=")[1].split("&")[0]
            svc = st["services"].get(name)
            return self._send(200, [{"service": svc}] if svc else [])
        if "/deploys/" in p:
            return self._send(200, {"id": p.rsplit("/", 1)[1], "status": "live"})
        if "/env-vars" in p:
            sid = p.split("/services/")[1].split("/")[0]
            vars_ = st.get("env", {}).get(sid, {})
            return self._send(200, [{"envVar": {"key": k, "value": v}, "cursor": k} for k, v in vars_.items()])
        if p == "/api/v2/users/me/organizations":
            return self._send(200, {"organizations": [{"id": "org-1", "name": "Personal"}]})
        if p.startswith("/api/v2/projects?"):
            if "org_id=org-1" not in p:          # Neon rejects the call without it
                return self._send(400, {"message": "org_id is required"})
            return self._send(200, {"projects": st["projects"]})
        if p.endswith("/branches"):
            return self._send(200, {"branches": [{"id": "br-1", "default": True}]})
        if p.endswith("/databases"):
            return self._send(200, {"databases": [{"name": "neondb", "owner_name": "neondb_owner"}]})
        if "/connection_uri?" in p:
            return self._send(200, {"uri": "postgresql://neondb_owner:pw@ep-existing.neon.tech/neondb?sslmode=require"})
        self._send(404, {"message": "not found " + p})

    def do_POST(self):
        p, st, body = self.path, self.state, self._body()
        st["log"].append(("POST", p, body))
        if p == "/api/v2/projects":
            st["projects"].append({"id": "proj-1", "name": body["project"]["name"], "region_id": body["project"]["region_id"]})
            return self._send(201, {"project": st["projects"][-1], "connection_uris": [{"connection_uri": "postgresql://u:p@ep-new.neon.tech/neondb?sslmode=require"}]})
        if p == "/v1/services":
            if st["reject_runtime"] and "runtime" in body["serviceDetails"]:
                return self._send(400, {"message": "unknown field runtime"})
            svc = {"id": f"srv-{len(st['services']) + 1}", "name": body["name"], "branch": body["branch"],
                   "serviceDetails": {"url": f"https://{body['name']}.onrender.com"}}
            st["services"][body["name"]] = svc
            st.setdefault("env", {})[svc["id"]] = {v["key"]: v["value"] for v in body["envVars"]}
            return self._send(201, {"service": svc, "deployId": "dep-new"})
        if p.endswith("/deploys"):
            return self._send(201, {"id": "dep-redeploy", "status": "created"})
        self._send(404, {})

    def do_PUT(self):
        body = self._body()
        self.state["log"].append(("PUT", self.path, body))
        if "/env-vars" in self.path:
            sid = self.path.split("/services/")[1].split("/")[0]
            self.state.setdefault("env", {})[sid] = {v["key"]: v["value"] for v in body}
        self._send(200, [])

    def do_PATCH(self):
        self.state["log"].append(("PATCH", self.path, self._body()))
        self._send(200, {})


@pytest.fixture
def fake():
    Fake.state = {"services": {}, "projects": [], "log": [], "reject_runtime": False}
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}", Fake.state
    srv.shutdown()


def run(base, extra_env):
    code = (f"import scripts.deploy as d; d.RENDER='{base}/v1'; d.NEON='{base}/api/v2'; "
            "import time; time.sleep=lambda s: None; d.main()")
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update({"RENDER_API_KEY": "rk", "NEON_API_KEY": "nk", "DEMO_PASSWORD": "pw", "OPENAI_API_KEY": "ok",
                "GROQ_API_KEY": "gk", "GITHUB_REPOSITORY": "shrisu-ray-college/ai-sales-agent", "WAIT_MINUTES": "1", **extra_env})
    env = {k: v for k, v in env.items() if v is not None}                 # None in extra_env removes a variable
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)


def test_first_run_creates_neon_project_and_both_services(fake):
    base, st = fake
    r = run(base, {"BRANCH": "main"})
    assert r.returncode == 0, r.stderr
    creates = [b for m, p, *b in st["log"] if m == "POST" and p == "/v1/services"]
    assert [c[0]["name"] for c in creates] == ["sales-agent-shrisu-ray-college-api", "sales-agent-shrisu-ray-college-dashboard"]
    api = creates[0][0]
    assert api["ownerId"] == "usr-1" and api["branch"] == "main" and api["serviceDetails"]["runtime"] == "docker"
    assert api["serviceDetails"]["plan"] == "free" and api["serviceDetails"]["region"] == "singapore"
    assert api["serviceDetails"]["healthCheckPath"] == "/health" and creates[1][0]["serviceDetails"]["healthCheckPath"] == "/_stcore/health"
    vars_ = {v["key"]: v["value"] for v in api["envVars"]}
    assert vars_["DATABASE_URL"].startswith("postgresql://u:p@ep-new") and vars_["APP_ROLE"] == "api" and vars_["SEED_HISTORY"] == "1"
    dash = {v["key"]: v["value"] for v in creates[1][0]["envVars"]}
    assert dash["APP_ROLE"] == "dashboard" and dash["SCHEDULER_ENABLED"] == "0" and dash["DEMO_PASSWORD"] == "pw"
    assert st["projects"][0]["region_id"] == "aws-ap-southeast-1"
    created = [b[0] for m, p, *b in st["log"] if m == "POST" and p == "/api/v2/projects"]
    assert created[0]["project"]["org_id"] == "org-1"
    assert "https://sales-agent-shrisu-ray-college-api.onrender.com  [live]" in r.stdout


def test_second_run_updates_in_place_and_reuses_the_database(fake):
    base, st = fake
    assert run(base, {"BRANCH": "main"}).returncode == 0
    first = len(st["log"])
    r = run(base, {"BRANCH": "release"})
    assert r.returncode == 0, r.stderr
    second = st["log"][first:]
    assert not [1 for m, p, *_ in second if m == "POST" and p in ("/v1/services", "/api/v2/projects")]
    patches = [b for m, p, *b in second if m == "PATCH"]
    assert patches and all(b[0]["branch"] == "release" for b in patches)
    puts = [b for m, p, *b in st["log"] if m == "PUT"]
    assert {v["key"]: v["value"] for v in puts[0][0]}["DATABASE_URL"].startswith("postgresql://neondb_owner:pw@ep-existing")
    assert "deploy dep-redeploy: live" in r.stdout


def test_falls_back_to_env_field_and_accepts_external_database(fake):
    base, st = fake
    st["reject_runtime"] = True
    r = run(base, {"DATABASE_URL": "postgresql://x:y@db.example/sales", "SERVICE_PREFIX": "demo", "RENDER_OWNER_ID": "tea-given"})
    assert r.returncode == 0, r.stderr
    assert not any(p.startswith("/v1/owners") for m, p, *_ in st["log"])    # owner id given, no lookup
    creates = [b[0] for m, p, *b in st["log"] if m == "POST" and p == "/v1/services"]
    assert all(c["ownerId"] == "tea-given" for c in creates)
    assert [c["name"] for c in creates if "runtime" not in c["serviceDetails"]] == ["demo-api", "demo-dashboard"]
    assert all(c["serviceDetails"].get("env") == "docker" for c in creates if "runtime" not in c["serviceDetails"])
    assert not any(p.startswith("/api/v2") for m, p, *_ in st["log"])      # Neon untouched


def test_redaction_hides_connection_strings_and_keys():
    sys.path.insert(0, str(ROOT))
    from scripts import deploy
    msg = deploy.redact("POST x -> 400: url postgresql://u:secret@ep.neon.tech/db?sslmode=require key sk-abcdef123456 and gsk_zzzzzzzz9 rnd_qqqqqqqqq napi_wwwwwwwwww")
    assert "secret" not in msg and "abcdef" not in msg and "zzzz" not in msg and "qqqq" not in msg and "wwww" not in msg
    assert "<redacted>" in msg


def test_password_is_generated_once_and_then_kept(fake):
    base, st = fake
    r = run(base, {"DEMO_PASSWORD": None})
    assert r.returncode == 0, r.stderr
    assert "random one was generated" in r.stdout
    first = {v["key"]: v["value"] for v in [b for m, p, *b in st["log"] if m == "POST" and p == "/v1/services"][0][0]["envVars"]}
    assert len(first["DEMO_PASSWORD"]) >= 12 and first["DEMO_PASSWORD"] != "pw"
    r = run(base, {"DEMO_PASSWORD": None})
    assert r.returncode == 0 and "keeping the DEMO_PASSWORD" in r.stdout
    puts = [b for m, p, *b in st["log"] if m == "PUT"]
    assert all({v["key"]: v["value"] for v in b[0]}["DEMO_PASSWORD"] == first["DEMO_PASSWORD"] for b in puts)
    r = run(base, {"DEMO_PASSWORD": "chosen"})                              # an explicit secret always wins
    assert r.returncode == 0
    assert {v["key"]: v["value"] for v in [b for m, p, *b in st["log"] if m == "PUT"][-1][0]}["DEMO_PASSWORD"] == "chosen"

