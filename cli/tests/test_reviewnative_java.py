"""Java review selectors, offline JUnit execution and test-scoped dependencies."""
import base64
import subprocess
from types import SimpleNamespace

import pytest

from codecop import javapackage, reviewnative_java as java

MAIN = "lib/src/main/java/shop/Price.java"
TEST = "lib/src/test/java/shop/PriceTest.java"


@pytest.fixture
def project(tmp_path):
    root = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in {
        "lib/pom.xml": "<project/>",
        MAIN: "package shop; class Price { static int cost() { return 5; } }",
        TEST: """package shop;
import org.junit.jupiter.api.Test;
class PriceTest {
    @Test void check() throws Exception { assert Price.cost() == 5; }
}
""",
        "other/src/test/java/shop/PriceTest.java": "package shop; class PriceTest extends TestCase {}",
        "lib/src/test/java/shop/Keys.java": "class Keys {}",
        "lib/src/test/resources/data.json": "{}",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_counterpart_and_bounded_staging(project):
    row, = java.checks(project, [MAIN])
    assert row == dict(base="lib", runner="junit", selector="shop.PriceTest", path=TEST, line=4)
    assert list(java.checks(project, [TEST, MAIN])) == [row]
    assert list(java.checks(project, ["src/main/java/Price.java"])) == []
    (project / MAIN).with_name("Link.java").symlink_to(project / MAIN)
    files = java.sources(project, row, 4096)
    assert set(files) == {MAIN[4:], TEST[4:]}
    with pytest.raises(ValueError):
        java.sources(project, row, 1)
    with pytest.raises(ValueError):
        java.launch(dict(row, selector="PriceTest; exit 0"))
    with pytest.raises(ValueError):
        java.launch(dict(row, path="lib/src/test/java/../../PriceTest.java"))
    with pytest.raises(ValueError):
        java.launch(dict(row, selector="shop.OtherTest"))


def test_maven_and_gradle_test_dependencies(project, monkeypatch):
    base = project / "lib"
    pom = base / "pom.xml"
    pom.write_text("""<project><dependencies><dependency>
    <groupId>junit</groupId><artifactId>junit</artifactId><version>4.13.2</version><scope>test</scope>
    </dependency></dependencies></project>""")
    assert javapackage.coordinates(base) == []
    assert javapackage.coordinates(base, dev=True) == ["jar:junit:junit:4.13.2"]
    pom.unlink()
    (base / "build.gradle.kts").write_text("""dependencies {
      testImplementation("org.junit.jupiter:junit-jupiter:6.0.1")
      testRuntimeOnly("org.junit.platform:junit-platform-launcher")
    }""")
    calls = []
    monkeypatch.setattr(javapackage, "install", lambda *a, **kw: calls.append(a[3]) or (0, b"", False))
    ex = SimpleNamespace(st={"java_image": "java", "cache_volume": "test"})
    assert javapackage.prepare(ex, base) == ("", "")
    javapackage.prepare(ex, base, dev=True)
    assert base64.b64decode(calls[0][-1]).decode().splitlines() == [
        "jar:org.junit.platform:junit-platform-console-standalone:6.0.1",
        "jar:org.junit.jupiter:junit-jupiter:6.0.1",
    ]


@pytest.mark.sandbox
def test_junit_requires_completed_tests(project, monkeypatch):
    from codecop import reviewnative
    monkeypatch.setattr("codecop.reviewtools.prepare", lambda *a: "")

    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    test = project / TEST
    source = test.read_text()
    for statement, result in [
        ("assert Price.cost() == 5;", {"state": "test_passed"}),
        ("assert Price.cost() == 6;", {"state": "assertion_failed"}),
        ("org.junit.jupiter.api.Assumptions.assumeTrue(false);", {"code": "skipped"}),
        ('new ProcessBuilder("codecop-tool-that-does-not-exist").start();', {"code": "missing_tool"}),
        ('String.class.getDeclaredField("value").setAccessible(true);', {"code": "java_access"}),
        ("System.exit(0);", {"code": "setup_failed"}),
    ]:
        test.write_text(source.replace("assert Price.cost() == 5;", statement))
        row, = reviewnative.inspect(project, [MAIN])
        assert reviewnative.execute(project, row) == result
