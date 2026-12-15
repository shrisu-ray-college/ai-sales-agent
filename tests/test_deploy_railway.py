"""scripts/deploy_railway.py against a fake Railway GraphQL API (+ the fake Neon from test_deploy_script)."""
import json
import os
import re
import subprocess
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

from tests.test_deploy_script import Fake

ROOT = Path(__file__).resolve().parents[1]


class RailwayFake(Fake):
    """POST /graphql/v2 dispatches on the operation name; GET /health and /_stcore/health play the live app."""

    def do_GET(self):
        if self.path in ("/health", "/_stcore/health"):
            self.state["log"].append(("GET", self.path))
            return self._send(200, {"ok": True})
        return super().do_GET()

    def do_POST(self):
        if self.path != "/graphql/v2":
            return super().do_POST()
        body = self._body()
        st = self.state
        op = re.match(r"\s*(query|mutation)\s+(\w+)", body["query"]).group(2)
        v = body.get("variables") or {}
        st["log"].append(("GQL", op, v))
        if self.headers.get("Authorization") != "Bearer rt":
            return self._send(200, {"errors": [{"message": "Not Authorized"}]})
        handler = getattr(self, "op_" + op)
        out = handler(st, v, body["query"])
        return self._send(out.pop("_status", 200), out)        # input validation errors come back as HTTP 400, like the real API

    # --- operations ---------------------------------------------------------
    def op_Me(self, st, v, q):
        return {"data": {"me": {"workspaces": [{"id": "ws-1", "name": "personal"}]}}}

    def op_Projects(self, st, v, q):
        return {"data": {"projects": {"edges": [{"node": {"id": p["id"], "name": p["name"]}} for p in st["rw_projects"]]}}}

    def op_ProjectCreate(self, st, v, q):
        p = {"id": f"proj-{len(st['rw_projects']) + 1}", "name": v["input"]["name"], "env": "env-prod", "services": {}}
        st["rw_projects"].append(p)
        return {"data": {"projectCreate": {"id": p["id"]}}}

    def _project(self, st, pid):
        return next(p for p in st["rw_projects"] if p["id"] == pid)

    def op_Project(self, st, v, q):
        p = self._project(st, v["id"])
        return {"data": {"project": {"environments": {"edges": [{"node": {"id": p["env"], "name": "production"}}]},
                                     "services": {"edges": [{"node": {"id": sid, "name": n}} for n, sid in p["services"].items()]}}}}

    def op_Variables(self, st, v, q):
        return {"data": {"variables": st["rw_vars"].get(v["sid"], {})}}

    def op_ServiceCreate(self, st, v, q):
        inp = v["input"]
        if st.get("no_github"):
            return {"errors": [{"message": "Repo not found or you do not have permission to access it"}]}
        p = self._project(st, inp["projectId"])
        sid = f"svc-{len(st['rw_vars']) + 1}"
        p["services"][inp["name"]] = sid
        st["rw_vars"][sid] = {}
        st["rw_source"][sid] = (inp["source"]["repo"], inp.get("branch"))
        return {"data": {"serviceCreate": {"id": sid}}}

    def op_ServiceConnect(self, st, v, q):
        st["rw_source"][v["id"]] = (v["input"]["repo"], v["input"]["branch"])
        return {"data": {"serviceConnect": {"id": v["id"]}}}

    def op_InstanceUpdate(self, st, v, q):
        bad = [k for k in v["input"] if k in st.get("reject_fields", ())]
        if bad:
            return {"errors": [{"message": f'Field "{bad[0]}" is not defined by type "ServiceInstanceUpdateInput".'}], "_status": 400}
        st["rw_settings"][v["sid"]] = v["input"]
        return {"data": {"serviceInstanceUpdate": True}}

    def op_Vars(self, st, v, q):
        inp = v["input"]
        if "skipDeploys" in inp and "skipDeploys" in st.get("reject_fields", ()):
            return {"errors": [{"message": 'Field "skipDeploys" is not defined'}]}
        st["rw_vars"][inp["serviceId"]].update(inp["variables"])
        return {"data": {"variableCollectionUpsert": True}}

    def op_Domains(self, st, v, q):
        d = st["rw_domains"].get(v["sid"])
        return {"data": {"domains": {"serviceDomains": [{"domain": d, "targetPort": st["rw_ports"].get(v["sid"])}] if d else []}}}

    def op_DomainCreate(self, st, v, q):
        host = self.headers["Host"]
        st["rw_domains"][v["input"]["serviceId"]] = host           # the fake app lives on the same socket
        st["rw_ports"][v["input"]["serviceId"]] = v["input"].get("targetPort")
        return {"data": {"serviceDomainCreate": {"domain": host}}}

    def op_Deploy(self, st, v, q):
        if v.get("sha") and st.get("unknown_sha"):
            return {"errors": [{"message": "Commit not found"}]}
        dep = f"dep-{len(st['rw_deploys']) + 1}"
        st["rw_deploys"][dep] = {"polls": 0, "service": v["sid"], "sha": v.get("sha")}
        return {"data": {"serviceInstanceDeployV2": dep}}

    def op_Deployments(self, st, v, q):
        out = {}
        for i, dep in enumerate(re.findall(r'deployment\(id: "([^"]+)"\)', q)):
            d = st["rw_deploys"][dep]
            d["polls"] += 1
            final = st.get("final_status", "SUCCESS")
            out[f"d{i}"] = {"status": "BUILDING" if d["polls"] == 1 else final}
        return {"data": out}

    def op_Logs(self, st, v, q):
        return {"data": {"buildLogs": [{"message": "Step 5/7 : RUN pip install"}],
                         "deploymentLogs": [{"message": "psycopg.OperationalError: connection to postgresql://u:pw@db failed"}]}}


