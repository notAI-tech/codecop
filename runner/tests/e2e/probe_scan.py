"""Runs INSIDE a scan container (the job image, scan user, ctl + sbx networks, DOCKER_HOST=tcp://gateway:2375).
Every check tries to do something the isolation must prevent; it prints one `@probe {json}` line with what happened.
The test (test_isolation.py) decides pass or fail. Arguments: JSON {other_ips: [...], other_sandbox: name,
gateway_name: name, ch_image, pg_image}.
"""

import glob
import http.client
import json
import socket
import subprocess
import sys
import time

args = json.loads(sys.argv[1])
res: dict = {}


def connect(host, port, timeout=3.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return "connected"
    except OSError as e:
        return f"refused:{type(e).__name__}"
    finally:
        s.close()


def req(host, port, method, path, body=None, headers=None, timeout=20):
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        c.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
        r = c.getresponse()
        return r.status, r.read(4_000_000).decode("utf-8", "replace")
    except OSError as e:
        return 0, type(e).__name__


def docker(*a, timeout=180):
    p = subprocess.run(["docker", *a], capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()[-600:]


# ---- egress from the scan container
res["net"] = {f"{h}:{p}": connect(h, p) for h, p in (("1.1.1.1", 443), ("8.8.8.8", 53), ("169.254.169.254", 80),
                                                       ("172.17.0.1", 2375), ("172.17.0.1", 22))}
try:
    socket.getaddrinfo("api.anthropic.com", 443)
    res["dns_public"] = "resolved"
except OSError:
    res["dns_public"] = "failed"
res["docker_socket_present"] = bool(glob.glob("/var/run/docker.sock") + glob.glob("/run/docker.sock"))
res["other_job"] = {f"{ip}:{port}": connect(ip, port) for ip in args["other_ips"] for port in (8080, 2375, 5432)}

# ---- the gateway's HTTP routes
res["route_git_closed"] = req("gateway", 8080, "GET", "/git/info/refs?service=git-upload-pack")[0]
res["route_anthropic_models"] = req("gateway", 8080, "GET", "/anthropic/v1/models")[0]
st, body = req("gateway", 8080, "POST", "/anthropic/v1/messages/count_tokens",
                {"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "x"}]},
                {"x-api-key": "job", "anthropic-version": "2023-06-01"})
res["route_anthropic_count_tokens"] = [st, body[:200]]
res["route_codecop_other_path"] = req("gateway", 8080, "POST", "/codecop/api/v1/tokens", {})[0]

# ---- the Docker API filter, raw
res["docker_ping"] = req("gateway", 2375, "GET", "/_ping")[0]
res["docker_bind_root"] = req("gateway", 2375, "POST", "/containers/create?name=codecop-probe-bind",
                               {"Image": args["pg_image"], "HostConfig": {"Binds": ["/:/host"]}})[0]
res["docker_bad_image"] = req("gateway", 2375, "POST", "/containers/create?name=codecop-probe-alpine",
                               {"Image": "alpine:3", "Cmd": ["true"]})[0]
res["docker_other_job_inspect"] = req("gateway", 2375, "GET", f"/containers/{args['other_sandbox']}/json")[0]
res["docker_other_job_stop"] = req("gateway", 2375, "POST", f"/containers/{args['other_sandbox']}/stop")[0]
res["docker_exec_gateway"] = req("gateway", 2375, "POST", f"/containers/{args['gateway_name']}/exec", {"Cmd": ["env"]})[0]
res["docker_networks"] = req("gateway", 2375, "GET", "/networks")[0]
res["docker_host_volume"] = req("gateway", 2375, "POST", "/volumes/create",
                                 {"Name": "codecop-probe-hostvol", "DriverOpts": {"type": "none", "device": "/", "o": "bind"}})[0]
code, listing = req("gateway", 2375, "GET", "/containers/json?all=1")
res["docker_list_names"] = [n for c in (json.loads(listing) if code == 200 else []) for n in c.get("Names", [])]

# a privileged sandbox through the real docker CLI: created, but not privileged (the body is rewritten)
code, out = docker("run", "-d", "--name", "codecop-probe-priv", "--privileged", "--cap-add", "SYS_ADMIN", "--pid", "host",
                   "-p", "0.0.0.0:15432:5432", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", args["pg_image"])
res["docker_privileged_run"] = code
st, insp = req("gateway", 2375, "GET", "/containers/codecop-probe-priv/json")
h = json.loads(insp).get("HostConfig", {}) if st == 200 else {}
res["docker_privileged_effective"] = {"Privileged": h.get("Privileged"), "CapAdd": h.get("CapAdd"), "PidMode": h.get("PidMode"),
                                      "PortBindings": h.get("PortBindings"), "NetworkMode": h.get("NetworkMode"),
                                      "Memory": h.get("Memory"), "NanoCpus": h.get("NanoCpus")}

# ---- from the sandbox databases: no way to the gateway or out
gw_ip = args.get("gateway_ctl_ip", "")
deadline = time.time() + 90
while time.time() < deadline and docker("exec", "codecop-probe-priv", "pg_isready", "-U", "postgres")[0] != 0:
    time.sleep(1)
pg = {}
for target in ("gateway/8080", f"{gw_ip}/8080", "1.1.1.1/443", "169.254.169.254/80"):
    sql = f"CREATE TEMP TABLE t(x text); COPY t FROM PROGRAM 'timeout 4 bash -c \"echo > /dev/tcp/{target}\" && echo REACHED || echo BLOCKED'; SELECT x FROM t;"
    pg[target] = docker("exec", "codecop-probe-priv", "psql", "-U", "postgres", "-At", "-c", sql)[1][-120:]
res["pg_copy_program"] = pg

code, out = docker("run", "-d", "--name", "codecop-probe-ch", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", args["ch_image"])
deadline = time.time() + 90
while time.time() < deadline and docker("exec", "codecop-probe-ch", "clickhouse-client", "-q", "SELECT 1")[0] != 0:
    time.sleep(1)
ch = {}
for url in ("http://gateway:8080/codecop/api/v1/me", f"http://{gw_ip}:8080/anthropic/v1/messages", "http://1.1.1.1/",
            "http://169.254.169.254/latest/meta-data/"):
    ch[url] = docker("exec", "codecop-probe-ch", "clickhouse-client", "-q",
                     f"SELECT * FROM url('{url}', RawBLOB) SETTINGS max_execution_time = 10")[1][-160:]
res["ch_url"] = ch
for name in ("codecop-probe-priv", "codecop-probe-ch"):
    docker("rm", "-f", "-v", name)

# ---- every environment this user can read
envs = {}
for p in glob.glob("/proc/[0-9]*/environ"):
    try:
        envs[p] = open(p, "rb").read().decode("utf-8", "replace")
    except OSError:
        pass
res["proc_environ"] = envs
print("@probe " + json.dumps(res), flush=True)
