"""Create or update the Neon database and the two Railway services (Free plan, no card).

Runs anywhere with internet access: a laptop, or .github/workflows/deploy-railway.yml on
GitHub's runners, which reads the keys from repository secrets. Standard library only.
Idempotent: a re-run updates variables, the branch and redeploys; it never reseeds a
database that already has leads.

Environment:
  RAILWAY_TOKEN        railway.com/account/tokens → account token ("No workspace")  (required)
  NEON_API_KEY         Neon → Account settings → API keys        (required unless DATABASE_URL is set)
  DATABASE_URL         use an existing Postgres instead of creating one on Neon
  DEEPSEEK_API_KEY, GEMINI_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, NVIDIA_API_KEY (passed to the services; chat needs the primary's)
  PUBLIC_DEMO          1 = no password: anyone can open the chat UI and the dashboard (the default in the workflow)
  DEMO_PASSWORD        basic-auth password when PUBLIC_DEMO is not 1; when unset the one already on the service
                       is kept, or a random one is generated and left ONLY in the service's Railway variables
  REPO                 github owner/name the services build from; default: $GITHUB_REPOSITORY
  BRANCH               default: $GITHUB_REF_NAME or main;  COMMIT_SHA  exact commit to deploy (optional)
  PROJECT_NAME         Railway project; default sales-agent   (services are named api and dashboard)
  RAILWAY_WORKSPACE_ID pick a workspace when the token sees several (default: the first one)
  RAILWAY_REGION       default asia-southeast1-eqsg3a (Singapore, next to Neon); "" = Railway's default
  NEON_PROJECT_NAME    Neon project to use or create; default sales-agent-<github owner>
  NEON_REGION          default aws-ap-southeast-1
  PRESEED              1 (default) seeds an empty database from this machine before the first deploy
  WAIT_MINUTES         how long to wait for the deploys (default 20; 0 = don't wait)

Railway's Free plan allows 100 API requests per hour, so the script batches its polling.
"""
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from deploy import annotate, env, fail, neon_database_url, neon_org_id, redact  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "https://backboard.railway.com/graphql/v2"
SCHEME = "https"
PORT = "8080"
FAILED = {"FAILED", "CRASHED", "REMOVED", "SKIPPED"}
LIVE = {"SUCCESS", "SLEEPING"}
calls = {"n": 0}


class GqlError(RuntimeError):
    pass


