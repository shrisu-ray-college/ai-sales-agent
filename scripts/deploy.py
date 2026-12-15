"""Create or update the Neon database and the two Render services from the command line.

Runs anywhere with internet access: a laptop, or the GitHub Actions workflow in
.github/workflows/deploy.yml (which reads the keys from repository secrets). Standard
library only. Idempotent: re-running updates env vars and the branch and redeploys.

Environment:
  RENDER_API_KEY      Render → Account settings → API Keys                  (required)
  NEON_API_KEY        Neon → Account settings → API keys                    (required unless DATABASE_URL is set)
  DATABASE_URL        use an existing Postgres instead of creating one on Neon
  GEMINI_API_KEY, GROQ_API_KEY, DEEPSEEK_API_KEY, OPENAI_API_KEY, NVIDIA_API_KEY (passed to the services; chat needs the primary's)
  DEMO_PASSWORD        basic-auth password; when unset the existing one on the service is kept,
                       or a random one is generated and left ONLY in the service's Render environment
  REPO_URL            default: https://github.com/$GITHUB_REPOSITORY
  BRANCH              branch Render builds; default: $GITHUB_REF_NAME or main
  SERVICE_PREFIX      default: sales-agent-<github owner>  (onrender.com names must be unique)
  RENDER_REGION       default singapore;  NEON_REGION default aws-ap-southeast-1
  RENDER_OWNER_EMAIL  pick a Render workspace by owner email when there are several
  RENDER_OWNER_ID     skip the owners lookup (usr-… or tea-… id, shown in the Render dashboard URL)
  NEON_ORG_ID         Neon organization; default: the first one the key can list
  NEON_PROJECT_NAME   Neon project to use or create; default: SERVICE_PREFIX
  WAIT_MINUTES        how long to wait for the first deploy to go live (default 20; 0 = don't wait)
"""
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

for _stream in (sys.stdout, sys.stderr):          # some consoles (Windows cp1252) cannot print arrows or accents
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

RENDER = "https://api.render.com/v1"
NEON = "https://console.neon.tech/api/v2"
IN_ACTIONS = bool(os.environ.get("GITHUB_ACTIONS"))


def redact(text):
    """Never let a connection string or key through to logs or annotations."""
    text = re.sub(r"postgres(ql)?://[^\s'\"]+", "postgresql://<redacted>", str(text))
    return re.sub(r"(sk-|gsk_|rnd_|napi_)[A-Za-z0-9_-]{6,}", r"\1<redacted>", text)


def annotate(kind, message, title=None):
    """GitHub workflow command: shows up as a check-run annotation, readable through the API."""
    if IN_ACTIONS:
        head = f"::{kind} title={title}::" if title else f"::{kind}::"
        print(head + redact(message).replace("\n", "%0A"))


def fail(message):
    annotate("error", message, "deploy failed")
    sys.exit(redact(message))


def env(name, default=None, required=False):
    v = os.environ.get(name) or default
    if required and not v:
        fail(f"missing {name} (add it as a repository secret or environment variable)")
    return v


def call(method, url, token, body=None, ok=(200, 201, 202)):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode()
            return r.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        if e.code in ok:
            return e.code, (json.loads(text) if text else None)
        raise RuntimeError(redact(f"{method} {url} -> {e.code}: {text[:600]}")) from None


# ----------------------------------------------------------------------------- Neon
def neon_org_id(key, given=None):
    """Neon accounts keep projects inside an organization, and the API then requires its id."""
    if given:
        return given
    try:
        _, data = call("GET", f"{NEON}/users/me/organizations", key)
    except RuntimeError as e:          # e.g. an organization-scoped key, which needs no org_id
        print(f"Neon: could not list organizations, continuing without one ({e})")
        return None
    orgs = (data or {}).get("organizations") or []
    if orgs:
        print(f"Neon: using organization {orgs[0].get('name')} ({orgs[0]['id']})")
        return orgs[0]["id"]
    return None