@pytest.fixture
def fake():
    RailwayFake.state = {"services": {}, "projects": [], "log": [], "reject_runtime": False,
                         "rw_projects": [], "rw_vars": {}, "rw_source": {}, "rw_settings": {}, "rw_domains": {}, "rw_ports": {}, "rw_deploys": {}}
    srv = HTTPServer(("127.0.0.1", 0), RailwayFake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", RailwayFake.state
    srv.shutdown()


def run(base, extra_env):
    code = (f"import scripts.deploy_railway as d; import deploy as r; d.API='{base}/graphql/v2'; d.SCHEME='http'; "
            f"r.NEON='{base}/api/v2'; import time; time.sleep=lambda s: None; d.main()")   # deploy_railway puts scripts/ on sys.path
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update({"RAILWAY_TOKEN": "rt", "NEON_API_KEY": "nk", "DEMO_PASSWORD": "pw", "GEMINI_API_KEY": "gm", "GROQ_API_KEY": "",
                "GITHUB_REPOSITORY": "shrisu-ray-college/ai-sales-agent", "WAIT_MINUTES": "1", "PRESEED": "0", **extra_env})
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)


def ops(st, name):
    return [v for kind, op, *rest in st["log"] if kind == "GQL" and op == name for v in rest]


def test_first_run_creates_project_services_domains_and_waits(fake):
    base, st = fake
    r = run(base, {"BRANCH": "main", "COMMIT_SHA": "abc123"})
    assert r.returncode == 0, r.stderr + r.stdout
    assert [p["name"] for p in st["rw_projects"]] == ["sales-agent"]
    assert ops(st, "ProjectCreate")[0]["input"] == {"name": "sales-agent", "defaultEnvironmentName": "production", "workspaceId": "ws-1"}
    assert list(st["rw_source"].values()) == [("shrisu-ray-college/ai-sales-agent", "main")] * 2
    api_sid, dash_sid = st["rw_projects"][0]["services"]["api"], st["rw_projects"][0]["services"]["dashboard"]
    assert st["rw_settings"][api_sid]["healthcheckPath"] == "/health" and st["rw_settings"][api_sid]["region"] == "asia-southeast1-eqsg3a"
    assert st["rw_settings"][api_sid]["dockerfilePath"] == "Dockerfile" and "builder" not in st["rw_settings"][api_sid]
    assert st["rw_settings"][dash_sid]["healthcheckPath"] == "/_stcore/health"
    api_vars, dash_vars = st["rw_vars"][api_sid], st["rw_vars"][dash_sid]
    assert api_vars["DATABASE_URL"].startswith("postgresql://u:p@ep-new") and api_vars["APP_ROLE"] == "api" and api_vars["SEED_HISTORY"] == "1"
    assert dash_vars["APP_ROLE"] == "dashboard" and dash_vars["SCHEDULER_ENABLED"] == "0" and dash_vars["DEMO_PASSWORD"] == "pw"
    assert api_vars["PORT"] == "8080" and ops(st, "DomainCreate")[0]["input"]["targetPort"] == 8080
    # both services know both public URLs: payment links point at the api, the About panel links to the dashboard
    assert api_vars["PUBLIC_BASE_URL"].startswith("http://127.0.0.1:") and api_vars["PUBLIC_BASE_URL"] == dash_vars["PUBLIC_BASE_URL"]
    assert dash_vars["DASHBOARD_URL"].startswith("http://127.0.0.1:") and api_vars["DASHBOARD_URL"] == dash_vars["DASHBOARD_URL"]
    assert all(d["sha"] == "abc123" for d in st["rw_deploys"].values())
    assert all(d["polls"] == 2 for d in st["rw_deploys"].values())            # one request per poll for both services
    assert ("GET", "/health") in st["log"] and ("GET", "/_stcore/health") in st["log"]
    assert "api: http://127.0.0.1" in r.stdout and "[live]" in r.stdout
    assert st["projects"][0]["name"] == "sales-agent-shrisu-ray-college"       # Neon project reused across deploy scripts
    gql_calls = len([1 for kind, *_ in st["log"] if kind == "GQL"])
    assert gql_calls <= 24, gql_calls                                            # well inside Railway's 100/hour