def gql(token, query, variables=None):
    """One GraphQL request. Raises GqlError for errors the API reports, RuntimeError for transport problems."""
    calls["n"] += 1
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(API, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "sales-agent-deploy"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        if e.code == 429:
            fail("Railway API rate limit reached (100 requests/hour on the Free plan); run again in an hour")
        try:                                       # a 400 with a GraphQL errors body is an API error, not a transport one
            errors = json.loads(text).get("errors")
        except ValueError:
            errors = None
        if errors:
            raise GqlError(redact("; ".join(err.get("message", "?") for err in errors))) from None
        raise RuntimeError(redact(f"Railway API {e.code}: {text[:500]}")) from None
    if data.get("errors"):
        raise GqlError(redact("; ".join(err.get("message", "?") for err in data["errors"])))
    return data.get("data") or {}


# ----------------------------------------------------------------------------- lookups
def workspace_id(token):
    given = env("RAILWAY_WORKSPACE_ID")
    if given:
        return given
    try:
        me = gql(token, "query Me { me { workspaces { id name } } }")["me"]
    except GqlError:                               # workspace tokens cannot query `me`
        return None
    spaces = me.get("workspaces") or []
    return spaces[0]["id"] if spaces else None


def find_project(token, wid, name):
    """The project called `name`; otherwise the only project there is (the Free plan allows one, and the
    user may have created it by hand under another name). None when something has to be created."""
    if wid:
        q = "query Projects($wid: String!) { projects(workspaceId: $wid) { edges { node { id name } } } }"
        data = gql(token, q, {"wid": wid})
    else:
        data = gql(token, "query Projects { projects { edges { node { id name } } } }")
    projects = [e["node"] for e in data["projects"]["edges"]]
    exact = [p for p in projects if p["name"] == name]
    chosen = exact[0] if exact else (projects[0] if len(projects) == 1 else None)
    return (chosen["id"], chosen["name"]) if chosen else (None, name)


def pick_service(existing, role):
    """Adopt a service the user created by hand: `api`, `sales-agent-api`, `my-api`… for role `api`."""
    names = sorted(existing, key=lambda n: (n.lower() != role, len(n)))
    for n in names:
        low = n.lower()
        if low == role or low.endswith(f"-{role}") or low.endswith(f"_{role}") or low.endswith(f" {role}"):
            return n, existing[n]
    return None, None


def create_project(token, wid, name):
    q = "mutation ProjectCreate($input: ProjectCreateInput!) { projectCreate(input: $input) { id } }"
    inp = {"name": name, "defaultEnvironmentName": "production"}
    if wid:
        inp["workspaceId"] = wid
    return gql(token, q, {"input": inp})["projectCreate"]["id"]


def project_layout(token, pid):
    q = ("query Project($id: String!) { project(id: $id) { environments { edges { node { id name } } } "
         "services { edges { node { id name } } } } }")
    p = gql(token, q, {"id": pid})["project"]
    envs = [e["node"] for e in p["environments"]["edges"]]
    prod = next((e for e in envs if e["name"] == "production"), envs[0] if envs else None)
    if not prod:
        fail("the Railway project has no environment")
    return prod["id"], {s["node"]["name"]: s["node"]["id"] for s in p["services"]["edges"]}


def current_variables(token, pid, eid, sid):
    q = ("query Variables($pid: String!, $eid: String!, $sid: String) "
         "{ variables(projectId: $pid, environmentId: $eid, serviceId: $sid) }")
    return gql(token, q, {"pid": pid, "eid": eid, "sid": sid})["variables"] or {}


def demo_password(token, pid, eid, services, given):
    if env("PUBLIC_DEMO") == "1":
        print("Railway: PUBLIC_DEMO=1, no password: anyone can open the chat UI and the dashboard")
        return ""
    if given:
        return given
    for name, sid in services.items():
        existing = current_variables(token, pid, eid, sid).get("DEMO_PASSWORD")
        if existing:
            print(f"Railway: keeping the DEMO_PASSWORD already set on {name}")
            return existing
    pw = secrets.token_urlsafe(9)
    msg = ("DEMO_PASSWORD was not provided, so a random one was generated and stored on the Railway services. "
           "Read it under the api service → Variables on railway.com, or set the DEMO_PASSWORD secret and redeploy.")
    print(msg)
    annotate("warning", msg, "demo password generated")
    return pw


# ----------------------------------------------------------------------------- services
def create_service(token, pid, name, repo, branch):
    q = "mutation ServiceCreate($input: ServiceCreateInput!) { serviceCreate(input: $input) { id } }"
    try:
        return gql(token, q, {"input": {"projectId": pid, "name": name, "source": {"repo": repo}, "branch": branch}})["serviceCreate"]["id"]
    except GqlError as e:
        text = str(e).lower()
        if "repo" in text or "github" in text or "authoriz" in text or "permission" in text:
            fail(f"Railway cannot read github.com/{repo}: install the Railway GitHub App for this repository "
                 f"(railway.com → New Project → GitHub Repo → Configure GitHub App), then run again. API said: {e}")
        raise


def connect_branch(token, sid, repo, branch):
    q = "mutation ServiceConnect($id: String!, $input: ServiceConnectInput!) { serviceConnect(id: $id, input: $input) { id } }"
    gql(token, q, {"id": sid, "input": {"repo": repo, "branch": branch}})


def configure_instance(token, sid, eid, health_path, region):
    q = ("mutation InstanceUpdate($sid: String!, $eid: String!, $input: ServiceInstanceUpdateInput!) "
         "{ serviceInstanceUpdate(serviceId: $sid, environmentId: $eid, input: $input) }")
    # No builder field: Railway builds from the Dockerfile whenever one is at the root (the Builder enum only
    # names the buildpacks). dockerfilePath pins it explicitly.
    full = {"dockerfilePath": "Dockerfile", "healthcheckPath": health_path, "healthcheckTimeout": 600,
            "restartPolicyType": "ON_FAILURE", "restartPolicyMaxRetries": 3, "sleepApplication": True}
    attempts = ([{**full, "region": region}] if region else []) + [full, {"healthcheckPath": health_path}]
    last = None
    for inp in attempts:
        try:
            gql(token, q, {"sid": sid, "eid": eid, "input": inp})
            return inp
        except GqlError as e:                      # an unknown field or a plan limit: try the smaller shape
            last = e
            print(f"    settings {sorted(inp)} rejected ({e}); retrying with fewer")
    raise last


def set_variables(token, pid, eid, sid, variables):
    q = "mutation Vars($input: VariableCollectionUpsertInput!) { variableCollectionUpsert(input: $input) }"
    base = {"projectId": pid, "environmentId": eid, "serviceId": sid, "variables": variables}
    try:
        gql(token, q, {"input": {**base, "skipDeploys": True}})
    except GqlError:
        gql(token, q, {"input": base})


def ensure_domain(token, pid, eid, sid):
    """(domain, target port). An existing domain is kept as is, including the port the user chose for it."""
    q = ("query Domains($pid: String!, $eid: String!, $sid: String!) "
         "{ domains(projectId: $pid, environmentId: $eid, serviceId: $sid) { serviceDomains { domain targetPort } } }")
    found = gql(token, q, {"pid": pid, "eid": eid, "sid": sid})["domains"]["serviceDomains"]
    if found:
        return found[0]["domain"], found[0].get("targetPort")
    q = "mutation DomainCreate($input: ServiceDomainCreateInput!) { serviceDomainCreate(input: $input) { domain } }"
    try:
        return gql(token, q, {"input": {"serviceId": sid, "environmentId": eid, "targetPort": int(PORT)}})["serviceDomainCreate"]["domain"], int(PORT)
    except GqlError:
        return gql(token, q, {"input": {"serviceId": sid, "environmentId": eid}})["serviceDomainCreate"]["domain"], None


def deploy(token, sid, eid, commit):
    q = ("mutation Deploy($sid: String!, $eid: String!, $sha: String) "
         "{ serviceInstanceDeployV2(serviceId: $sid, environmentId: $eid, commitSha: $sha) }")
    if commit:
        try:
            return gql(token, q, {"sid": sid, "eid": eid, "sha": commit})["serviceInstanceDeployV2"]
        except GqlError as e:
            print(f"    deploy of {commit[:10]} refused ({e}); deploying the branch head instead")
    return gql(token, q, {"sid": sid, "eid": eid})["serviceInstanceDeployV2"]


def statuses(token, deployments):
    fields = " ".join(f'd{i}: deployment(id: "{d}") {{ status }}' for i, d in enumerate(deployments))
    data = gql(token, f"query Deployments {{ {fields} }}")
    return [(data.get(f"d{i}") or {}).get("status") for i in range(len(deployments))]


def log_tail(token, deployment_id, n=25):
    q = ("query Logs($id: String!, $n: Int) { buildLogs(deploymentId: $id, limit: $n) { message } "
         "deploymentLogs(deploymentId: $id, limit: $n) { message } }")
    try:
        data = gql(token, q, {"id": deployment_id, "n": n})
    except (GqlError, RuntimeError) as e:
        return [f"(logs unavailable: {e})"]
    lines = [x["message"] for x in (data.get("buildLogs") or [])[-n:]] + \
            [x["message"] for x in (data.get("deploymentLogs") or [])[-n:]]
    return [redact(line) for line in lines if line.strip()]


def wait_all(token, pending, minutes):
    """pending: {name: deployment_id}. Returns {name: final status}. One API request per poll for all services."""
    deadline = time.time() + minutes * 60
    seen, final = {}, {}
    while pending and time.time() < deadline:
        names = list(pending)
        for name, status in zip(names, statuses(token, [pending[n] for n in names])):
            if seen.get(name) != status:
                seen[name] = status
                print(f"    {name}: {status}")
            if status in LIVE or status in FAILED:
                final[name] = status
                pending.pop(name)
        if pending:
            time.sleep(45)
    for name in pending:
        final[name] = "TIMEOUT"
    return final


def http_ok(url, tries=12, pause=15):
    """The app answers after the container is up (and after a sleeping service wakes)."""
    for _ in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sales-agent-deploy"}), timeout=30) as r:
                if r.status < 400:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(pause)
    return False


def preseed(database_url):
    """Seed an empty database from here (fast and without the service's health-check clock running)."""
    code = (
        "from sqlalchemy import select, func\n"
        "from app.db import init_db, session_scope\n"
        "from app.models import Lead\n"
        "init_db()\n"
        "with session_scope() as s:\n"
        "    n = s.scalar(select(func.count()).select_from(Lead))\n"
        "if n:\n"
        "    print(f'database already has {n} leads; not reseeding')\n"
        "else:\n"
        "    import seed\n"
        "    seed.main(history=True)\n")
    run_env = {**os.environ, "DATABASE_URL": database_url, "PYTHONPATH": ROOT}
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=run_env, capture_output=True, text=True, timeout=1500)
    out = (r.stdout + r.stderr).strip().splitlines()
    print("Seed: " + (out[-1] if out else f"exit {r.returncode}"))
    if r.returncode:
        fail("seeding the database failed: " + " | ".join(out[-6:]))


