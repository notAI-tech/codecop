from codecop.archmap.control_compose import extract


def test_scoped_worker_fallback():
    text = """services:
  monitor:
    <<: *worker
    environment:
      <<: *worker-env
      MONITOR_ENABLED: ${MONITOR_ENABLED:-false}
      WORKER_COUNT: ${POOL_SIZE:-8}
  other:
    environment:
      MONITOR_ENABLED: "true" # independent service
"""
    assert extract("deployment/workers/compose.yaml", text) == [
        ("monitor", "MONITOR_ENABLED", "off", 6),
        ("monitor", "WORKER_COUNT", "from POOL_SIZE (8)", 7),
        ("other", "MONITOR_ENABLED", "on", 10),
    ]


def test_only_direct_entries():
    text = """x-defaults:
  environment:
    GLOBAL: 5
services:
  api:
    image: ${IMAGE:-1}
    build:
      args:
        environment:
          NESTED: true
    environment:
      MESSAGE: |
        TEXT: ${FOO:-1}
    command: |
      environment:
        UNRELATED: true
    labels:
      UNRELATED: "${FOO:-1}"
"""
    assert extract("docker-compose.dev.yml", text) == [("api", "MESSAGE", "custom", 12)]
    for path in (".env", "deployment.yaml", "compose.yaml.env"):
        assert extract(path, text) == []


def test_list_and_safe_defaults():
    text = """services:
  api:
    environment:
    - "LIMIT=${LIMIT:-42}"
    - ACCESS_TOKEN=${TOKEN:?provide credentials}
    - HOST
    - PASSWORD=1234
    - COLOR=blue
    - COUNT=${TOKEN:-1234}
    - TTL=${VARIABLE}
    - ENABLED=${ACTIVE:-true}
    volumes:
      - DATA=5
"""
    assert extract("compose.yml", text) == [
        ("api", "LIMIT", "42", 4),
        ("api", "ACCESS_TOKEN", "required", 5),
        ("api", "HOST", "unknown", 6),
        ("api", "PASSWORD", "custom", 7),
        ("api", "COLOR", "custom", 8),
        ("api", "COUNT", "custom", 9),
        ("api", "TTL", "unknown", 10),
        ("api", "ENABLED", "from ACTIVE (on)", 11),
    ]


def test_shared_environment_declared_once_and_overridden():
    text = """x-worker-env: &worker-env
  DOMAIN: ${DOMAIN:-${REGION:-}}
  ENABLED: false
x-build: &build
  SECRET: 42
services:
  a:
    environment: *worker-env
  b:
    build:
      args: *build
    environment:
      <<: *worker-env
      ENABLED: true
"""
    shared = [("&worker-env", "DOMAIN", "from REGION", 2), ("&worker-env", "ENABLED", "off", 3)]
    assert extract("compose.yaml", text) == shared + [("b", "ENABLED", "on", 14)]
    assert extract("compose.yaml", text.split("  b:")[0]) == shared
    assert extract("compose.yaml", text.replace("    environment: *worker-env", ""))[:2] == shared


def test_shared_environment_via_worker_template():
    text = """x-env: &defaults
  LIMIT: 8
x-worker: &worker
  environment: *defaults
services:
  worker:
    <<: *worker
"""
    assert extract("compose.yaml", text) == [("&defaults", "LIMIT", "8", 2)]


def test_private_comparison_and_rewired_source():
    text = """services:
  api:
    environment:
      ENABLED: ${OLD:-false}
      COLOR: ${COLOR:-blue}
      PROFILE: public
"""
    changed = text.replace("OLD", "NEW").replace("blue", "green")
    seen = {}

    def opaque(value):
        return seen.setdefault(value, f"custom-{len(seen)}")

    def values(source):
        return [row[2] for row in extract("compose.yaml", source, opaque=opaque, strict=True)]

    assert values(text) == ["from OLD (off)", "custom-0", "custom-1"]
    assert values(changed) == ["from NEW (off)", "custom-2", "custom-1"]
    assert [row[2] for row in extract("compose.yaml", text)] == ["from OLD (off)", "custom", "custom"]