def neon_database_url(key, name, region, org_id=None):
    """Find the Neon project called `name` or create it; return a direct (non-pooled) connection string."""
    query = {"limit": 200, **({"org_id": org_id} if org_id else {})}
    _, data = call("GET", f"{NEON}/projects?{urllib.parse.urlencode(query)}", key)
    for p in data.get("projects", []):
        if p["name"] == name:
            print(f"Neon: project {name} exists ({p['id']}, {p['region_id']})")
            return existing_neon_uri(key, p["id"])
    project = {"name": name, "region_id": region, "pg_version": 16, **({"org_id": org_id} if org_id else {})}
    _, data = call("POST", f"{NEON}/projects", key, {"project": project})
    print(f"Neon: created project {name} ({data['project']['id']}, {region})")
    return data["connection_uris"][0]["connection_uri"]


def existing_neon_uri(key, project_id):
    _, b = call("GET", f"{NEON}/projects/{project_id}/branches", key)
    branch = next((x for x in b["branches"] if x.get("default") or x.get("primary")), b["branches"][0])
    _, d = call("GET", f"{NEON}/projects/{project_id}/branches/{branch['id']}/databases", key)
    db = next((x for x in d["databases"] if x["name"] == "neondb"), d["databases"][0])
    q = urllib.parse.urlencode({"branch_id": branch["id"], "database_name": db["name"], "role_name": db["owner_name"], "pooled": "false"})
    _, u = call("GET", f"{NEON}/projects/{project_id}/connection_uri?{q}", key)
    return u["uri"]


# ----------------------------------------------------------------------------- Render
def render_owner(key, email=None):
    _, data = call("GET", f"{RENDER}/owners?limit=50", key)
    owners = [x["owner"] for x in data]
    if email:
        owners = [o for o in owners if o.get("email") == email] or owners
    if not owners:
        sys.exit("Render: no workspace visible to this API key")
    users = [o for o in owners if o.get("type") == "user"]
    return (users or owners)[0]


def find_service(key, name):
    _, data = call("GET", f"{RENDER}/services?{urllib.parse.urlencode({'name': name, 'limit': 20})}", key)
    for x in data or []:
        if x["service"]["name"] == name:
            return x["service"]
    return None


def create_service(key, owner_id, name, repo, branch, region, env_vars, health_path, runtime_key="runtime"):
    body = {
        "type": "web_service", "name": name, "ownerId": owner_id, "repo": repo, "branch": branch, "autoDeploy": "yes",
        "envVars": [{"key": k, "value": v} for k, v in env_vars.items()],
        "serviceDetails": {
            runtime_key: "docker", "plan": "free", "region": region, "numInstances": 1, "healthCheckPath": health_path,
            "envSpecificDetails": {"dockerfilePath": "./Dockerfile", "dockerContext": "."},
            "pullRequestPreviewsEnabled": "no",
        },
    }
    try:
        _, data = call("POST", f"{RENDER}/services", key, body)
    except RuntimeError as e:
        if runtime_key == "runtime" and "400" in str(e):          # older API spelling of the same field
            return create_service(key, owner_id, name, repo, branch, region, env_vars, health_path, runtime_key="env")
        raise
    return data["service"], data.get("deployId")


def service_env(key, service_id):
    """Current environment of a service as a dict (Render returns plain values for non-secret-file vars)."""
    _, data = call("GET", f"{RENDER}/services/{service_id}/env-vars?limit=100", key)
    return {x["envVar"]["key"]: x["envVar"].get("value", "") for x in data or [] if "envVar" in x}


def demo_password(key, services, given):
    """Keep what the user gave, else whatever is already on a service, else mint one and tell the user where it is."""
    if given:
        return given
    for name in services:
        svc = find_service(key, name)
        existing = service_env(key, svc["id"]).get("DEMO_PASSWORD") if svc else ""
        if existing:
            print(f"Render: keeping the DEMO_PASSWORD already set on {name}")
            return existing
    pw = secrets.token_urlsafe(9)
    msg = (f"DEMO_PASSWORD was not provided, so a random one was generated and stored on the Render services. "
           f"Read it under {services[0]} -> Environment on dashboard.render.com, or set the DEMO_PASSWORD secret and redeploy.")
    print(msg)
    annotate("warning", msg, "demo password generated")
    return pw


def update_service(key, service, branch, env_vars):
    call("PATCH", f"{RENDER}/services/{service['id']}", key, {"branch": branch, "autoDeploy": "yes"})
    call("PUT", f"{RENDER}/services/{service['id']}/env-vars", key, [{"key": k, "value": v} for k, v in env_vars.items()])
    _, dep = call("POST", f"{RENDER}/services/{service['id']}/deploys", key, {"clearCache": "do_not_clear"})
    return dep["id"]


