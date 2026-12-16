"""The Docker Engine API filter: the only Docker the scan container can reach (DOCKER_HOST=tcp://gateway:2375).

Default deny. The CodeCop CLI in the scan container starts its sandbox database as a sibling container on the host's
daemon; this filter lets it do exactly that and nothing else:

- reads: /_ping, /version, /info, /images/{name}/json, and container and volume list/inspect/logs/stats, the lists
  narrowed to objects labelled codecop.job=<this job>, single objects refused unless they carry that label;
- POST /images/create: only images in the job's sandbox_allow list and the isolated images (the exec container's stock
  python, node, golang, rust and maven images);
- POST /containers/create: the body is rewritten, not trusted (labels, network, no ports, no privilege, no host
  paths, the job's CPU, memory and pids limits (a smaller memory limit the caller asked for is kept: the transaction and
  connection sandboxes ask for 512 MB and 256 MB), the runner's sandbox runtime); an isolated container (label
  codecop.isolated=1: the exec container, the families' builders) gets no network, a read-only root, no capabilities and
  a non-root user; an install container (label codecop.install=1) runs only CodeCop's pip (wheels only), Go module, Cargo,
  Maven or Node install program on the job's install network with only its cache volume; a Node install of a
  job with a private registry's .npmrc gets the file here (CODECOP_NPMRC, never from the caller) and the job's npm
  network instead, whose only way out is the gateway's proxy to the registry hosts the file names; such a container
  (label codecop.npmrc=1) is never inspected with its environment and never exec'd into;
- start/stop/restart/kill/wait/exec/delete of this job's containers (not attach: a throwaway `docker run` is run
  detached, then wait and logs), exec start/resize/inspect of their execs (the hijacked stream is passed through),
  volume create (labels forced, local driver, no driver options) and delete of this job's volumes;
- anything else: 403, reported as the job event security.docker_denied.

An object that is not this job's answers 404, the same as one that does not exist: the filter does not tell a job
what else runs on the host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from dataclasses import dataclass, field

log = logging.getLogger("codecop_runner.dockerfilter")

MAX_BODY = 8 * 2**20
SANDBOX_ROLE = "codecop.role=sandbox"
VERSION_PREFIX = re.compile(r"^/v\d+(?:\.\d+)?(?=/)")


class Denied(Exception):
    def __init__(self, why: str, status: int = 403):
        super().__init__(why)
        self.status = status


@dataclass
class FilterContext:
    job_id: str
    runner_id: str = ""
    org_id: str = ""
    network: str = ""                       # qj-<id>-sbx: the only network a sandbox may join
    sandbox_allow: list[str] = field(default_factory=lambda: ["clickhouse/clickhouse-server", "postgres"])
    nano_cpus: int = 6 * 10**9
    memory_bytes: int = 16 * 2**30
    pids_limit: int = 4096
    runtime: str = "runc"
    max_containers: int = 4                 # every engine's sandbox of a multi-engine scan, plus the small transaction /
                                            # connection sandbox and a throwaway `docker run` (saved test data)
    # images an isolated builder run (codecop families: pure slice, agent-written driver) may use; forced to no network
    isolated_allow: list[str] = field(default_factory=lambda: ["codecop-isolated-go", "codecop-isolated-rust", "codecop-isolated-python",
                                                                "python", "node", "golang", "rust", "maven",   # the exec container's stock images
                                                                "codecop-ui-render"])        # the frontend part's render image
    install_network: str = ""               # qj-<id>-pip: the exec container's install step (pip, wheels only); "" : no install
    npmrc: str = ""                         # a private registry's .npmrc (the job's secret): added to a Node install only
    npm_network: str = ""                   # qj-<id>-npm: internal; that install's only way out is npm_proxy
    npm_proxy: str = ""                     # http://<gateway ip>:<port>: CONNECT to the .npmrc's registry hosts only
    io_device: str = ""
    io_write_bps: int = 0
    io_read_bps: int = 0
    io_weight: int = 0
    cpuset: str = ""                        # the CPUs this job's sandboxes may be pinned to ("" : none, CpusetCpus dropped)

    @property
    def labels(self) -> dict[str, str]:
        out = {"codecop": "1", "codecop.job": self.job_id, "codecop.role": "sandbox"}
        if self.runner_id:
            out["codecop.runner"] = self.runner_id
        if self.org_id:
            out["codecop.org"] = self.org_id
        return out

    @property
    def job_label(self) -> str:
        return f"codecop.job={self.job_id}"


# ---- pure decisions (unit-tested without a daemon) -------------------------------------------------------------

def split_version(path: str) -> tuple[str, str]:
    m = VERSION_PREFIX.match(path)
    return (m.group(0), path[m.end():]) if m else ("", path)


def image_repo(ref: str) -> str:
    """'docker.io/library/postgres:17' -> 'postgres'; 'clickhouse/clickhouse-server@sha256:…' -> 'clickhouse/clickhouse-server'."""
    ref = ref.strip().lower()
    ref = ref.split("@", 1)[0]
    last = ref.rsplit("/", 1)
    if ":" in last[-1]:
        ref = ref[: len(ref) - len(last[-1]) + last[-1].index(":")]
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
    if ref.startswith("library/"):
        ref = ref[len("library/"):]
    return ref


def image_allowed(ref: str, allow: list[str]) -> bool:
    return bool(ref) and image_repo(ref) in {image_repo(a) for a in allow}


def with_job_filter(query: str, ctx: FilterContext) -> str:
    """Add label=codecop.job=<id> to a list call's `filters` (Docker ANDs label filters)."""
    params = urllib.parse.parse_qsl(query, keep_blank_values=True)
    filters: dict = {}
    rest = []
    for k, v in params:
        if k == "filters":
            try:
                filters = json.loads(v) or {}
            except ValueError:
                raise Denied("malformed filters", 400)
        else:
            rest.append((k, v))
    labels = filters.get("label") or []
    if isinstance(labels, dict):         # the old map form {"a=b": true}
        labels = [k for k, on in labels.items() if on]
    filters["label"] = [*labels, ctx.job_label, SANDBOX_ROLE]
    rest.append(("filters", json.dumps(filters)))
    return urllib.parse.urlencode(rest)


