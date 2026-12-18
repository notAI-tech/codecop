"""Java package verification. Extract declarations as data, resolve Central artifacts and compile offline.

The repository's build files, wrappers and plugins never run. The stock Maven 3.9 image provides
the JDK, Maven Resolver and the small JSON codec used for communication with a generated driver.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from .depinstall import install
from .depvolume import package_name

IMAGE = "maven:3.9-eclipse-temurin-21"
SNIPPET = "CodeCopScenario.java"

# The runner allows exactly this script. Its only variable input is a bounded list of artifact
# coordinates. Maven Resolver resolves transitive JARs without evaluating any build lifecycle.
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

START = r"""
cd /work/in
mkdir -p /work/classes
set -- /usr/share/maven/lib/gson-*.jar
cp="/work/classes:/deps/jars/*:$1"
javac -Xprefer:source -J-Xmx512m -encoding UTF-8 -proc:none -d /work/classes -classpath "$cp" -sourcepath "$(cat java-path)" CodeCopScenario.java "$(cat java-source)"
run_case() (
    rm -f /work/loaded
    java -Xmx512m -XX:+DisableAttachMechanism -Xlog:class+load=info:file=/work/loaded -cp "$cp" "$(cat java-class)" || exit 43
    grep -Fq " $(cat java-target) source: file:/work/classes/" /work/loaded || exit 45
)
"""

_DRIVER = r"""
import com.google.gson.*;
import java.util.*;
import java.io.*;
final class CodeCopScenario {
    public static void main(String[] args) throws Exception {
        var out = System.out;
        System.setOut(new PrintStream(OutputStream.nullOutputStream()));
        var input = JsonParser.parseReader(new InputStreamReader(System.in, java.nio.charset.StandardCharsets.UTF_8));
        Object value = scenario(input);
        out.print(new GsonBuilder().serializeNulls().disableHtmlEscaping().create().toJson(value));
    }
"""

_BUILD = ("pom.xml", "build.gradle", "build.gradle.kts")
_SETTINGS = ("settings.gradle", "settings.gradle.kts")
_META = (*_BUILD, *_SETTINGS, "libs.versions.toml", "gradle.lockfile")
_SKIP = {"target", "build", "out", "test", "tests", "androidTest", "testFixtures", "examples", "node_modules", "vendor", "dist"}
_PACKAGE = re.compile(r"(?m)^\s*package\s+([\w.$]+)\s*;")
_COORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*(?::[A-Za-z0-9_][A-Za-z0-9_.+-]*){1,2}")
_VAR = re.compile(r"\$\{([\w.-]+)\}|\$(\w+)")


def _regular(p):
    return not p.is_symlink() and p.is_file()


def base(root: Path, target: Path) -> Path | None:
    """Select an enclosing multi-module build when a local source dependency may be required."""
    if target.name in ("module-info.java", "package-info.java") or not target.is_relative_to(root):
        return None
    d = target.parent
    selected = None
    while True:
        if any(_regular(d / f) for f in _SETTINGS):
            return d
        if any(_regular(d / f) for f in _BUILD):
            if selected is None:
                selected = d
            elif _regular(d / "pom.xml") and (d / "pom.xml").stat().st_size < 2 << 20:
                if "<modules>" in (d / "pom.xml").read_text(errors="ignore"):
                    selected = d
        if d == root:
            return selected or root
        d = d.parent


def _walk(root: Path):
    from .generalpackage import _safe
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(n for n in dirs if n not in _SKIP and _safe(n) and ":" not in n and not (Path(d) / n).is_symlink())
        for n in sorted(names):
            p = Path(d) / n
            # Token.java is the conventional name for a parser model (e.g. lexer output).
            # Only a regular Java source is eligible. Token files in other formats stay excluded.
            if (_safe(n) or n == "Token.java") and _regular(p):
                yield p


def sources(base: Path, limit: int) -> dict[str, str]:
    out = {}
    for p in _walk(base):
        if p.suffix != ".java" or p.name in ("module-info.java", "package-info.java"):
            continue
        limit -= p.stat().st_size
        if limit < 0 or len(out) >= 4000:
            raise ValueError("Java package exceeds the exec input limit")
        out[p.relative_to(base).as_posix()] = p.read_text(encoding="utf8")
    return out


def _manifests(base):
    result = {}
    total = 0
    for p in _walk(base):
        if p.name not in _META:
            continue
        size = p.stat().st_size
        total += size
        if size > 2 << 20 or total > 8 << 20 or len(result) >= 400:
            raise ValueError("Java build metadata exceeds the package limit")
        result[p.relative_to(base).as_posix()] = p.read_text(encoding="utf8")
    return result


def identity(base: Path) -> str:
    h = hashlib.sha256((JAVA_SCRIPT + START + _DRIVER).encode())
    for path, text in sorted(_manifests(base).items()):
        h.update(path.encode() + b"\0" + hashlib.sha256(text.encode()).digest())
    return h.hexdigest()


def _expand(text, props):
    for _ in range(5):
        if "$" not in text or len(text) > 256:
            break
        text = _VAR.sub(lambda m: props.get(m[1] or m[2], m[0]), text)
    return text


def _maven(poms, *, dev=False):
    docs, local, versions, imports, parents = {}, set(), {}, [], []
    for path, raw in poms.items():
        if "<!DOCTYPE" in raw or "<!ENTITY" in raw:
            raise ValueError("Unsupported Maven XML declaration")
        try:
            doc = ET.fromstring(raw)
        except ET.ParseError:
            raise ValueError("Check pom.xml syntax") from None
        for node in doc.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        group = doc.findtext("groupId") or doc.findtext("parent/groupId", "")
        version = doc.findtext("version") or doc.findtext("parent/version", "")
        local.add(f"{group}:{doc.findtext('artifactId')}")
        props = dict(docs.get(path.parent, (None, {}))[1])
        props.update({"project.groupId": group, "project.version": version, "pom.version": version})
        props.update({x.tag: (x.text or "").strip() for x in doc.findall("properties/*")})
        docs[path] = doc, props

    def coords(dep, props):
        g, a, v = (_expand(dep.findtext(key, "").strip(), props) for key in ("groupId", "artifactId", "version"))
        return f"{g}:{a}", v

    for doc, props in docs.values():
        parent = doc.find("parent")
        if parent is not None:
            ga, v = coords(parent, props)
            if ga not in local and v:
                parents.append(f"{ga}:{v}")
        for dep in doc.findall("dependencyManagement/dependencies/dependency"):
            ga, v = coords(dep, props)
            if dep.findtext("scope") == "import" and v and ga not in local:
                imports.append(f"{ga}:{v}")
            elif v:
                versions[ga] = v

    jars = []
    for doc, props in docs.values():
        for dep in doc.findall("dependencies/dependency"):
            scope = dep.findtext("scope", "").strip()
            if scope in ("system", "import") or (scope == "test" and not dev) or dep.findtext("type", "jar") != "jar":
                continue
            ga, version = coords(dep, props)
            if ga in local:
                continue
            version = version or versions.get(ga, "")
            jars.append(ga + (":" + version if version else ""))
    return jars, imports + parents


def _gradle(meta, *, dev=False):
    versions, aliases, props, jars, imports = {}, {}, {}, [], []
    for path, raw in meta.items():
        if path.endswith("gradle.lockfile"):
            for line in raw.splitlines():
                name = line.partition("=")[0]
                if _COORD.fullmatch(name) and name.count(":") == 2:
                    ga, v = name.rsplit(":", 1)
                    versions[ga] = v
        if path.endswith("libs.versions.toml"):
            catalog = tomllib.loads(raw)
            for key, info in catalog.get("libraries", {}).items():
                if isinstance(info, str):
                    spec = info
                else:
                    module = info.get("module") or f"{info.get('group')}:{info.get('name')}"
                    ver = info.get("version")
                    if isinstance(ver, dict):
                        ver = catalog.get("versions", {}).get(ver.get("ref"))
                    spec = module + (f":{ver}" if ver else "")
                aliases[re.sub(r"[-_]", ".", key)] = spec
    for path, raw in meta.items():
        if Path(path).name not in _BUILD[1:] or (dev and "buildSrc" in Path(path).parts):
            continue
        raw = re.sub(r"/\*.*?\*/|//[^\n]*", "", raw, flags=re.S)
        props.update(re.findall(r"""\b(\w+)\s*=\s*['"]([\w.+-]+)['"]""", raw))
        pattern = (r"\b(api|implementation|compileOnly|compile|runtimeOnly|testImplementation|testRuntimeOnly|testCompileOnly|testCompile)"
                   r"""\b[ (\t]*((?:enforcedPlatform|platform)\s*\()?\s*(?:['"]([^'"\n]+)['"]|libs\.([\w.]+))""")
        for scope, platform, spec, name in re.findall(pattern, raw):
            if scope.startswith("test") and not dev:
                continue
            parts = _expand(spec or aliases.get(name, ""), props).split(":")
            ga = ":".join(parts[:2])
            if ga in versions:
                parts = [*parts[:2], versions[ga]]
            (imports if platform else jars).append(":".join(parts))
    return jars, imports