def wait_live(key, service_id, deploy_id, minutes):
    deadline = time.time() + minutes * 60
    status = None
    while time.time() < deadline:
        _, dep = call("GET", f"{RENDER}/services/{service_id}/deploys/{deploy_id}", key)
        if dep["status"] != status:
            status = dep["status"]
            print(f"    deploy {deploy_id}: {status}")
        if status == "live":
            return True
        if status in ("build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"):
            return False
        time.sleep(20)
    print("    still deploying; check the Render dashboard")
    return None


def main():
    render_key = env("RENDER_API_KEY", required=True)
    repo_slug = env("GITHUB_REPOSITORY", "shrisu-ray-college/ai-sales-agent")
    repo = env("REPO_URL", f"https://github.com/{repo_slug}")
    branch = env("BRANCH", env("GITHUB_REF_NAME", "main"))
    prefix = env("SERVICE_PREFIX", f"sales-agent-{repo_slug.split('/')[0]}".lower())
    region = env("RENDER_REGION", "singapore")
    password = demo_password(render_key, [f"{prefix}-api", f"{prefix}-dashboard"], env("DEMO_PASSWORD"))

    database_url = env("DATABASE_URL")
    if not database_url:
        neon_key = env("NEON_API_KEY", required=True)
        database_url = neon_database_url(neon_key, env("NEON_PROJECT_NAME", prefix), env("NEON_REGION", "aws-ap-southeast-1"),
                                         neon_org_id(neon_key, env("NEON_ORG_ID")))
    common = {"DATABASE_URL": database_url, "DEMO_PASSWORD": password,
              "GEMINI_API_KEY": env("GEMINI_API_KEY", ""), "GROQ_API_KEY": env("GROQ_API_KEY", ""),
              "DEEPSEEK_API_KEY": env("DEEPSEEK_API_KEY", ""),
              "OPENAI_API_KEY": env("OPENAI_API_KEY", ""), "NVIDIA_API_KEY": env("NVIDIA_API_KEY", ""), "PYTHONUNBUFFERED": "1"}
    services = [
        (f"{prefix}-api", {**common, "APP_ROLE": "api", "SEED_IF_EMPTY": "1", "SEED_HISTORY": "1"}, "/health"),
        (f"{prefix}-dashboard", {**common, "APP_ROLE": "dashboard", "SCHEDULER_ENABLED": "0"}, "/_stcore/health"),
    ]

    owner = {"id": env("RENDER_OWNER_ID")} if env("RENDER_OWNER_ID") else render_owner(render_key, env("RENDER_OWNER_EMAIL"))
    print(f"Render: workspace {owner.get('name') or owner.get('email') or owner['id']} ({owner['id']}), repo {repo} @ {branch}")
    urls = {}
    deploys = []
    for name, vars_, health in services:
        svc = find_service(render_key, name)
        if svc:
            dep = update_service(render_key, svc, branch, vars_)
            print(f"Render: updated {name} ({svc['id']}), deploy {dep}")
        else:
            svc, dep = create_service(render_key, owner["id"], name, repo, branch, region, vars_, health)
            print(f"Render: created {name} ({svc['id']}), deploy {dep}")
        urls[name] = svc.get("serviceDetails", {}).get("url") or f"https://{name}.onrender.com"
        deploys.append((name, svc["id"], dep))

    minutes = int(env("WAIT_MINUTES", "20"))
    results = {}
    if minutes:
        for name, sid, dep in deploys:
            if dep:
                print(f"Waiting for {name}:")
                results[name] = wait_live(render_key, sid, dep, minutes)

    print("\n== Live URLs ==")
    lines = []
    for name, url in urls.items():
        state = {True: "live", False: "FAILED (see Render logs)", None: "deploying"}.get(results.get(name), "deploying")
        lines.append(f"{name}: {url}  [{state}]")
        print(lines[-1])
    annotate("notice", "; ".join(lines), "Live URLs")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Deployed\n\n" + "\n".join(f"- **{n}**: {u}" for n, u in urls.items()) + "\n")
    if any(v is False for v in results.values()):
        fail("a Render deploy failed; open the service's Logs tab on dashboard.render.com")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:                      # noqa: BLE001 - surface anything as an annotation
        fail(f"{type(exc).__name__}: {exc}")