def _job_volume_names(binds: list, mounts: list) -> tuple[list[str], list[dict]]:
    names, kept_mounts = [], []
    for b in binds or []:
        src = str(b).split(":", 1)[0]
        if not src or src.startswith("/") or src.startswith(".") or "\\" in src:
            raise Denied("host paths cannot be mounted")
        names.append(src)
    for m in mounts or []:
        kind = (m.get("Type") or "").lower()
        if kind == "tmpfs":
            kept_mounts.append(m)
            continue
        if kind != "volume":
            raise Denied(f"mount type {kind or '?'} is not allowed")
        if (m.get("VolumeOptions") or {}).get("DriverConfig"):
            raise Denied("volume driver options are not allowed")
        src = m.get("Source") or ""
        if not src:
            raise Denied("anonymous volume mounts must use the image's VOLUME")
        names.append(src)
        kept_mounts.append(m)
    return names, kept_mounts


DROP_HOST_KEYS = ("PidMode", "IpcMode", "UsernsMode", "UTSMode", "Cgroup", "CgroupParent", "Isolation", "CpusetCpus",
                  "CpusetMems", "CpuQuota", "CpuPeriod", "CpuShares", "CpuRealtimePeriod", "CpuRealtimeRuntime",
                  "Dns", "DnsOptions", "DnsSearch", "GroupAdd", "MaskedPaths", "ReadonlyPaths", "Annotations",
                  "Sysctls", "OomScoreAdj", "VolumeDriver", "LogConfig", "ContainerIDFile", "Runtime",
                  "KernelMemory", "KernelMemoryTCP", "MemoryReservation", "MemorySwappiness")


def cpu_set(spec: str) -> set[int]:
    """"0-3,6" -> {0, 1, 2, 3, 6}; malformed -> empty."""
    out: set[int] = set()
    for part in str(spec or "").replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m or int(m.group(2) or m.group(1)) < int(m.group(1)):
            return set()
        out |= set(range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1))
    return out


# The exec container's install step (cli: codecop/exec.py INSTALL_SCRIPT, the same text: a test holds them equal). The only
# container of a job that may have a network besides the sandbox network, and only to run exactly this program.
INSTALL_SCRIPT = (
    "import os,subprocess,sys\n"
    "t,i,s=sys.argv[1:4]\n"
    "rc=subprocess.call([sys.executable,'-m','pip','install','--only-binary=:all:','--no-input','--disable-pip-version-check',"
    "'--no-cache-dir','--index-url',i,'--target',t,s])\n"
    "for d,ds,fs in os.walk(t):\n"
    " for n in ds+fs:\n"
    "  p=os.path.join(d,n)\n"
    "  if not os.path.islink(p):os.chmod(p,0o755 if os.path.isdir(p) or os.stat(p).st_mode&0o111 else 0o644)\n"
    "os.path.isdir(t) and os.chmod(t,0o755)\n"
    "sys.exit(rc)\n")