def coordinates(base: Path, *, dev=False):
    meta = _manifests(base)
    poms = {Path(n).parent: s for n, s in meta.items() if Path(n).name == "pom.xml"}
    try:
        jars, parents = _maven(poms, dev=dev) if poms else _gradle(meta, dev=dev)
    except (TypeError, AttributeError, KeyError, RecursionError, tomllib.TOMLDecodeError):
        raise ValueError("Cannot read Java build declarations") from None
    records = []
    if any(j.count(":") == 1 for j in jars):
        records += ["pom:" + p for p in parents if _COORD.fullmatch(p)]
    records += ["jar:" + j for j in jars if _COORD.fullmatch(j)]
    return list(dict.fromkeys(records))


def prepare(ex, base: Path, *, dev=False):
    deps = coordinates(base, dev=dev)
    if dev:
        # The standalone distribution includes Jupiter, Vintage and the console.
        deps = [d for d in deps if d != "jar:org.junit.platform:junit-platform-launcher"]
        version = next((d.rsplit(":", 1)[-1] for d in deps if re.fullmatch(
            r"jar:org\.junit\.jupiter:junit-jupiter(?:-api)?:6\.\d+\.\d+", d)), "1.11.4")
        deps.insert(0, f"jar:org.junit.platform:junit-platform-console-standalone:{version}")
    if not deps:
        return "", ""
    payload = base64.b64encode("\n".join(deps).encode()).decode()
    if len(payload) > 120000:
        raise ValueError("Java dependencies exceed the installer input limit")
    image = ex.st["java_image"]
    key = hashlib.sha256((image + identity(base) + payload).encode()).hexdigest()[:32]
    volume = package_name(f"{ex.st['cache_volume']}-java-{key}")
    cmd = ["sh", "-c", JAVA_SCRIPT, "deps", payload]
    rc, _, _ = install(ex, volume, image, cmd, {}, "maven", requirements=len(deps))
    if rc:
        raise ValueError("Java dependency resolution failed, check versions and Maven Central access")
    return volume, "jars"