# ----------------------------------------------------------------------------- main
def main():
    token = env("RAILWAY_TOKEN", required=True)
    repo_slug = env("REPO", env("GITHUB_REPOSITORY", "shrisu-ray-college/ai-sales-agent"))
    branch = env("BRANCH", env("GITHUB_REF_NAME", "main"))
    commit = env("COMMIT_SHA")
    project_name = env("PROJECT_NAME", "sales-agent")
    region = os.environ.get("RAILWAY_REGION", "asia-southeast1-eqsg3a")
    owner = repo_slug.split("/")[0].lower()

    database_url = env("DATABASE_URL")
    if not database_url:
        neon_key = env("NEON_API_KEY", required=True)
        database_url = neon_database_url(neon_key, env("NEON_PROJECT_NAME", f"sales-agent-{owner}"),
                                         env("NEON_REGION", "aws-ap-southeast-1"), neon_org_id(neon_key, env("NEON_ORG_ID")))

    wid = workspace_id(token)
    pid, project_name = find_project(token, wid, project_name)
    if pid:
        print(f"Railway: project {project_name} ({pid})")
    else:
        pid = create_project(token, wid, project_name)
        print(f"Railway: created project {project_name} ({pid})")
    eid, existing = project_layout(token, pid)
    password = demo_password(token, pid, eid, existing, env("DEMO_PASSWORD"))

    if env("PRESEED", "1") != "0":
        preseed(database_url)

    common = {"DATABASE_URL": database_url, "DEMO_PASSWORD": password, "PYTHONUNBUFFERED": "1",
              "GEMINI_API_KEY": env("GEMINI_API_KEY", ""), "GROQ_API_KEY": env("GROQ_API_KEY", ""),
              "OPENAI_API_KEY": env("OPENAI_API_KEY", ""), "NVIDIA_API_KEY": env("NVIDIA_API_KEY", ""),
              "DEEPSEEK_API_KEY": env("DEEPSEEK_API_KEY", "")}
    specs = [
        ("api", {**common, "APP_ROLE": "api", "SEED_IF_EMPTY": "1", "SEED_HISTORY": "1"}, "/health"),
        ("dashboard", {**common, "APP_ROLE": "dashboard", "SCHEDULER_ENABLED": "0"}, "/_stcore/health"),
    ]
    urls, started, ready = {}, {}, []
    for role, variables, health in specs:            # services and domains first: each service's variables name both URLs
        name, sid = pick_service(existing, role)
        if sid:
            connect_branch(token, sid, repo_slug, branch)
            print(f"Railway: {name} ({sid}) follows {repo_slug}@{branch}")
        else:
            name, sid = role, create_service(token, pid, role, repo_slug, branch)
            print(f"Railway: created {name} ({sid}) from {repo_slug}@{branch}")
        applied = configure_instance(token, sid, eid, health, region)
        domain, port = ensure_domain(token, pid, eid, sid)
        urls[role] = f"{SCHEME}://{domain}"
        ready.append((role, sid, variables, port, applied))
    for role, sid, variables, port, applied in ready:
        # payment links and the About panel's links; a fixed-port domain means the app must listen on that port
        variables = {**variables, "PUBLIC_BASE_URL": urls["api"], "DASHBOARD_URL": urls["dashboard"]}
        if port:
            variables = {**variables, "PORT": str(port)}
        set_variables(token, pid, eid, sid, variables)   # otherwise Railway injects PORT and routes to it
        started[role] = deploy(token, sid, eid, commit)
        print(f"    {role}: settings {sorted(applied)}; port {port or 'injected by Railway'}; deployment {started[role]}")

    minutes = int(env("WAIT_MINUTES", "20"))
    results = {}
    if minutes:
        print("Waiting for Railway:")
        final = wait_all(token, dict(started), minutes)
        for name, status in final.items():
            if status in LIVE:
                path = "/health" if name == "api" else "/_stcore/health"
                results[name] = http_ok(urls[name] + path)
                if not results[name]:
                    print(f"    {name}: deployment is {status} but {path} did not answer")
            else:
                results[name] = False
                if status in FAILED:
                    tail = log_tail(token, started[name])
                    print(f"    {name} {status}; last log lines:\n      " + "\n      ".join(tail))
                    annotate("error", f"{name} deployment {status}. Last log lines: " + " | ".join(tail[-12:]), f"{name} failed")

    print("\n== Live URLs ==")
    lines = []
    for name, url in urls.items():
        state = {True: "live", False: "FAILED (see the deployment logs on railway.com)"}.get(results.get(name), "deploying")
        lines.append(f"{name}: {url}  [{state}]")
        print(lines[-1])
    print(f"({calls['n']} Railway API requests)")
    annotate("notice", "; ".join(lines), "Live URLs")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Deployed to Railway\n\n" + "\n".join(f"- **{n}**: {u}" for n, u in urls.items()) + "\n")
    if any(v is False for v in results.values()):
        fail("a Railway deployment did not come up; see the annotations above")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:                      # noqa: BLE001 - surface anything as an annotation
        fail(f"{type(exc).__name__}: {exc}")