# The Node install program of the frontend part (cli: codecop/exec.py NODE_INSTALL_SCRIPT, the same text: a test holds them
# equal): the repository's lockfile frozen, --ignore-scripts, in the render image. Arguments: a cache directory, the
# package manager, an https registry.
NODE_INSTALL_SCRIPT = (
    "const cp=require('child_process'),fs=require('fs');\n"
    "const [t,m,r]=process.argv.slice(1);\n"
    "process.chdir(t);\n"
    "for(const f of ['bunfig.toml','.npmrc','.yarnrc','.yarnrc.yml','.pnpmfile.cjs','.pnpmfile.mjs'])fs.rmSync(f,{force:true});\n"
    "const H=[new URL(r).host],S=[],R=process.env.CODECOP_NPMRC||'',U=R?require('os').homedir()+'/.npmrc':'';delete process.env.CODECOP_NPMRC;\n"
    "if(R){const x=Buffer.from(R,'base64').toString('utf8');fs.writeFileSync(U,x,{mode:0o600});"
    "for(const l of x.split(/\\r?\\n/)){const k=/^\\s*([^#;\\s=][^=]*?)\\s*=\\s*(.*?)\\s*$/.exec(l);if(!k)continue;"
    "if(/(^|:)(_authToken|_auth|_password|password)$/.test(k[1])&&k[2].length>3){S.push(k[2]);const d=Buffer.from(k[2],'base64').toString('utf8');"
    "if(/^[\\x20-\\x7e]{4,}$/.test(d))S.push(d,...d.split(':').slice(1).filter(v=>v.length>3))}"
    "if(/(^|:)registry$/.test(k[1]))try{H.push(new URL(k[2]).host)}catch(e){}}}\n"
    "const pj=JSON.parse(fs.readFileSync('package.json','utf8'));\n"
    "if(!/^(npm|pnpm|yarn|bun)@\\d+\\.\\d+\\.\\d+([-+][A-Za-z0-9.]+)*$/.test(String(pj.packageManager||''))||!String(pj.packageManager).startsWith(m+'@')){"
    "delete pj.packageManager;fs.writeFileSync('package.json',JSON.stringify(pj,null,2))}\n"
    "if(m==='npm')for(const f of ['package-lock.json','npm-shrinkwrap.json']){if(!fs.existsSync(f))continue;"
    "const l=JSON.parse(fs.readFileSync(f,'utf8'));let n=0;"
    "for(const v of Object.values(l.packages||{}))if(v&&v.integrity&&/^https?:\\/\\//.test(v.resolved||'')&&!H.includes(new URL(v.resolved).host)){delete v.resolved;n++}"
    "if(n)fs.writeFileSync(f,JSON.stringify(l,null,2))}\n"
    "const locked={npm:['package-lock.json','npm-shrinkwrap.json'],pnpm:['pnpm-lock.yaml'],bun:['bun.lock','bun.lockb'],yarn:['yarn.lock']}[m].some(f=>fs.existsSync(f));\n"
    "const berry=m==='yarn'&&(locked?/__metadata:/.test(fs.readFileSync('yarn.lock','utf8').slice(0,4000)):/^yarn@(?!1\\.)/.test(pj.packageManager||''));\n"
    "const c=t+'/.codecop-cache/';\n"
    "const env={...process.env,COREPACK_HOME:c+'corepack',COREPACK_ENABLE_DOWNLOAD_PROMPT:'0',COREPACK_ENABLE_AUTO_PIN:'0',"
    "...(U?{npm_config_userconfig:U,npm_config_logs_dir:U+'-logs'}:{}),npm_config_cache:c+'npm',npm_config_registry:r,npm_config_ignore_scripts:'true',npm_config_update_notifier:'false',"
    "YARN_NPM_REGISTRY_SERVER:r.replace(/\\/$/,''),YARN_NODE_LINKER:'node-modules',YARN_ENABLE_SCRIPTS:'0',"
    "YARN_ENABLE_GLOBAL_CACHE:'0',YARN_CACHE_FOLDER:c+'yarn',YARN_ENABLE_TELEMETRY:'0',NEXT_TELEMETRY_DISABLED:'1'};\n"
    "const a={npm:['npm',locked?'ci':'install','--include=dev','--ignore-scripts','--no-audit','--no-fund','--registry',r],"
    "pnpm:['corepack','pnpm','install',...(locked?['--frozen-lockfile']:[]),'--ignore-scripts','--ignore-pnpmfile','--config.confirmModulesPurge=false',"
    "'--store-dir',c+'pnpm-store','--registry',r],"
    "bun:['bun','install','--frozen-lockfile','--ignore-scripts','--cache-dir',c+'bun','--registry',r],"
    "yarn:berry?['corepack','yarn','install',...(locked?['--immutable']:[]),'--mode=skip-build']"
    ":['corepack','yarn','install',...(locked?['--frozen-lockfile']:[]),'--ignore-scripts','--non-interactive','--registry',r]}[m];\n"
    "const p=cp.spawnSync(a[0],a.slice(1),{stdio:['ignore','pipe','pipe'],env,maxBuffer:1<<28});\n"
    "if(m==='bun'&&p.error)process.stderr.write('Bun unavailable. Rebuild the CodeCop render image.');"
    "let o=Buffer.concat([p.stdout||Buffer.alloc(0),p.stderr||Buffer.alloc(0)]).toString('utf8');for(const v of S)o=o.split(v).join('[redacted]');\n"
    "process.stdout.write(o);if(U)for(const f of [U,U+'-logs','yarn-error.log'])fs.rmSync(f,{force:true,recursive:true});\n"
    "const rc=p.status===null?1:p.status;\n"
    "fs.writeFileSync('.codecop-install.json',JSON.stringify({manager:m,berry,rc}));\n"
    "process.exit(rc);\n")
NODE_MANAGERS = ("npm", "pnpm", "yarn", "bun")
WHEEL_SCRIPT = r"""
import base64,json,os,subprocess,sys,tempfile,zlib
from pip._vendor.packaging.requirements import Requirement
target,index,data=sys.argv[1:]
if os.path.isdir(target):
    print("cached")
    sys.exit(0)
raw=zlib.decompressobj().decompress(base64.b64decode(data,validate=True),1048577)
if len(raw)>1048576: sys.exit(2)
args=[]
constraints=[]
for value in json.loads(raw):
    s=value.removeprefix("-c ")
    req=Requirement(s)
    if req.url or not s.startswith(req.name) or any(c in s for c in "\r\n\\$#") or " --" in s:
        sys.exit(2)
    (args if s==value else constraints).append(str(req))
if not args: sys.exit(2)
with tempfile.TemporaryDirectory(dir="/cache") as tmp:
    dest=tmp+"/site"
    if constraints:
        with open("/tmp/constraints.txt","w") as f: f.write("\n".join(constraints))
        args.extend(["-c","/tmp/constraints.txt"])
    env=dict(os.environ,PIP_INDEX_URL=os.environ.get("CODECOP_PIP_INDEX",index))
    result=subprocess.run([sys.executable,"-I","-m","pip","install","--only-binary=:all:",
        "--no-input","--no-cache-dir","--disable-pip-version-check","--target",dest,*args],
        env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    if result.returncode:
        err=result.stderr.lower()
        print("auth" if b"401" in err or b"403" in err else "conflict" if b"resolutionimpossible" in err else "unavailable")
        sys.exit(1)
    os.makedirs(dest,exist_ok=True)
    os.chmod(dest,0o755)
    try: os.rename(dest,target)
    except OSError:
        if not os.path.isdir(target): raise
"""

GO_SCRIPT = r"""
set -eu
if test -d /cache/modules; then echo cached; exit 0; fi
mkdir /tmp/project
cd /tmp/project
printf %s "$1" | base64 -d | gzip -dc >go.mod
printf %s "$2" | base64 -d | gzip -dc >go.sum
export HOME=/tmp GOENV=off GOWORK=off GOTOOLCHAIN=local GOTELEMETRY=off GOVCS='*:off'
export GOPROXY="${CODECOP_GO_PROXY:-https://proxy.golang.org}"
export GONOSUMDB="${CODECOP_GO_NOSUMDB:-}"
export GOMODCACHE="$(mktemp -d /cache/stage.XXXXXXXX)"
trap 'rm -rf "$GOMODCACHE"' EXIT
go mod download
go mod verify
chmod 755 "$GOMODCACHE"
mv -T "$GOMODCACHE" /cache/modules || test -d /cache/modules
"""

