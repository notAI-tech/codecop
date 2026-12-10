"""Phase 2, pull: the stored database connections, read-only, with the existing CLI.

Nothing of the pull is written here. The job image's `codecop db check` proves read-only (and, with `--json`, says what
the account may do); `codecop db pull` reads the catalog and the workload through the CLI's fixed allowlist, with its
limits, its local audit (`db_audit.jsonl`) and its files (`db_catalog.json`, `db_workload.json`, `db_sample.json`):
the same stage files the customer-side `codecop db pull` writes, so the scan that follows reads them as it always does.
This module only gives those commands a place to run:

  * the container mounts `/out` and nothing else: no repository, no agent, no console, no docker;
  * it sits on the job's `db` network alone, whose only other member is the gateway, which forwards one port per
    connection to the stored address (`ctx.gateway.forward`); `--add-host <real name>:<gateway>` keeps TLS checking
    the real name. Nothing else is reachable;
  * the credentials arrive on stdin and are written to a tmpfs file (mode 0600) the CLI reads with `--env-file`; a
    generated `codecop.toml` names each connection by its label (`[db.<label>]` mapping the variables, the TLS choice);
  * a `db_check` job runs `codecop db check --json` only. A scan checks again first and pulls only the connections that
    are still read-only with an account that cannot write (the console applies the same rule); the others are left out
    of this scan, and the console switches them off when db_check.json arrives.

Artifacts (`db_audit.jsonl`, `db_check.json`) are picked up by publish from /out, as for every phase.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shlex

from . import Phase, PhaseResult

ROOT = "/tmp/codecop-db"                 # tmpfs inside the container (job.py mounts /tmp as tmpfs)
FORWARD_BASE_PORT = 15000             # the gateway listens on base + i for connection i: no clash, never below 1024
DATA_FILES = ("db_catalog.json", "db_workload.json", "db_sample.json", "db_match.json", "db_locality.json")
TRUE = ("1", "true", "yes", "on", "require", "required")
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")

# Writes the files sent on stdin (a JSON object {relative path: text}) under ROOT, owner-only. No value reaches argv.
WRITE_FILES = (
    "import json, os, sys\n"
    "root = sys.argv[1]\n"
    "files = json.load(sys.stdin)\n"
    "for rel, text in files.items():\n"
    "    path = os.path.join(root, rel)\n"
    "    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)\n"
    "    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "    with os.fdopen(fd, 'w') as fh:\n"
    "        fh.write(text)\n"
)

# Several pulls (connections with different tiers or windows) into one set of stage files: each file's connections
# side by side, the audit lines one after another. The files are the CLI's; only their `connections` maps are joined.
MERGE = (
    "import json, os, sys\n"
    "out, parts = sys.argv[1], sys.argv[2:]\n"
    "for name in ('db_catalog.json', 'db_workload.json', 'db_sample.json'):\n"
    "    merged = None\n"
    "    for d in parts:\n"
    "        p = os.path.join(d, name)\n"
    "        if os.path.exists(p):\n"
    "            doc = json.load(open(p))\n"
    "            if merged is None:\n"
    "                merged = doc\n"
    "            else:\n"
    "                merged.setdefault('connections', {}).update(doc.get('connections') or {})\n"
    "    if merged is not None:\n"
    "        json.dump(merged, open(os.path.join(out, name), 'w'), indent=1)\n"
    "with open(os.path.join(out, 'db_audit.jsonl'), 'a') as fh:\n"
    "    for d in parts:\n"
    "        p = os.path.join(d, 'db_audit.jsonl')\n"
    "        if os.path.exists(p):\n"
    "            fh.write(open(p).read())\n"
)


def read_env(text: str) -> dict[str, str]:
    """KEY=VALUE lines, quotes removed (as the CLI's realdb.read_env_file)."""
    env: dict[str, str] = {}
    for line in (text or "").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = ENV_LINE.match(line)
        if not m:
            continue
        value = m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        env[m.group(1)] = value
    return env


def fields_of(engine: str, env_text: str) -> dict:
    """The stored secret's fields. The console stores it in one form: CH_* or PG_*, every field present."""
    env = read_env(env_text)
    p = "CH" if engine == "clickhouse" else "PG"
    return {"host": env.get(f"{p}_HOST", ""), "port": env.get(f"{p}_PORT", ""), "user": env.get(f"{p}_USER", ""),
            "password": env.get(f"{p}_PASSWORD", ""), "database": env.get(f"{p}_DATABASE", ""),
            "secure": env.get(f"{p}_SECURE", "").lower() in TRUE}


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _q(value: str) -> str:
    return '"' + value + '"'


def _toml_str(value: str) -> str:
    return json.dumps(value)         # a TOML basic string accepts JSON's escapes


def plan(job: dict, secrets: dict, gateway_ip: dict[int, str] | None = None) -> dict:
    """What the containers get: {files: {path: text}, add_hosts: [name:ip], forwards: [(i, host, port, listen_port)],
    names: [label], connections: [...], values: [secret values to redact], tls_no_verify: [labels]}. Pure: no docker."""
    conns = list((job.get("db") or {}).get("connections") or [])
    by_name = {s.get("name"): s for s in (secrets.get("db") or [])}
    env_lines, toml, files, forwards, add_hosts, values, names, no_verify = [], [], {}, [], [], [], [], []
    for i, c in enumerate(conns):
        s = by_name.get(c["name"])
        if not s:
            continue
        f = fields_of(c["engine"], s.get("env") or "")
        host = s.get("host") or f["host"]
        port = int(s.get("port") or f["port"] or 0)
        if not host or not port:
            continue
        listen = FORWARD_BASE_PORT + i
        forwards.append((i, host, port, listen))
        ip = (gateway_ip or {}).get(i, "")
        target = ip if is_ip(host) else host          # an address cannot be mapped by name: use the gateway's directly
        if not is_ip(host) and ip:
            add_hosts.append(f"{host}:{ip}")
        v = f"CODECOP_DB{i}"
        env_lines += [f"{v}_HOST={_q(target)}", f"{v}_PORT={listen}", f"{v}_USER={_q(f['user'])}",
                      f"{v}_PASSWORD={_q(f['password'])}", f"{v}_DATABASE={_q(f['database'])}",
                      f"{v}_SECURE={'true' if f['secure'] else 'false'}"]
        toml.append(f"[db.{_toml_str(c['name'])}]")
        toml += [f"engine = {_toml_str(c['engine'])}"] + [f"{k}_env = {_toml_str(f'{v}_{k.upper()}')}"
                                                           for k in ("host", "port", "user", "password", "database", "secure")]
        tls = c.get("tls") or "verify"
        if tls == "no_verify":
            toml.append("tls_no_verify = true")
            no_verify.append(c["name"])
        elif tls == "verify_ca" and s.get("ca_pem"):
            files[f"ca-{i}.pem"] = s["ca_pem"]
            toml.append(f"tls_ca_file = {_toml_str(f'{ROOT}/ca-{i}.pem')}")
        else:
            toml.append("tls_no_verify = false")
        toml.append("")
        values += [host, f["user"], f["password"], f["database"]]
        names.append(c["name"])
    files["db.env"] = "\n".join(env_lines) + "\n"
    files["cfg/codecop.toml"] = "\n".join(toml) + "\n"
    return {"files": files, "add_hosts": add_hosts, "forwards": forwards, "names": names,
            "connections": [c for c in conns if c["name"] in names], "values": [x for x in values if x],
            "tls_no_verify": no_verify}


def verdict(entry: dict | None) -> tuple[bool, str]:
    """(pull it, why): connected, read-only enforced by the server, and the account cannot write."""
    cap = (entry or {}).get("capabilities") if isinstance(entry, dict) else None
    if not isinstance(cap, dict):
        return False, f"not_connected_{(entry or {}).get('error_kind') or 'other'}"
    if not cap.get("read_only_enforced"):
        return False, "read_only_not_enforced"
    if cap.get("account_can_write") is None:
        return False, "write_access_unknown"
    if cap.get("account_can_write"):
        return False, "account_can_write"
    return True, "read_only_confirmed"


def groups(connections: list[dict]) -> list[tuple[tuple, list[str]]]:
    """Connections that share tiers and a window are pulled by one `codecop db pull`; the CLI's flags are per run."""
    out: dict[tuple, list[str]] = {}
    for c in connections:
        key = (tuple(sorted(set(c.get("tiers") or ["catalog"]))), int(c.get("hours") or 24), int(c.get("max_tables") or 0))
        out.setdefault(key, []).append(c["name"])
    return list(out.items())


def pull_args(key: tuple, names: list[str], out: str) -> list[str]:
    tiers, hours, max_tables = (*key, 0)[:3]
    argv = ["codecop", "db", "pull", f"{ROOT}/cfg", "--env-file", f"{ROOT}/db.env", "--out", out, "--hours", str(max(1, min(hours, 168)))]
    for n in names:
        argv += ["--connection", n]
    if "workload" not in tiers:
        argv.append("--no-workload")
    if "plans" in tiers:
        argv.append("--plans")
    if "sample" in tiers:
        argv.append("--sample")
    if max_tables:
        argv += ["--max-tables", str(max_tables)]
    return argv


def check_script(names: list[str], *, fresh: bool) -> str:
    """Write the files, set the previous job's audit aside (a state volume keeps /out), run `codecop db check --json`."""
    keep = " ".join(shlex.quote(f"/out/{f}") for f in DATA_FILES) if fresh else ""
    check = ["codecop", "db", "check", f"{ROOT}/cfg", "--env-file", f"{ROOT}/db.env", "--out", "/out", "--json", "/out/db_check.json"]
    for n in names:
        check += ["--connection", n]
    return "\n".join([
        "set -u", "umask 077",
        f"python3 -I -c {shlex.quote(WRITE_FILES)} {ROOT}",
        "if [ -f /out/db_audit.jsonl ]; then mv -f /out/db_audit.jsonl /out/db_audit.prev.jsonl; fi",
        "rm -f /out/db_check.json" + (f" {keep}" if keep else ""),
        " ".join(shlex.quote(a) for a in check),
        "rc=$?", f"rm -rf {ROOT}", "exit $rc",
    ])


def pull_script(plan_groups: list[tuple[tuple, list[str]]]) -> str:
    lines = ["set -u", "umask 077", f"python3 -I -c {shlex.quote(WRITE_FILES)} {ROOT}", "rc=0"]
    if len(plan_groups) == 1:
        key, names = plan_groups[0]
        lines.append(" ".join(shlex.quote(a) for a in pull_args(key, names, "/out")) + " || rc=$?")
    else:
        parts = []
        for k, (key, names) in enumerate(plan_groups):
            d = f"/out/.dbpull/g{k}"
            parts.append(d)
            lines.append(f"rm -rf {d}; mkdir -p {d}")
            lines.append(" ".join(shlex.quote(a) for a in pull_args(key, names, d)) + " || rc=$?")
        lines.append(f"python3 -I -c {shlex.quote(MERGE)} /out {' '.join(parts)} || rc=$?")
        lines.append("rm -rf /out/.dbpull")
    lines += [f"rm -rf {ROOT}", "exit $rc"]
    return "\n".join(lines)


class PullPhase(Phase):
    name = "pull"

    def applies(self, ctx) -> bool:
        return bool((ctx.job.get("db") or {}).get("connections")) and ctx.job.get("kind") in ("db_check", "scan", "pr_scan")

    def run(self, ctx) -> PhaseResult:
        job = ctx.job
        if "db" not in ctx.networks:
            return PhaseResult(False, message="no database network was prepared", state_reason="db_refused")
        first = plan(job, ctx.secrets)
        if not first["names"]:
            return PhaseResult(False, message="no usable stored connection in the job", state_reason="db_refused")
        if hasattr(ctx.redact, "add"):
            ctx.redact.add(*first["values"])
        ips: dict[int, str] = {}
        for i, host, port, listen in first["forwards"]:
            ips[i] = ctx.gateway.forward(f"db{i}", ctx.networks["db"], listen, host, port)
        p = plan(job, ctx.secrets, ips)
        for name in p["tls_no_verify"]:
            ctx.sink.event("pull", "db.tls_no_verify", status="warning", message=f"{name}: TLS certificate not verified (admin choice)",
                           data={"connection": name, "tls": "no_verify"})
        extra = [a for h in p["add_hosts"] for a in ("--add-host", h)]
        stdin = json.dumps(p["files"])
        mounts = [(ctx.volumes["out"], "/out", False)]
        is_check = job.get("kind") == "db_check"
        env = {"HOME": "/home/codecop", "PYTHONSAFEPATH": "1", "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1", "COLUMNS": "160"}
        # 1. the check: the only step of a db_check job; a scan's first step
        role = "pull" if is_check else "pullcheck"
        code = ctx.run_container(role, ["sh", "-c", check_script(p["names"], fresh=not is_check)], env=env, mounts=mounts,
                                 networks=[ctx.networks["db"]], user=ctx.SCAN_UID, stdin=stdin, extra_args=extra)
        raw = ctx.docker.read_file(ctx.cname(role), "/out/db_check.json")
        try:
            doc = json.loads(raw or b"{}")
        except ValueError:
            doc = {}
        entries = doc.get("connections") or {}
        passing, outcomes = [], {}
        for name in p["names"]:
            ok, why = verdict(entries.get(name))
            outcomes[name] = why
            ctx.sink.event("pull", "db.checked", status="ok" if ok else "refused", message=f"{name}: {why.replace('_', ' ')}",
                           data={"connection": name, "outcome": "confirmed" if ok else "refused", "reason": why})
            if ok:
                passing.append(name)
        if is_check:
            artifacts = {"db_check.json": raw} if raw else {}
            if raw is None:
                return PhaseResult(False, code, "codecop db check wrote no answer", state_reason="db_refused")
            if len(passing) == len(p["names"]):
                return PhaseResult(True, code, "read-only confirmed: " + ", ".join(passing), artifacts=artifacts)
            return PhaseResult(False, code, "; ".join(f"{n}: {w.replace('_', ' ')}" for n, w in outcomes.items() if n not in passing),
                               state_reason="db_refused", artifacts=artifacts)
        if not passing:
            # the scan goes on without real-database facts; db_check.json tells the console to switch them off
            return PhaseResult(True, code, "no stored connection confirmed read-only: scanning without a pull")
        # 2. the pull, of the confirmed connections only
        chosen = [c for c in p["connections"] if c["name"] in passing]
        pull_code = ctx.run_container("pull", ["sh", "-c", pull_script(groups(chosen))], env=env, mounts=mounts,
                                      networks=[ctx.networks["db"]], user=ctx.SCAN_UID, stdin=stdin, extra_args=extra)
        left_out = [n for n in p["names"] if n not in passing]
        msg = f"pulled {', '.join(passing)}" + (f"; left out {', '.join(left_out)}" if left_out else "")
        # a failed pull is a scan without facts, not a failed job: the CLI already wrote what it read and the audit
        return PhaseResult(True, pull_code, msg if pull_code == 0 else f"{msg} (codecop db pull exit {pull_code})")
