"""Focused offline JUnit tests. No build scripts, plugins or annotation processors."""
from __future__ import annotations

from pathlib import Path
import re
from shlex import quote

from . import javapackage
from .generalpackage import _safe
from .proofs.change import git
from .reviewchecks import _source

_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*")
_TEST = re.compile(r"@(?:org\.junit\.(?:jupiter\.(?:api|params)\.)?)?(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b"
                   r"|\bextends\s+(?:junit\.framework\.)?TestCase\b")


def _safe_source(name):
    return (not Path(name).is_absolute() and Path(name).as_posix() == name
            and all(_safe(p) and re.fullmatch(r"[\w$.-]+", p) for p in Path(name).parts)
            and name.endswith(".java") and Path(name).name not in ("module-info.java", "package-info.java"))


def _sources(root):
    for name in git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.java").split("\0"):
        if _safe_source(name) and _source(root, name):
            yield name


def checks(root: Path, paths: list[str]):
    """Select changed test classes and exact naming counterparts in the same module."""
    changed = {p for p in paths if _safe_source(p)}
    if not changed:
        return
    names = {}
    for path in changed:
        if "/src/main/java/" in "/" + path:
            module = ("/" + path).split("/src/main/java/")[0]
            stem = Path(path).stem
            names.setdefault(module, set()).update((stem + "Test", stem + "Tests", stem + "_Test", "Test" + stem))
    candidates = _sources(root) if names else sorted(changed)
    for path in candidates:
        module, sep, _ = ("/" + path).partition("/src/test/java/")
        if not sep or (path not in changed and Path(path).stem not in names.get(module, ())):
            continue
        file = root / path
        if not _source(root, path) or file.stat().st_size > 1 << 20:
            continue
        text = file.read_text(encoding="utf8", errors="replace")
        match = _TEST.search(text)
        package = javapackage._package(text)
        selector = (package + "." if package else "") + file.stem
        if match and _NAME.fullmatch(selector):
            base = javapackage.base(root, file)
            yield dict(path=path, line=text.count("\n", 0, match.start()) + 1, selector=selector,
                       runner="junit", base=base.relative_to(root).as_posix())


def _target(check):
    if not _safe_source(check["path"]) or not _NAME.fullmatch(check["selector"]):
        raise ValueError("Expected one JUnit class")
    rel = Path(check["path"]).relative_to(check["base"])
    if rel.stem != check["selector"].split(".")[-1] or "/src/test/java/" not in "/" + rel.as_posix():
        raise ValueError("Expected a matching Java test source")
    return rel.as_posix()


def sources(root: Path, check: dict, limit: int):
    rel = _target(check)
    base = root / check["base"]
    target = root / check["path"]
    if target.resolve() != target or javapackage.base(root, target) != base:
        raise ValueError("Java package changed")
    files = {}
    for path in _sources(root):
        if not (root / path).is_relative_to(base):
            continue
        name = (root / path).relative_to(base).as_posix()
        if not re.search(r"(?:^|/)src/(main|test)/java/", name):
            continue
        limit -= (root / path).stat().st_size
        if limit < 0 or len(files) >= 4000:
            raise ValueError("Java sources exceed the input limit")
        files[name] = (root / path).read_bytes()
    if rel not in files:
        raise ValueError("Missing JUnit source")
    return files


# A zero exit alone (e.g. an early System.exit) is insufficient. The JUnit
# summary must report at least one successful test and no failed/skipped tests.
_DRIVER = r"""
import java.nio.file.*;
import org.junit.platform.engine.discovery.DiscoverySelectors;
import org.junit.platform.launcher.core.*;
import org.junit.platform.launcher.listeners.SummaryGeneratingListener;
public final class CodeCopJUnit {
    public static void main(String[] args) throws Exception {
        Files.writeString(Path.of("/work/junit-result"), run(args));
    }
    private static String run(String[] args) {
        var request = LauncherDiscoveryRequestBuilder.request()
            .selectors(DiscoverySelectors.selectClass(args[0])).build();
        var listener = new SummaryGeneratingListener();
        LauncherFactory.create().execute(request, listener);
        var result = listener.getSummary();
        boolean missingTool = false, inaccessible = false;
        for (var failed : result.getFailures()) {
            Throwable cause = failed.getException();
            if (cause instanceof AssertionError) return "assertion";
            for (int i = 0; cause != null && i < 8; i++, cause = cause.getCause()) {
                if (cause instanceof java.lang.reflect.InaccessibleObjectException) inaccessible = true;
                if (cause instanceof java.io.IOException && cause.getMessage() != null
                    && cause.getMessage().startsWith("Cannot run program ")
                    && (cause.getMessage().contains("error=2,")
                        || cause.getMessage().contains("No such file or directory"))) missingTool = true;
            }
        }
        if (inaccessible) return "java_access";
        if (missingTool) return "missing_tool";
        if (result.getTotalFailureCount() > 0) return "incomplete";
        if (result.getTestsSucceededCount() == 0 || result.getTestsSkippedCount() > 0
            || result.getTestsAbortedCount() > 0 || result.getContainersSkippedCount() > 0
            || result.getContainersAbortedCount() > 0) return "skipped";
        return "passed";
    }
}
"""


def launch(check: dict) -> str:
    target = _target(check)
    module = ("/" + target).partition("/src/test/java/")[0].lstrip("/")
    return f"""
set -eu
exec >/work/junit.log 2>&1
test -f /deps/jars/0.jar || exit 11
mkdir -p /work/classes
cat >/work/CodeCopJUnit.java <<'JAVA'
{_DRIVER}
JAVA
module={quote('./' + module if module else '.')}
cp="/deps/jars/0.jar:/work/classes:${{module}}/src/main/resources:${{module}}/src/test/resources:/deps/jars/*"
others=$(find . -type d -path '*/src/main/java' -print | sort | paste -sd : -)
src="${{module}}/src/main/java:${{module}}/src/test/java${{others:+:$others}}"
javac -proc:none -Xprefer:source -J-Xmx512m -encoding UTF-8 -d /work/classes -cp "$cp" -sourcepath "$src" \\
    /work/CodeCopJUnit.java {quote('./' + target)} || exit 12
java -ea -Xmx512m -XX:+DisableAttachMechanism -cp "$cp" CodeCopJUnit {quote(check['selector'])} || exit 12
case "$(cat /work/junit-result)" in
    passed) exit 0 ;;
    assertion) exit 10 ;;
    skipped) exit 13 ;;
    missing_tool) exit 16 ;;
    java_access) exit 18 ;;
    *) exit 12 ;;
esac
"""