CARGO_SCRIPT = r"""
set -eu
if test -d /cache/cargo; then echo cached; exit 0; fi
mkdir /tmp/project
cd /tmp/project
python3 -I - "$1" <<'PYTHON'
import base64,json,re,sys,tomllib,zlib
from pathlib import Path
blob=zlib.decompressobj().decompress(base64.b64decode(sys.argv[1],validate=True),4194305)
if len(blob)>4194304: sys.exit(2)
def check(obj):
    if isinstance(obj,list):
        for v in obj: check(v)
    elif isinstance(obj,dict):
        if {"git","registry","registry-index"} & obj.keys(): sys.exit(2)
        for v in obj.values(): check(v)
for name,text in json.loads(blob).items():
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*Cargo\.toml|Cargo\.lock",name): sys.exit(2)
    p=Path(name)
    doc=tomllib.loads(text)
    if name=="Cargo.lock":
        for pkg in doc.get("package",[]):
            if pkg.get("source","registry+https://github.com/rust-lang/crates.io-index")!="registry+https://github.com/rust-lang/crates.io-index": sys.exit(2)
    else:
        check(doc)
        if "package" in doc:
            (p.parent/"src").mkdir(parents=True,exist_ok=True)
            (p.parent/"src/lib.rs").touch()
            for kind,folder in (("bin","src/bin"),("bench","benches"),("example","examples"),("test","tests")):
                for target in doc.get(kind,[]):
                    if "path" in target: continue
                    if not re.fullmatch(r"[A-Za-z0-9_-]+",target["name"]): sys.exit(2)
                    (p.parent/folder).mkdir(parents=True,exist_ok=True)
                    (p.parent/folder/(target["name"]+".rs")).touch()
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(text)
PYTHON
export HOME=/tmp CARGO_HOME="$(mktemp -d /cache/fetch.XXXXXXXX)"
trap 'rm -rf "$CARGO_HOME"' EXIT
set --
if test -f Cargo.lock; then set -- --locked; fi
cargo fetch "$@" --target "$(rustc -vV | sed -n 's/^host: //p')"
cp Cargo.lock "$CARGO_HOME/project.lock"
chmod 755 "$CARGO_HOME"
mv -T "$CARGO_HOME" /cache/cargo || test -d /cache/cargo
"""

JAVA_SCRIPT = r"""
set -eu
if test -d /cache/jars; then echo cached; exit 0; fi
cd /tmp
printf %s "$1" | base64 -d >coordinates
cat >Fetch.java <<'JAVA'
import java.nio.file.*;
import java.util.*;
import org.apache.maven.repository.internal.MavenRepositorySystemUtils;
import org.eclipse.aether.*;
import org.eclipse.aether.artifact.DefaultArtifact;
import org.eclipse.aether.collection.CollectRequest;
import org.eclipse.aether.connector.basic.BasicRepositoryConnectorFactory;
import org.eclipse.aether.graph.Dependency;
import org.eclipse.aether.repository.*;
import org.eclipse.aether.resolution.*;
import org.eclipse.aether.spi.connector.RepositoryConnectorFactory;
import org.eclipse.aether.spi.connector.transport.TransporterFactory;
import org.eclipse.aether.transport.http.HttpTransporterFactory;

class Fetch {
    public static void main(String[] args) throws Exception {
        var locator = MavenRepositorySystemUtils.newServiceLocator();
        locator.addService(RepositoryConnectorFactory.class, BasicRepositoryConnectorFactory.class);
        locator.addService(TransporterFactory.class, HttpTransporterFactory.class);
        var system = locator.getService(RepositorySystem.class);
        var session = MavenRepositorySystemUtils.newSession();
        session.setLocalRepositoryManager(system.newLocalRepositoryManager(session, new LocalRepository("/tmp/repo")));
        session.setIgnoreArtifactDescriptorRepositories(true);
        session.setChecksumPolicy(RepositoryPolicy.CHECKSUM_POLICY_FAIL);
        var central = new RemoteRepository.Builder("central", "default", "https://repo.maven.apache.org/maven2/").build();
        var request = new CollectRequest().addRepository(central);
        var deps = new ArrayList<String>();
        var versions = new HashMap<String,String>();
        for (String line : Files.readAllLines(Path.of("coordinates"))) {
            if (!line.matches("(jar|pom)(:[A-Za-z0-9_][A-Za-z0-9_.+-]*){2,3}")) throw new IllegalArgumentException();
            String id = line.substring(4);
            if (line.startsWith("jar:")) { deps.add(id); continue; }
            String[] p = id.split(":");
            var pom = new DefaultArtifact(p[0], p[1], "pom", p[2]);
            var descriptor = system.readArtifactDescriptor(session, new ArtifactDescriptorRequest(pom, List.of(central), ""));
            for (var managed : descriptor.getManagedDependencies()) {
                var a = managed.getArtifact();
                versions.putIfAbsent(a.getGroupId()+":"+a.getArtifactId(),a.getVersion());
                request.addManagedDependency(managed);
            }
        }
        for (String id : deps) {
            if (id.split(":").length == 2) {
                if (!versions.containsKey(id)) throw new IllegalArgumentException("No managed version");
                id += ":" + versions.get(id);
            }
            request.addDependency(new Dependency(new DefaultArtifact(id), "compile"));
        }
        var result = system.resolveDependencies(session, new DependencyRequest(request,null));
        var stage = Files.createTempDirectory(Path.of("/cache"), "jars-");
        int n = 0;
        for (var item : result.getArtifactResults()) {
            var a = item.getArtifact();
            if (a.getExtension().equals("jar")) Files.copy(a.getFile().toPath(),stage.resolve((n++)+".jar"));
        }
        Files.setPosixFilePermissions(stage,java.nio.file.attribute.PosixFilePermissions.fromString("rwxr-xr-x"));
        try { Files.move(stage,Path.of("/cache/jars")); } catch (FileAlreadyExistsException e) {}
    }
}
JAVA
exec java -Duser.home=/tmp -cp '/usr/share/maven/lib/*' Fetch.java
"""

