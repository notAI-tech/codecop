"""Offline Java project checks. Repository code executes only in the sandbox."""
import base64

import pytest

from codecop import exec as X, generalpackage, javapackage as java


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    root = tmp_path / "repo"
    for path, body in {
        "settings.gradle.kts": 'include("pricing", "common")',
        "pricing/build.gradle.kts": 'dependencies { implementation(project(":common")) }',
        "common/build.gradle.kts": 'plugins { java }',
        "pricing/src/main/java/acme/Shipping.java": """package acme;
            public class Shipping {
                public static int cost(int n) { return common.Fee.calculate(n); }
            }""",
        "common/src/main/java/common/Fee.java": """package common;
            public class Fee {
                public static int calculate(int n) { return n > 0 ? n : 9; }
            }""",
    }.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(body)
    target = "pricing/src/main/java/acme/Shipping.java"
    lead = {"id": "J1", "function_at": target + ":3"}
    answer = {"file": target, "driver": "static Object scenario(JsonElement c) {return Shipping.cost(c.getAsInt());}",
              "cases": [{"case": "0", "expected": "0"}, {"case": "3", "expected": "3", "control": True}],
              "fix": [{"file": "common/src/main/java/common/Fee.java", "old": "n : 9", "new": "n : 0"}]}
    return X.Exec(root, tmp_path / "out"), root, lead, answer, {"general_max_cases": 5}


def test_workspace(project):
    ex, root, lead, answer, _ = project
    assert java.base(root, root / answer["file"]) == root
    assert "scenario(JsonElement c)" in generalpackage.prompt(root, lead)
    assert java.coordinates(root) == []
    (root / "link.java").symlink_to(root / answer["file"])
    (root / "Keys.java").write_text("ignored")
    (root / "Token.java").write_text("final class Token {}")
    sources = java.sources(root, 1 << 20)
    assert "link.java" not in sources and "Keys.java" not in sources and "Token.java" in sources
    assert java.files(answer["file"], sources)["java-target"] == "acme.Shipping"
    initial = generalpackage.source_identity(root, lead)
    assert initial != "unavailable"
    (root / "common/gradle.lockfile").write_text("org.example:foo:1.2=runtimeClasspath")
    assert initial != generalpackage.source_identity(root, lead)
    answer["driver"] = "static Object scenario(JsonElement c){return 4;}"
    assert generalpackage.run(*project)[1]
    ex.level = "snippets"
    assert not generalpackage.eligible(ex, root, lead)
    assert ex.runs == 0


def test_gradle_catalog_lock_and_installer(project, monkeypatch):
    ex, root, _, _, _ = project
    (root / "gradle").mkdir()
    (root / "gradle/libs.versions.toml").write_text("""
    [versions]
    v = "1.2"
    [libraries]
    example-api = { module = "org.example:api", version.ref = "v" }
    """)
    (root / "pricing/build.gradle.kts").write_text("""
    val fooVersion = "2.0"
    dependencies {
        implementation(libs.example.api)
        api("com.test:foo:$fooVersion")
        compileOnly 'com.example:more:1.2'
        testImplementation("test:only:3")
        // implementation("ignore:comment:0")
    }""")
    (root / "pricing/gradle.lockfile").write_text("com.test:foo:2.4=compileClasspath")
    calls = []
    monkeypatch.setattr(java, "install", lambda *args, **kwargs: calls.append(args) or (0, b"", False))
    cache = java.prepare(ex, root)
    command = calls[0][3]
    assert command[:4] == ["sh", "-c", java.JAVA_SCRIPT, "deps"]
    assert set(base64.b64decode(command[4]).decode().splitlines()) == {
        "jar:org.example:api:1.2", "jar:com.test:foo:2.4", "jar:com.example:more:1.2"}
    (root / "pricing/gradle.lockfile").write_text("com.test:foo:2.5=compileClasspath")
    assert java.prepare(ex, root) != cache


def test_maven_local_project_and_management(tmp_path):
    (tmp_path / "pom.xml").write_text("""<project xmlns="http://maven.apache.org/POM/4.0.0">
        <groupId>org.lib</groupId><artifactId>parent</artifactId><version>1</version>
        <modules><module>app</module><module>core</module></modules>
        <properties><api.version>4.2</api.version></properties>
        <dependencyManagement><dependencies>
            <dependency><groupId>ext</groupId><artifactId>api</artifactId><version>${api.version}</version></dependency>
        </dependencies></dependencyManagement>
        </project>""")
    for module in ("app", "core"):
        (tmp_path / module).mkdir()
        (tmp_path / module / "pom.xml").write_text(f"""<project>
            <parent><groupId>org.lib</groupId><artifactId>parent</artifactId><version>1</version></parent>
            <artifactId>{module}</artifactId><dependencies>
            <dependency><groupId>org.lib</groupId><artifactId>core</artifactId><version>1</version></dependency>
            <dependency><groupId>ext</groupId><artifactId>api</artifactId></dependency>
            <dependency><groupId>ext</groupId><artifactId>test</artifactId><scope>test</scope></dependency>
            </dependencies></project>""")
    assert java.base(tmp_path, tmp_path / "app/Foo.java") == tmp_path
    assert java.coordinates(tmp_path) == ["jar:ext:api:4.2"]


@pytest.mark.sandbox
def test_offline_cross_module_repair(project):
    project[0].st["install"] = False
    _, errors, m = generalpackage.run(*project)
    assert not errors and m["ok"], (errors, m)
    assert [x["before"] for x in m["rows"]] == [9, 3]
    assert m["verdict"]["proven"]


@pytest.mark.sandbox
def test_target_must_load(project):
    project[0].st["install"] = False
    project[3]["driver"] = "static Object scenario(JsonElement c) { if (c.getAsInt() < 0) return Shipping.cost(1); return c; }"
    _, errors, m = generalpackage.run(*project)
    assert not errors and not m["ok"]
    assert "Target class acme.Shipping was not loaded" in m["detail"]


@pytest.mark.parametrize("code,reason", [
    ("static Object scenario(JsonElement c){return 1;}", "Call the real Shipping"),
    ('static Object scenario(JsonElement c){/* Shipping */ return "Shipping";}', "Call the real Shipping"),
    ("static int scenario(JsonElement c){return Shipping.cost(1);}", "Expected static Object"),
    ("static Object scenario(JsonElement c){return Shipping.cost(1);", "syntax error at line"),
    ("class Helper {} static Object scenario(JsonElement c){return Shipping.cost(1);}", "Move fixture types"),
    ("static Object scenario(JsonElement c){return Shipping.cost(1);} void extra(){}", "Return only"),
])
def test_driver_feedback(project, code, reason):
    project[3]["driver"] = code
    _, errors, _ = generalpackage.run(*project)
    assert reason in errors[0]
    assert project[0].runs == 0


@pytest.mark.sandbox
def test_local_fixture_types(project):
    project[0].st["install"] = False
    project[3]["driver"] = """
        // Local class declarations describe inputs.
        static Object scenario(final JsonElement c) throws Exception {
            interface Fixture { class Key { int value = 3; } }
            record Order(int quantity) {}
            class Box { int count() { return c.getAsInt(); } }
            Order order = new Order(new Box().count());
            return Shipping.cost(Math.min(new Fixture.Key().value, order.quantity()));
        }
    """
    _, errors, m = generalpackage.run(*project)
    assert not errors and m["ok"], (errors, m)
    assert [x["before"] for x in m["rows"]] == [9, 3]
    assert m["verdict"]["proven"]
