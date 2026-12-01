"""Build a small git repository with a base commit (branch main) and a head commit (branch feature).

A pull request in miniature, for the `--changed-since` tests: `python sample_pr_repo.py <dir>` builds it by hand.
"""
import subprocess
import sys
from pathlib import Path

BASE = {
    "app/store.py": '''
def tenant_counts(client, tenant):
    return client.query("SELECT status, count() FROM request_logs WHERE tenant_id = {t:String} GROUP BY status", parameters={"t": tenant})


def recent_errors(client, tenant):
    return client.query("SELECT request_id, ts FROM request_logs WHERE tenant_id = {t:String} AND status = 'error' ORDER BY ts DESC LIMIT 50", parameters={"t": tenant})


def audit_trail(client, tenant):
    return client.query("SELECT actor, action, ts FROM audit_events WHERE tenant_id = {t:String} ORDER BY ts DESC LIMIT 100", parameters={"t": tenant})
''',
    "app/routes.py": '''
from blacksheep import Application

from app.store import audit_trail, recent_errors, tenant_counts

app = Application()


@app.router.get("/v1/tenants/{tenant}/counts")
async def counts(request, tenant: str):
    return tenant_counts(request.client, tenant)


@app.router.get("/v1/tenants/{tenant}/errors")
async def errors(request, tenant: str):
    tenant = tenant.strip()
    return recent_errors(request.client, tenant)


@app.router.get("/v1/tenants/{tenant}/audit")
async def audit(request, tenant: str):
    return audit_trail(request.client, tenant)
''',
    "app/billing.py": '''
from app.routes import app


@app.router.get("/v1/tenants/{tenant}/invoices")
async def invoices(request, tenant: str):
    return request.client.query("SELECT invoice_id, amount FROM invoices WHERE tenant_id = {t:String} ORDER BY issued_at DESC", parameters={"t": tenant})
''',
    "schema/tables.sql": '''
CREATE TABLE request_logs (
    tenant_id String, request_id String, ts DateTime, status LowCardinality(String), payload String
) ENGINE = MergeTree ORDER BY (tenant_id, ts);

CREATE TABLE audit_events (
    tenant_id String, actor String, action String, ts DateTime
) ENGINE = MergeTree ORDER BY (tenant_id, ts);

CREATE TABLE invoices (
    tenant_id String, invoice_id String, amount Float64, issued_at DateTime, paid UInt8
) ENGINE = MergeTree ORDER BY (tenant_id, issued_at);
''',
}

# The pull request: `counts` now calls its query once per day in a loop (routes.py changes, store.py does not),
# and billing.py gets a new query. `errors`, `audit` and their queries are untouched.
HEAD = {
    "app/routes.py": BASE["app/routes.py"].replace(
        "    return tenant_counts(request.client, tenant)\n",
        "    days = []\n    for day in range(30):\n        days.append(tenant_counts(request.client, tenant))\n    return days\n"),
    "app/billing.py": BASE["app/billing.py"] + '''

@app.router.get("/v1/tenants/{tenant}/invoices/open")
async def open_invoices(request, tenant: str):
    return request.client.query("SELECT invoice_id, amount, issued_at FROM invoices WHERE paid = 0 ORDER BY amount DESC", parameters={})
''',
}


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=codecop-test", "-c", "user.email=codecop-test@example.test",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()


def write(root: Path, files: dict) -> None:
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body.lstrip("\n"))


def build(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    write(root, BASE)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    base = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "-b", "feature")
    write(root, HEAD)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "count per day; open invoices")
    return {"base": base, "head": git(root, "rev-parse", "HEAD")}


if __name__ == "__main__":
    print(build(Path(sys.argv[1])))