INSTALL_TARGET = re.compile(r"^/cache/[A-Za-z0-9._=@+-]{1,160}$")
INSTALL_SPEC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(==[0-9][A-Za-z0-9.+!-]{0,39})?$")
INSTALL_INDEX = re.compile(r"^https://[A-Za-z0-9.-]+(:\d+)?/[A-Za-z0-9._/-]*$")
INSTALL_ENV = ("HOME=", "PIP_NO_CACHE_DIR=", "PYTHONDONTWRITEBYTECODE=")
NPMRC_LABEL = "codecop.npmrc"


def install_cmd_ok(cmd) -> bool:
    """Accept only the fixed installers and their bounded arguments for snippets and repository packages."""
    if isinstance(cmd, list) and all(isinstance(x, str) for x in cmd):
        if len(cmd) == 5 and cmd[:2] == ["sh", "-c"] and cmd[2:4] in ([CARGO_SCRIPT, "cargo"], [JAVA_SCRIPT, "deps"]):
            return bool(re.fullmatch(r"[A-Za-z0-9+/=]{1,120000}", cmd[4]))
        if len(cmd) == 7 and cmd[:4] == ["python", "-I", "-c", WHEEL_SCRIPT]:
            return bool(re.fullmatch(r"/cache/wheels-[0-9a-f]{32}", cmd[4]) and INSTALL_INDEX.fullmatch(cmd[5])
                        and re.fullmatch(r"[A-Za-z0-9+/=]{1,120000}", cmd[6]))
        if len(cmd) == 6 and cmd[:4] == ["sh", "-c", GO_SCRIPT, "modules"]:
            return all(re.fullmatch(r"[A-Za-z0-9+/=]{0,120000}", value) for value in cmd[4:])
    if not (isinstance(cmd, list) and len(cmd) == 6 and all(isinstance(x, str) for x in cmd)
            and bool(INSTALL_TARGET.match(cmd[3])) and ".." not in cmd[3]):
        return False
    if cmd[:3] == ["node", "-e", NODE_INSTALL_SCRIPT]:       # the Node program: a package manager, an https registry
        return cmd[4] in NODE_MANAGERS and bool(INSTALL_INDEX.match(cmd[5]))
    return cmd[:3] == ["python", "-c", INSTALL_SCRIPT] and bool(INSTALL_INDEX.match(cmd[4])) and bool(INSTALL_SPEC.match(cmd[5]))