def _package(source):
    m = _PACKAGE.search(source)
    return m[1] if m else ""


def prompt(base: Path, rel: str) -> str:
    return (f"Java 21. Provide only static Object scenario(JsonElement c) throws Exception {{ ... }} in the same "
            f"package as {Path(rel).stem}. Use the actual {Path(rel).stem} API in each case. "
            "com.google.gson.*, java.io.* and java.util.* are imported. Use c.getAsInt(), c.getAsString() "
            "or c.getAsJsonObject().get(...). Return a JSON-serializable observation. "
            "Local classes, interfaces and records inside scenario may supply input data. No extra top-level declarations, "
            "imports, main, build commands or mocks. Exercise the target on controls too.")


def driver(driver: str, rel: str, files: dict) -> str:
    from tree_sitter import Parser
    from .discover.base import walk_tree
    from .discover.java import LANG

    target = Path(rel).stem
    tree = Parser(LANG).parse(driver.encode())
    root = tree.root_node
    signature = "static Object scenario(JsonElement c)"
    if root.has_error:
        error = next((n for n in walk_tree(root) if n.is_error or n.is_missing), root)
        raise ValueError(f"Java syntax error at line {error.start_point.row + 1}, column {error.start_point.column + 1}. "
                         f"Return only {signature} with a method body.")
    declarations = [n for n in root.named_children if n.type not in ("line_comment", "block_comment")]
    if len(declarations) != 1 or declarations[0].type != "method_declaration":
        raise ValueError(f"Return only {signature}. Move fixture types inside the method and omit imports and wrappers.")
    method = declarations[0]
    body = method.child_by_field_name("body")
    params = method.child_by_field_name("parameters")
    args = [n for n in params.named_children if n.type not in ("line_comment", "block_comment")]
    static = any(child.type == "static" for n in method.children if n.type == "modifiers" for child in n.children)
    if (body is None or not static or method.child_by_field_name("name").text != b"scenario"
            or method.child_by_field_name("type").text != b"Object" or len(args) != 1
            or args[0].type != "formal_parameter" or args[0].child_by_field_name("type").text != b"JsonElement"
            or args[0].child_by_field_name("dimensions") or method.child_by_field_name("dimensions")):
        raise ValueError(f"Expected {signature} with a body. Optional throws Exception is allowed.")
    if not any(n.type in ("identifier", "type_identifier") and n.text == target.encode() for n in walk_tree(body)):
        raise ValueError(f"Call the real {target} API inside scenario for each trigger and control.")
    package = _package(files[rel])
    return (f"package {package};\n" if package else "") + _DRIVER + driver + "\n}\n"


def files(rel: str, files: dict) -> dict[str, str]:
    """Source paths let javac compile only the referenced files, including sibling modules."""
    roots = set()
    for name, source in files.items():
        p = Path(name).parent
        package = _package(source).split(".")
        if tuple(package) == p.parts[-len(package):]:
            p = p.parents[len(package) - 1]
        roots.add((Path("repo") / p).as_posix())
    package = _package(files[rel])
    prefix = package + "." if package else ""
    return {"java-path": ":".join(sorted(roots)), "java-class": prefix + "CodeCopScenario",
            "java-source": "repo/" + rel, "java-target": prefix + Path(rel).stem}