def test_second_run_updates_in_place_and_keeps_the_password(fake):
    base, st = fake
    assert run(base, {"BRANCH": "main", "DEMO_PASSWORD": None}).returncode == 0
    first_pw = st["rw_vars"][st["rw_projects"][0]["services"]["api"]]["DEMO_PASSWORD"]
    assert len(first_pw) >= 12
    first = len(st["log"])
    r = run(base, {"BRANCH": "release", "DEMO_PASSWORD": None})
    assert r.returncode == 0, r.stderr + r.stdout
    later = st["log"][first:]
    assert not [1 for kind, op, *_ in later if op in ("ProjectCreate", "ServiceCreate", "DomainCreate")]
    assert [v["input"]["branch"] for kind, op, *rest in later if op == "ServiceConnect" for v in rest] == ["release", "release"]
    assert all(vars_["DEMO_PASSWORD"] == first_pw for vars_ in st["rw_vars"].values())
    assert "keeping the DEMO_PASSWORD" in r.stdout
    # a public demo clears the password on both services, whatever was there or given
    r = run(base, {"BRANCH": "release", "PUBLIC_DEMO": "1"})
    assert r.returncode == 0, r.stderr + r.stdout
    assert all(vars_["DEMO_PASSWORD"] == "" for vars_ in st["rw_vars"].values()) and "PUBLIC_DEMO=1" in r.stdout


def test_unknown_fields_and_commit_fall_back(fake):
    base, st = fake
    st["reject_fields"] = ("region", "skipDeploys")
    st["unknown_sha"] = True
    r = run(base, {"COMMIT_SHA": "deadbeef", "DATABASE_URL": "postgresql://x:y@db.example/sales"})
    assert r.returncode == 0, r.stderr + r.stdout
    settings = list(st["rw_settings"].values())
    assert settings and all("region" not in s and s["dockerfilePath"] == "Dockerfile" for s in settings)
    assert all(d["sha"] is None for d in st["rw_deploys"].values())
    assert not [1 for kind, op, *_ in st["log"] if kind == "POST" and op == "/api/v2/projects"]   # external DB: Neon untouched


def test_failed_deployment_reports_log_tail_and_exits_nonzero(fake):
    base, st = fake
    st["final_status"] = "CRASHED"
    r = run(base, {"DATABASE_URL": "postgresql://x:y@db.example/sales"})
    assert r.returncode == 1
    assert "CRASHED" in r.stdout and "RUN pip install" in r.stdout
    assert "postgresql://<redacted>" in r.stdout and "u:pw@db" not in r.stdout


def test_missing_github_app_gives_an_actionable_message(fake):
    base, st = fake
    st["no_github"] = True
    r = run(base, {"DATABASE_URL": "postgresql://x:y@db.example/sales"})
    assert r.returncode == 1
    assert "Configure GitHub App" in r.stderr


def test_adopts_a_hand_made_project_and_services(fake):
    """The user clicked through Railway's UI first: one project with its own name, services named
    sales-agent-api / sales-agent-dashboard, domains already generated on port 8000."""
    base, st = fake
    st["rw_projects"].append({"id": "proj-9", "name": "ai-sales-agent", "env": "env-prod",
                              "services": {"sales-agent-dashboard": "svc-d", "sales-agent-api": "svc-a"}})
    st["rw_vars"].update({"svc-a": {}, "svc-d": {}})
    st["rw_domains"].update({"svc-a": "api.example", "svc-d": "dash.example"})
    st["rw_ports"].update({"svc-a": 8000, "svc-d": 8000})
    r = run(base, {"DATABASE_URL": "postgresql://x:y@db.example/sales", "WAIT_MINUTES": "0"})
    assert r.returncode == 0, r.stderr + r.stdout
    assert not [1 for kind, op, *_ in st["log"] if op in ("ProjectCreate", "ServiceCreate", "DomainCreate")]
    assert len(st["rw_projects"]) == 1 and set(st["rw_projects"][0]["services"]) == {"sales-agent-dashboard", "sales-agent-api"}
    assert st["rw_vars"]["svc-a"]["APP_ROLE"] == "api" and st["rw_vars"]["svc-d"]["APP_ROLE"] == "dashboard"
    assert st["rw_vars"]["svc-a"]["PORT"] == "8000" and st["rw_settings"]["svc-d"]["healthcheckPath"] == "/_stcore/health"
    assert "api: http://api.example" in r.stdout and "dashboard: http://dash.example" in r.stdout