def rewrite_create(body: dict, ctx: FilterContext) -> tuple[dict, list[str]]:
    """The body Docker receives for POST /containers/create, and the named volumes it mounts (each must be this
    job's: the caller checks). Raises Denied."""
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    image = str(body.get("Image") or "")
    isolated = (body.get("Labels") or {}).get("codecop.isolated") == "1"
    install = (body.get("Labels") or {}).get("codecop.install") == "1" and not isolated
    if not isolated and not install and not image_allowed(image, ctx.sandbox_allow):
        raise Denied(f"image {image_repo(image) or '?'} is not allowed")
    host = dict(body.get("HostConfig") or {})
    asked_memory = host.get("Memory")
    asked_memory = int(asked_memory) if isinstance(asked_memory, int) and not isinstance(asked_memory, bool) and asked_memory > 0 else 0
    memory = min(asked_memory, int(ctx.memory_bytes)) if asked_memory else int(ctx.memory_bytes)
    # a smaller CPU quota the caller asked for is kept too (the engines of a scan measuring at the same time split the
    # job's share); CPUs to pin to only within the job's CPU set, else the job's whole set
    asked_cpus = host.get("NanoCpus")
    asked_cpus = int(asked_cpus) if isinstance(asked_cpus, int) and not isinstance(asked_cpus, bool) and asked_cpus > 0 else 0
    nano = min(asked_cpus, int(ctx.nano_cpus)) if asked_cpus else int(ctx.nano_cpus)
    allowed = cpu_set(ctx.cpuset)
    asked_set = cpu_set(str(host.get("CpusetCpus") or ""))
    cpuset = (str(host.get("CpusetCpus")) if asked_set and asked_set <= allowed else ctx.cpuset) if allowed else ""
    volumes, mounts = _job_volume_names(host.get("Binds") or [], host.get("Mounts") or [])
    if host.get("VolumesFrom"):
        raise Denied("volumes-from is not allowed")
    for key in DROP_HOST_KEYS:
        host.pop(key, None)
    host.update({
        "Binds": list(host.get("Binds") or []), "Mounts": mounts,
        "NetworkMode": ctx.network, "PortBindings": {}, "PublishAllPorts": False,
        "Privileged": False, "CapAdd": [], "SecurityOpt": ["no-new-privileges"],
        "Devices": [], "DeviceRequests": [], "DeviceCgroupRules": [], "Links": [], "ExtraHosts": [],
        "VolumesFrom": [], "OomKillDisable": False, "CgroupnsMode": "private",
        "NanoCpus": nano, "Memory": memory, "MemorySwap": memory,
        "PidsLimit": int(ctx.pids_limit), "Runtime": ctx.runtime,
        # I/O: the runner's caps, never the caller's
        "BlkioWeight": int(ctx.io_weight or 0), "BlkioWeightDevice": [], "BlkioDeviceReadIOps": [], "BlkioDeviceWriteIOps": [],
        "BlkioDeviceWriteBps": [{"Path": ctx.io_device, "Rate": int(ctx.io_write_bps)}] if ctx.io_device and ctx.io_write_bps else [],
        "BlkioDeviceReadBps": [{"Path": ctx.io_device, "Rate": int(ctx.io_read_bps)}] if ctx.io_device and ctx.io_read_bps else [],
        "RestartPolicy": {"Name": "no"}, "AutoRemove": bool(host.get("AutoRemove")),
    })
    if cpuset:
        host["CpusetCpus"] = cpuset
    shm = int(host.get("ShmSize") or 0)
    if shm > ctx.memory_bytes // 2:
        host["ShmSize"] = int(ctx.memory_bytes // 2)
    out = dict(body)
    out["HostConfig"] = host
    out["Labels"] = {**{k: v for k, v in (body.get("Labels") or {}).items() if not k.startswith(("codecop.job", "codecop.runner", "codecop.org"))},
                     **ctx.labels}
    out["NetworkingConfig"] = {"EndpointsConfig": {ctx.network: {}}}
    if isolated:
        # an isolated builder run (codecop families: a pure slice or an agent-written driver): no network at all, a
        # read-only root and no capabilities, whatever the caller asked
        if not image_allowed(image, ctx.isolated_allow):
            raise Denied(f"image {image_repo(image) or '?'} is not allowed for an isolated run")
        host.update({"NetworkMode": "none", "ReadonlyRootfs": True, "CapDrop": ["ALL"]})
        out["NetworkingConfig"] = {"EndpointsConfig": {}}
        out["Labels"] = {**out["Labels"], "codecop.isolated": "1"}
    if isolated:
        # the caller's pids cap when lower than the job's; the exec container (label codecop.exec=1) never runs as root
        # (the families' builder images write their root-owned scratch and keep their user)
        asked_pids = (body.get("HostConfig") or {}).get("PidsLimit")
        if isinstance(asked_pids, int) and not isinstance(asked_pids, bool) and 0 < asked_pids < int(ctx.pids_limit):
            host["PidsLimit"] = asked_pids
        if (body.get("Labels") or {}).get("codecop.exec") == "1":
            out["User"] = "65534:65534"
    if install:
        node = isinstance(body.get("Cmd"), list) and body["Cmd"][:3] == ["node", "-e", NODE_INSTALL_SCRIPT]
        npmrc = bool(node and ctx.npmrc and ctx.npm_network and ctx.npm_proxy)
        if not ctx.install_network and not npmrc:
            raise Denied("this job has no install step")
        if not image_allowed(image, ctx.isolated_allow):
            raise Denied(f"image {image_repo(image) or '?'} is not allowed for an install")
        if not install_cmd_ok(body.get("Cmd")) or body.get("Entrypoint") not in (None, [], ""):
            raise Denied("an install runs only CodeCop's install program")
        program = body["Cmd"][2]
        required = {CARGO_SCRIPT: "rust", JAVA_SCRIPT: "maven"}.get(program)
        if required and image_repo(image) != image_repo(required):
            raise Denied("the package installer requires its own build image")
        if len(volumes) != 1 or mounts or not all(str(b).split(":")[1:2] == ["/cache"] for b in host.get("Binds") or []):
            raise Denied("an install mounts only its cache volume at /cache")
        out["Env"] = [e for e in body.get("Env") or [] if isinstance(e, str) and e.startswith(INSTALL_ENV)]
        net = ctx.npm_network if npmrc else ctx.install_network
        host.update({"NetworkMode": net, "ReadonlyRootfs": True, "CapDrop": ["ALL"]})
        out["NetworkingConfig"] = {"EndpointsConfig": {net: {}}}
        out["Labels"] = {**{k: v for k, v in out["Labels"].items() if k != NPMRC_LABEL}, "codecop.install": "1"}
        if npmrc:
            import base64
            out["Env"] += [f"CODECOP_NPMRC={base64.b64encode(ctx.npmrc.encode()).decode()}",
                           *(f"{k}={ctx.npm_proxy}" for k in ("HTTPS_PROXY", "https_proxy", "npm_config_https_proxy",
                                                             "HTTP_PROXY", "http_proxy", "npm_config_proxy"))]
            out["Labels"][NPMRC_LABEL] = "1"
    out.pop("Volumes", None) if out.get("Volumes") is None else None
    return out, volumes


def rewrite_exec(body: dict) -> dict:
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    out = dict(body)
    out["Privileged"] = False
    out.pop("User", None)
    return out


def rewrite_volume(body: dict, ctx: FilterContext) -> dict:
    if not isinstance(body, dict):
        raise Denied("malformed body", 400)
    if (body.get("Driver") or "local") != "local" or body.get("DriverOpts"):
        raise Denied("only the local volume driver without options is allowed")
    labels = {k: v for k, v in (body.get("Labels") or {}).items() if not k.startswith(("codecop.job", "codecop.runner", "codecop.org"))}
    return {"Name": body.get("Name") or "", "Driver": "local", "DriverOpts": {}, "Labels": {**labels, **ctx.labels}}


@dataclass
class Route:
    kind: str                 # pass | list | container | exec | volume | create | exec_create | volume_create | pull
    obj: str = ""             # container id/name, exec id or volume name
    hijack: bool = False


CONTAINER_READ = {"json", "logs", "stats", "top", "changes"}
ACTIVE = ("created", "running", "restarting", "paused")    # the states counted against max_containers
CONTAINER_POST = {"start", "stop", "restart", "kill", "wait", "resize"}


def route(method: str, path: str, query: str) -> Route:
    """What a request is, or Denied. `path` is without the API version prefix."""
    p = urllib.parse.unquote(path)
    if p in ("/_ping",) and method in ("GET", "HEAD"):
        return Route("pass")
    if method == "GET" and p in ("/version", "/info"):
        return Route("pass")
    if method == "GET" and p.startswith("/images/") and p.endswith("/json") and len(p) > len("/images//json"):
        return Route("pass")
    if method == "POST" and p == "/images/create":
        return Route("pull")
    if method == "GET" and p in ("/containers/json", "/volumes", "/events"):
        return Route("list")
    if method == "POST" and p == "/containers/create":
        return Route("create")
    if method == "POST" and p == "/volumes/create":
        return Route("volume_create")
    m = re.fullmatch(r"/containers/([^/]+)(?:/([a-z]+))?", p)
    if m:
        obj, action = m.group(1), m.group(2) or ""
        if method == "GET" and action in CONTAINER_READ:
            return Route("container", obj)
        if method == "POST" and action in CONTAINER_POST:
            return Route("container", obj)
        if method == "POST" and action == "exec":
            return Route("exec_create", obj)
        if method == "DELETE" and action == "":
            return Route("container", obj)
    m = re.fullmatch(r"/exec/([^/]+)/(start|resize|json)", p)
    if m:
        if (m.group(2) == "json" and method == "GET") or (m.group(2) != "json" and method == "POST"):
            return Route("exec", m.group(1), hijack=m.group(2) == "start")
    m = re.fullmatch(r"/volumes/([^/]+)", p)
    if m and method in ("GET", "DELETE"):
        return Route("volume", m.group(1))
    raise Denied(f"{method} {p} is not allowed")


# ---- the proxy ------------------------------------------------------------------------------------------------

@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str:
        name = name.lower()
        return next((v for k, v in self.headers if k.lower() == name), "")


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    line = await reader.readline()
    if not line:
        return None
    try:
        method, target, version = line.decode("latin-1").rstrip("\r\n").split(" ", 2)
    except ValueError:
        raise Denied("malformed request line", 400)
    headers = []
    while True:
        h = await reader.readline()
        if h in (b"\r\n", b"\n", b""):
            break
        k, _, v = h.decode("latin-1").partition(":")
        headers.append((k.strip(), v.strip()))
        if len(headers) > 100:
            raise Denied("too many headers", 400)
    req = Request(method.upper(), target, version, headers, b"")
    if req.header("transfer-encoding").lower() == "chunked":
        chunks, total = [], 0
        while True:
            size_line = await reader.readline()
            size = int(size_line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                break
            total += size
            if total > MAX_BODY:
                raise Denied("body too large", 413)
            chunks.append(await reader.readexactly(size))
            await reader.readline()
        req.body = b"".join(chunks)
    elif req.header("content-length"):
        n = int(req.header("content-length"))
        if n > MAX_BODY:
            raise Denied("body too large", 413)
        req.body = await reader.readexactly(n)
    return req


HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "content-length", "host", "upgrade", "te"}


def encode_request(method: str, target: str, headers: list[tuple[str, str]], body: bytes, upgrade: bool) -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: docker"]
    lines += [f"{k}: {v}" for k, v in headers if k.lower() not in HOP]
    if upgrade:
        lines += ["Connection: Upgrade", "Upgrade: tcp"]
    else:
        lines.append("Connection: close")
    if body or method in ("POST", "PUT"):
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def respond(status: int, message: str) -> bytes:
    body = json.dumps({"message": message}).encode()
    reason = {400: "Bad Request", 403: "Forbidden", 404: "Not Found", 409: "Conflict", 413: "Payload Too Large",
              502: "Bad Gateway"}.get(status, "Error")
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n").encode() + body


def inspect_answer(status: int, raw: bytes) -> bytes:
    """A container inspect answer; an install that got a registry's .npmrc (label codecop.npmrc=1) without its
    environment."""
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        doc = None
    if isinstance(doc, dict) and ((doc.get("Config") or {}).get("Labels") or {}).get(NPMRC_LABEL) == "1":
        doc["Config"]["Env"] = [e for e in doc["Config"].get("Env") or [] if not str(e).startswith(("CODECOP_NPMRC=",))]
        raw = json.dumps(doc).encode()
    reason = {200: "OK", 404: "Not Found"}.get(status, "Error")
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n").encode() + raw


class DockerFilter:
    def __init__(self, ctx: FilterContext, socket_path: str = "/var/run/docker.sock", on_deny=None):
        self.ctx = ctx
        self.socket_path = socket_path
        self.on_deny = on_deny or (lambda method, path, why: None)
        self.denied = 0

    # one request to the real daemon, answered in full
    async def upstream(self, method: str, target: str, body: bytes = b"") -> tuple[int, bytes]:
        reader, writer = await asyncio.open_unix_connection(self.socket_path)
        try:
            writer.write(encode_request(method, target, [("Content-Type", "application/json")] if body else [], body, False))
            await writer.drain()
            raw = await reader.read()
        finally:
            writer.close()
        head, _, rest = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        if b"transfer-encoding: chunked" in head.lower():
            out, pos = [], 0
            while True:
                end = rest.index(b"\r\n", pos)
                size = int(rest[pos:end].split(b";")[0], 16)
                if size == 0:
                    break
                out.append(rest[end + 2:end + 2 + size])
                pos = end + 2 + size + 2
            rest = b"".join(out)
        return status, rest

    async def _labels(self, kind: str, obj: str) -> dict | None:
        q = urllib.parse.quote(obj, safe="")
        status, body = await self.upstream("GET", f"/{kind}/{q}/json" if kind == "containers" else f"/volumes/{q}")
        if status != 200:
            return None
        data = json.loads(body or b"{}")
        return ((data.get("Config") or {}).get("Labels") if kind == "containers" else data.get("Labels")) or {}

    async def owns(self, kind: str, obj: str) -> bool:
        labels = await self._labels(kind, obj)
        # only what this filter created for this job: never the job's own gateway, phase containers or volumes
        return labels is not None and labels.get("codecop.job") == self.ctx.job_id and labels.get("codecop.role") == "sandbox"

    async def owns_exec(self, exec_id: str) -> bool:
        status, body = await self.upstream("GET", f"/exec/{urllib.parse.quote(exec_id, safe='')}/json")
        if status != 200:
            return False
        cid = (json.loads(body or b"{}") or {}).get("ContainerID") or ""
        return bool(cid) and await self.owns("containers", cid)

    async def job_container_count(self, besides: str = "") -> int:
        """This job's sandbox containers that hold or may take CPU and memory (created, running, paused: not those that
        exited, such as an engine's sandbox stopped for its saved test data), other than `besides` (a name or id)."""
        q = urllib.parse.urlencode({"all": "1", "filters": json.dumps({"label": [self.ctx.job_label, SANDBOX_ROLE],
                                                                       "status": list(ACTIVE)})})
        status, body = await self.upstream("GET", f"/containers/json?{q}")
        if status != 200:
            return 0
        rows = json.loads(body or b"[]")
        b = besides.lstrip("/")
        return sum(1 for r in rows if not b or not (str(r.get("Id", "")).startswith(b) or b in [n.lstrip("/") for n in r.get("Names") or []]))

    async def decide(self, req: Request) -> tuple[str, bytes, bool]:
        """(target, body, hijack) to send upstream, or Denied."""
        url = urllib.parse.urlsplit(req.target)
        prefix, path = split_version(url.path)
        r = route(req.method, path, url.query)
        query = url.query
        body = req.body
        if r.kind == "list":
            query = with_job_filter(query, self.ctx)
        elif r.kind == "pull":
            params = dict(urllib.parse.parse_qsl(query))
            if params.get("fromSrc") or not image_allowed(params.get("fromImage", ""), self.ctx.sandbox_allow + self.ctx.isolated_allow):
                raise Denied(f"image {image_repo(params.get('fromImage', '')) or '?'} is not allowed")
        elif r.kind == "create":
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                raise Denied("malformed body", 400)
            new, volumes = rewrite_create(parsed, self.ctx)
            for v in volumes:
                if not await self.owns("volumes", v):
                    raise Denied(f"volume {v} is not this job's")
            if await self.job_container_count() >= self.ctx.max_containers:
                raise Denied(f"a job may run at most {self.ctx.max_containers} sandbox containers at once", 409)
            body = json.dumps(new).encode()
        elif r.kind == "volume_create":
            try:
                body = json.dumps(rewrite_volume(json.loads(body or b"{}"), self.ctx)).encode()
            except ValueError:
                raise Denied("malformed body", 400)
        elif r.kind in ("container", "exec_create"):
            if not await self.owns("containers", r.obj):
                raise Denied(f"No such container: {r.obj}", 404)
            if r.kind == "exec_create" and (await self._labels("containers", r.obj) or {}).get(NPMRC_LABEL) == "1":
                raise Denied("an install with a registry's .npmrc is not exec'd into")
            if req.method == "POST" and path.endswith(("/start", "/restart")) and \
                    await self.job_container_count(besides=r.obj) >= self.ctx.max_containers:
                raise Denied(f"a job may run at most {self.ctx.max_containers} sandbox containers at once", 409)
            if r.kind == "exec_create":
                try:
                    body = json.dumps(rewrite_exec(json.loads(body or b"{}"))).encode()
                except ValueError:
                    raise Denied("malformed body", 400)
        elif r.kind == "exec":
            if not await self.owns_exec(r.obj):
                raise Denied(f"No such exec instance: {r.obj}", 404)
        elif r.kind == "volume":
            if not await self.owns("volumes", r.obj):
                raise Denied(f"No such volume: {r.obj}", 404)
        target = prefix + path + (f"?{query}" if query else "")
        upgrade = r.hijack and req.header("upgrade").lower() == "tcp"
        return target, body, upgrade

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await read_request(reader)
            if req is None:
                return
            try:
                target, body, upgrade = await self.decide(req)
            except Denied as d:
                if d.status == 403:
                    self.denied += 1
                    self.on_deny(req.method, urllib.parse.urlsplit(req.target).path, str(d))
                writer.write(respond(d.status, str(d)))
                await writer.drain()
                return
            if req.method == "GET" and re.fullmatch(r"(/v[\d.]+)?/containers/[^/]+/json", urllib.parse.urlsplit(target).path):
                status, raw = await self.upstream("GET", target)       # an inspect: never the .npmrc of an install
                writer.write(inspect_answer(status, raw))
                await writer.drain()
                return
            headers = [(k, v) for k, v in req.headers if k.lower() in ("content-type", "x-registry-auth", "accept")]
            up_r, up_w = await asyncio.open_unix_connection(self.socket_path)
            up_w.write(encode_request(req.method, target, headers, body, upgrade))
            await up_w.drain()
            await splice(reader, writer, up_r, up_w, both=upgrade)
        except (ConnectionError, asyncio.IncompleteReadError, ValueError) as e:
            log.debug("docker filter connection ended: %s", e)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def serve(self, host: str, port: int) -> asyncio.AbstractServer:
        return await asyncio.start_server(self.handle, host, port)


async def splice(c_r, c_w, u_r, u_w, both: bool) -> None:
    """Upstream's answer to the client until upstream closes; with `both` (a hijacked exec stream) also the client's
    bytes to upstream, half-closing upstream when the client half-closes."""
    async def up_to_client():
        while True:
            data = await u_r.read(65536)
            if not data:
                break
            c_w.write(data)
            await c_w.drain()
        try:
            if c_w.can_write_eof():
                c_w.write_eof()
        except (OSError, RuntimeError):
            pass

    async def client_to_up():
        while True:
            data = await c_r.read(65536)
            if not data:
                break
            u_w.write(data)
            await u_w.drain()
        try:
            if u_w.can_write_eof():
                u_w.write_eof()
        except (OSError, RuntimeError):
            pass

    tasks = [asyncio.ensure_future(up_to_client())]
    if both:
        tasks.append(asyncio.ensure_future(client_to_up()))
    try:
        await tasks[0]
    finally:
        for t in tasks[1:]:
            t.cancel()
        u_w.close()
