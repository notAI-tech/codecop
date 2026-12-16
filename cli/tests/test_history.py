"""Learnings from a repository's own fix history (history.py, kinds/listed): mining without a model, the build pass's
checks, the stored entries, the rule read mechanically, and what `context`, the listing and a scan make of them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codecop import history as H, learnings as L


@pytest.fixture(autouse=True)
def history_on(monkeypatch):
    monkeypatch.delenv("CODECOP_HISTORY", raising=False)
    yield


def git(root: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "PATH": __import__("os").environ["PATH"], "HOME": str(root)}
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True, env=env).stdout


def commit(root: Path, files: dict, message: str) -> str:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD").strip()


def body(n: int, marker: str = "") -> str:
    return "".join(f"def f{i}():\n    return {i}{marker if i == 3 else ''}\n\n" for i in range(n))


@pytest.fixture()
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"app/a.py": body(6), "README.md": "x\n"}, "feat: first feature")
    return root


def fixes(root: Path, n: int, start: int = 0) -> list[str]:
    """`n` fix commits, each rewriting a line an earlier feature commit wrote."""
    out = []
    for i in range(start, start + n):
        commit(root, {f"app/m{i}.py": body(5)}, f"feat: module {i}")
        out.append(commit(root, {f"app/m{i}.py": body(5, " + 1")}, f"fix: module {i} returned the wrong number"))
    return out


# ---- mining -----------------------------------------------------------------------------------------------------------------

def test_mine_keeps_only_trusted_pairs_and_reads_only_new_commits(repo):
    intro = commit(repo, {"app/b.py": body(6)}, "feat: b")
    fix = commit(repo, {"app/b.py": body(6, " * 2")}, "fix: b doubled the third value wrongly")
    commit(repo, {"app/b.py": body(6, " * 2") + "def extra():\n    return 1\n"}, "fix: add the missing helper")     # only adds lines
    commit(repo, {"app/a.py": body(6, " - 1")}, "feat: change a")                                                    # no fix word
    commit(repo, {"app/c.py": body(4)}, "Merge of the import: sync upstream")
    commit(repo, {"app/c.py": body(4, " + 9")}, "fix: c after the sync")                                           # introducer is a bulk commit
    commit(repo, {"app/a.py": body(6, " - 2")}, "fix lint")                                                        # not a fix
    state = H.load_state(repo)
    rep = H.mine(repo, state)
    assert [p["fix"] for p in state["pairs"] if p["intro"]] == [fix]
    assert sum(1 for p in state["pairs"] if not p["intro"]) == 2          # only added lines; a bulk introducer: fixes, no cause named
    p = next(p for p in state["pairs"] if p["intro"])
    assert p["intro"] == intro[:12] and p["files"] == ["app/b.py"] and p["review"] is False and "an" not in p
    assert rep["new"] == 3 and rep["paired"] == 1 and rep["commits"] == 8 and state["head"] and H.trusted(state) == 1
    H.save_state(repo, state)
    assert not (repo / ".codecop-learnings").exists() and H.state_path(repo).exists() and repo not in H.state_path(repo).parents
    # nothing new: nothing read; then one more fix: only the new commits
    again = H.mine(repo, H.load_state(repo))
    assert again["commits"] == 0 and again["new"] == 0
    more = fixes(repo, 1)
    state = H.load_state(repo)
    rep = H.mine(repo, state)
    assert rep["commits"] == 2 and rep["new"] == 1 and [p["fix"] for p in state["pairs"] if p["intro"]] == [more[0], fix]


def test_same_pull_request_fix_is_caught_in_review(repo):
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, {"app/pr.py": body(6)}, "feat: pr work")
    commit(repo, {"app/pr.py": body(6, " + 5")}, "fix: review found the wrong value")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"other.txt": "1\n"}, "chore: other")
    git(repo, "merge", "-q", "--no-ff", "feature", "-m", "Merge pull request #12 from team/feature")
    state = H.load_state(repo)
    H.mine(repo, state)
    assert [(p["pr"], p["review"]) for p in state["pairs"]] == [(12, True)]


def test_partial_clone_is_not_read_and_shallow_is_said(repo, tmp_path):
    fixes(repo, 2)
    git(repo, "config", "remote.origin.promisor", "true")
    state = H.load_state(repo)
    rep = H.mine(repo, state)
    assert "partial clone" in rep["why"] and not state["pairs"]
    said = []
    assert H.run(repo, tmp_path / "out", allow_agent=True, runner=Never(), log=said.append)["mine"]["why"]
    assert "partial clone" in said[0] and "none" in said[0]
    git(repo, "config", "--unset", "remote.origin.promisor")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "2", f"file://{repo}", str(shallow)], check=True, capture_output=True)
    state = H.load_state(shallow)
    rep = H.mine(shallow, state)
    assert rep["shallow"] is True and state["shallow"] is True and len(state["pairs"]) <= 1      # the cut's own lines are nobody's
    assert H.mine(tmp_path, H.load_state(tmp_path))["why"] == "no git history here"


def test_git_never_fetches():
    env = H._env()
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"


# ---- the rule ---------------------------------------------------------------------------------------------------------------

def listed_repo(root: Path, n: int = 12, leave_out: tuple = (10,)) -> None:
    files = {f"migrations/{i:03d}_step.sql": f"-- {i}\n" for i in range(n)}
    files["src/schema.rs"] = "const ALL: &[&str] = &[\n" + "".join(
        f'    include_str!("../migrations/{i:03d}_step.sql"),\n' for i in range(n) if i not in leave_out) + "];\n"
    commit(root, files, "feat: migrations")


RULE = {"every": "migrations/*.sql", "in": "src/schema.rs", "as": "name"}


def test_rule_reads_both_sides(repo):
    listed_repo(repo)
    got = H.evaluate(repo, RULE)
    assert got["items"] == 12 and got["listed"] == 11 and got["missing"] == [{"item": "010_step.sql", "file": "migrations/010_step.sql", "line": 1}]
    # the stem, and a name that is only part of another name is not listed
    assert H.evaluate(repo, {**RULE, "as": "stem"})["missing"][0]["item"] == "010_step"
    (repo / "src/schema.rs").write_text((repo / "src/schema.rs").read_text().replace("011_step.sql", "x011_step.sql"))
    assert "does not describe" in H.evaluate(repo, RULE)["error"]          # 2 of 12 missing now: over the share


def test_rule_that_calls_too_much_missing_is_wrong(repo):
    listed_repo(repo, leave_out=(3, 5, 8))
    assert "does not describe this list" in H.evaluate(repo, RULE)["error"]
    assert "not a file" in H.evaluate(repo, {**RULE, "in": "src/nope.rs"})["error"]
    assert "no file matches" in H.evaluate(repo, {**RULE, "every": "nothing/*.sql"})["error"]
    assert "too few" in H.evaluate(repo, {"every": "src/*.rs", "in": "README.md"})["error"] or "no file" in H.evaluate(repo, {"every": "src/*.rs", "in": "README.md"})["error"]
    for bad in ({"every": "../x/*.sql", "in": "a"}, {"every": "/etc/*", "in": "a"}, {"every": "a/*", "in": "../b"}, {"every": "a/*", "in": "b", "entries": "("},
                {"every": "a/*", "in": "b", "entries": "no group"}):
        assert H.clean_rule(bad) is None


def test_rule_over_entries_inside_files(repo):
    paths = [f"/page-{i}" for i in range(10)]
    commit(repo, {"web/routes.ts": "".join(f"  p{i}: '{p}',\n" for i, p in enumerate(paths)) + "  d: '/page-1/:id',\n",
                  "server/allow.rs": "".join(f'    "{p}",\n' for p in paths if p != "/page-7") + '    "/page-7/{id}",\n'}, "feat: pages")
    rule = {"every": "web/**/routes.ts", "entries": r"'(/[a-z0-9/-]+)'", "in": "server/allow.rs"}
    got = H.evaluate(repo, rule)
    assert got["items"] == 10 and got["missing"] == [{"item": "/page-7", "file": "web/routes.ts", "line": 8}]
    assert H.rule_words(H.clean_rule(rule)) == "every entry of web/**/routes.ts must also be listed in server/allow.rs"


def test_a_link_out_of_the_repository_is_not_read(repo, tmp_path):
    listed_repo(repo)
    outside = tmp_path / "outside.rs"
    outside.write_text("secret")
    (repo / "src/link.rs").symlink_to(outside)
    assert "not a file of this repository" in H.evaluate(repo, {**RULE, "in": "src/link.rs"})["error"]


# ---- the build pass ---------------------------------------------------------------------------------------------------------

class Fake:
    repo_only = False

    def __init__(self, output=None, error=None, cost=1.25):
        self.output, self.error, self.cost, self.calls, self.prompt = output, error, cost, 0, ""

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        self.calls += 1
        self.prompt = prompt
        assert self.repo_only is True and max_budget_usd <= H.MAX_USD, "reads stay inside the repository, under the cap"
        if self.error:
            raise self.error
        out = self.output(prompt) if callable(self.output) else self.output
        return AgentResult(output=out, cost_usd=self.cost, duration_s=40.0, model="m")


class Never(Fake):
    def run(self, *a, **k):
        raise AssertionError("no model may be asked")


def learning(**over) -> dict:
    return {"title": "Migration files added but not registered", "what_goes_wrong": "A migration runs only when src/schema.rs lists it. "
            "Several were added without that, so their tables never existed.", "areas": ["migrations", "src/schema.rs"],
            "evidence": ["F1", "F2"], "about_code": True, "keeps": "",
            "rule": {"every": "migrations/*.sql", "entries": "", "listed_in": "src/schema.rs", "written_as": "name"}, **over}


def built(repo: Path, tmp_path: Path, output, n_fixes: int = 6, n_listed: int = 12, **kw):
    listed_repo(repo, n_listed)
    fixes(repo, n_fixes)
    said: list[str] = []
    fake = Fake(output)
    rep = H.run(repo, tmp_path / "out", allow_agent=True, runner=fake, log=said.append, **kw)
    return rep, L.Store(repo, tmp_path / "out"), fake, said


def test_build_stores_checked_learnings_as_ordinary_notes(repo, tmp_path):
    out = {"learnings": [
        learning(),
        learning(title="One fix, no rule", evidence=["F3"], rule=None),
        learning(title="Cites a fix nobody showed", evidence=["F1", "F999"], rule=None),
        learning(title="Local test changes land on main and get reverted", about_code=False, rule=None),
        learning(title="Holds a key", what_goes_wrong="Set api_key=sk-abcdefghijklmnopqrstuvwxyz012345 in the client.", rule=None),
        learning(title="Wrong number returned by modules", what_goes_wrong="Modules under app return a number that is off by one.",
                 areas=["app", "no/such/dir"], evidence=["F3", "F4", "F4"], rule={"every": "app/*.py", "entries": "", "listed_in": "README.md", "written_as": "name"}),
    ]}
    rep, store, fake, said = built(repo, tmp_path, out)
    b = rep["build"]
    assert b["learnings"] == 2 and b["rules"] == 1 and b["cost_usd"] == 1.25 and fake.calls == 1
    assert sorted(d["why"].split(" (")[0] for d in b["dropped"]) == [
        "about how people work, not about the code", "it cites a fix that is not among the cards", "its words did not pass the text filter",
        "one fix and no rule that holds"]
    assert b["rules_dropped"] and "Wrong number" in b["rules_dropped"][0]["title"]
    es = {e["title"]: e for e in store.entries() if H.is_history(e)}
    e = es["Migration files added but not registered"]
    assert (e["kind"], e["scope"], e["basis"], e["by"], e["source"]["rule"]) == ("caveat", "code", "code", "codecop", "history")
    assert e["about"] == ["dir:migrations", "file:src/schema.rs"]
    h = H.facts(e)
    assert h["n"] == 2 and len(h["fixes"]) == 2 and all(H.FIX_ID.match(x) for x in h["fixes"]) and h["rule"] == RULE and h["last"]
    other = es["Wrong number returned by modules"]
    assert other["about"] == ["dir:app"] and H.facts(other)["n"] == 2 and "rule" not in H.facts(other)
    # nothing in the repository; the file reads back the same; the cards carried the fix messages, the prompt names the cap
    assert not (repo / ".codecop-learnings").exists()
    assert L.Store(repo, tmp_path / "out").get(e["id"])["value"] == e["value"]
    assert "[F1]" in fake.prompt and "returned the wrong number" in fake.prompt and "10%" in fake.prompt
    assert "Learnings built: 2 (2 new, 0 updated, 1 with a rule), 4 dropped · $1.25" in said[-1]
    # the spend is in a ledger under the out dir, where a job's accounting reads it
    led = json.loads((tmp_path / "out" / "history" / "agent_ledger.json").read_text())
    assert round(sum(c["cost_usd"] for r in led["runs"] for c in r["calls"]), 2) == 1.25
    # never one of CodeCop's own prompt notes
    assert L.prompt_block(store.entries(), [], store.settings, files=["migrations/001_step.sql"]) == ""


def test_no_agent_builds_nothing_and_says_so(repo, tmp_path, monkeypatch):
    from codecop import agent
    listed_repo(repo)
    fixes(repo, 6)
    said: list[str] = []
    rep = H.run(repo, tmp_path / "out", allow_agent=False, runner=Never(), log=said.append)
    assert rep["build"] == {"skipped": "no_agent"} and "No learnings were built" in said[-1] and rep["learnings"] == 0
    monkeypatch.setattr(agent.ClaudeRunner, "available", lambda self: False)
    monkeypatch.setenv("CODECOP_AGENT", "claude")
    rep = H.run(repo, tmp_path / "out", allow_agent=True, log=said.append)
    assert rep["build"]["no_agent"] and "no coding agent or model key is set up" in said[-1]
    # too few fixes: nothing is asked
    few = tmp_path / "few"
    few.mkdir()
    git(few, "init", "-q", "-b", "main")
    commit(few, {"a.py": body(4)}, "feat: a")
    commit(few, {"a.py": body(4, " + 1")}, "fix: a")
    rep = H.run(few, tmp_path / "out2", allow_agent=True, runner=Never(), log=said.append)
    assert "too few" in rep["due"] and "build" not in rep


def test_failed_build_is_not_paid_for_again_at_once(repo, tmp_path):
    listed_repo(repo)
    fixes(repo, 6)
    said: list[str] = []
    fake = Fake(error=RuntimeError("timed out"))
    rep = H.run(repo, tmp_path / "out", allow_agent=True, runner=fake, log=said.append)
    assert "error" in rep["build"] and "failed" in said[-1]
    rep = H.run(repo, tmp_path / "out", allow_agent=True, runner=Never(), log=said.append)
    assert "failed" in rep["due"] and "build" not in rep


def test_refresh_after_enough_new_fixes_continues_a_learning(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(H, "REFRESH_AFTER", 3)
    rep, store, fake, _ = built(repo, tmp_path, {"learnings": [learning()]})
    eid = rep["build"]["added"][0]
    first = H.facts(store.get(eid))
    # two new fixes: not yet; a third: built again, the same entry gains the new fix
    fixes(repo, 2, start=20)
    rep = H.run(repo, tmp_path / "out", allow_agent=True, runner=Never())
    assert "2 new fixes since the last build" in rep["due"]
    fixes(repo, 1, start=30)
    again = Fake({"learnings": [learning(evidence=["F1"], keeps=eid, rule=None), learning(title="Another", evidence=["F1", "F999"], rule=None)]})
    rep = H.run(repo, tmp_path / "out", allow_agent=True, runner=again)
    assert rep["build"]["updated"] == [eid] and not rep["build"]["added"] and eid in again.prompt
    now = H.facts(L.Store(repo, tmp_path / "out").get(eid))
    assert now["n"] == first["n"] + 1 and now["fixes"][1:] == first["fixes"] and now["rule"] == RULE
    # a learning a person retired is not written again
    store = L.Store(repo, tmp_path / "out")
    store.retire(eid, by="user:dev", why="not a problem here")
    H.store_learnings(store, H.validate(repo, {"learnings": [learning(evidence=["F2", "F3"])]}, H.cards(repo, H.load_state(repo)["pairs"])[1])[0], "abc")
    assert [e["status"] for e in L.Store(repo, tmp_path / "out").entries() if H.is_history(e)] == ["retired"]


def test_stale_when_old_and_its_paths_are_gone(repo, tmp_path):
    rep, store, _, _ = built(repo, tmp_path, {"learnings": [learning()]})
    eid = rep["build"]["added"][0]
    assert H.upkeep(store, repo, today="2099-01-01") == []                    # old, but the paths are there
    commit(repo, {"gone.txt": "x\n"}, "chore: x")
    git(repo, "rm", "-rq", "migrations", "src")
    assert H.upkeep(store, repo) == []                                        # paths gone, a fix was seen lately
    assert H.upkeep(store, repo, today="2099-01-01") == [eid]
    e = L.Store(repo, tmp_path / "out").get(eid)
    assert e["status"] == "stale" and e["stale_why"] == "path_gone"
    # the store's own upkeep leaves a history learning to this rule
    rep = L.upkeep(L.Store(repo, tmp_path / "out"), dry_run=True)
    assert not rep["retired"]


def test_pull_request_cards_of_a_job(repo, tmp_path):
    listed_repo(repo)
    fixes(repo, 2)
    state = H.load_state(repo)
    H.mine(repo, state)
    state["pairs"][0]["pr"] = 7
    d = tmp_path / "learn"
    d.mkdir()
    (d / H.PULLS).write_text(json.dumps({"pulls": [
        {"number": 7, "title": "Fix module numbers", "body": "The module returned the wrong number because the offset was added twice.", "merged_at": "2026-01-02T00:00:00Z"},
        {"number": 9, "title": "Fix unregistered migration", "body": "A migration was added but never listed in schema.rs.", "merged_at": "2026-01-03"},
        {"number": 10, "title": "Release to main", "body": "fix things"}, {"number": 11, "title": "Add a page", "body": "new page"}, {"number": "x"}]}))
    text, ids = H.cards(repo, state["pairs"], H.load_pulls(d))
    assert "PR #7 Fix module numbers" in text and "PR description: The module returned" in text
    assert "[P9] 2026-01-03 fix pull request: Fix unregistered migration" in text and "P10" not in ids and "P11" not in ids and "P7" not in ids
    assert ids["F1"]["id"] == "#7" and ids["P9"] == {"id": "#9", "key": "pr9", "review": False, "at": ids["P9"]["at"]}
    assert H.load_pulls(tmp_path / "none") == {} and H.load_pulls(None) == {}


# ---- the state between jobs (CodeCop's runner: the job document carries it in, the job returns it) -----------------------

def job_dir(tmp_path: Path, name: str, state: dict | None, learnings: Path | None = None) -> Path:
    """A job's learnings dir as the runner seeds it: the state the server kept, the store the server sends."""
    import shutil
    d = tmp_path / name
    if learnings is not None:
        shutil.copytree(learnings, d)
    d.mkdir(exist_ok=True)
    if state is not None:
        (d / H.HOSTED_STATE).write_text(json.dumps(state))
    return d


def test_state_carried_between_jobs_reads_only_new_commits_and_builds_the_same(repo, tmp_path, monkeypatch):
    first = tmp_path / "job1"
    monkeypatch.setenv(L.ENV_DIR, str(first))
    rep, _, fake, _ = built(repo, tmp_path, {"learnings": [learning()]})
    assert fake.calls == 1 and rep["build"]["learnings"] == 1 and rep["mine"]["commits"] > 0
    returned = json.loads((first / H.HOSTED_STATE).read_text())     # what the job sends back
    # the next job: the same state seeded, nothing new: nothing read, no build; the cards it would build from are the same
    monkeypatch.setenv(L.ENV_DIR, str(job_dir(tmp_path, "job2", returned, first)))
    same = H.run(repo, tmp_path / "out2", allow_agent=True, runner=Never())
    assert same["mine"]["commits"] == 0 and "build" not in same and "0 new fixes" in same["due"]
    assert H.cards(repo, H.load_state(repo)["pairs"]) == H.cards(repo, returned["pairs"])
    # one more fix: only its two commits are read, and one new fix starts no build
    fixes(repo, 1, start=40)
    again = H.run(repo, tmp_path / "out2", allow_agent=True, runner=Never())
    assert again["mine"]["commits"] == 2 and again["mine"]["new"] == 1 and "1 new fix since the last build" in again["due"]
    # with no state (the first job of a repository, or none kept), the whole history is read again
    monkeypatch.setenv(L.ENV_DIR, str(job_dir(tmp_path, "job3", None)))
    fresh = H.run(repo, tmp_path / "out3", allow_agent=True, runner=Fake({"learnings": []}))
    assert fresh["mine"]["commits"] > 2 and fresh["build"]["learnings"] == 0


def test_incompatible_state_is_read_again_never_an_error(repo, tmp_path, monkeypatch):
    fixes(repo, 2)
    for bad in ({"version": 99, "head": "0" * 40, "pairs": []}, {"version": 1, "pairs": "x"}, [1, 2], "not json at all"):
        d = tmp_path / f"job{abs(hash(str(bad)))}"
        d.mkdir()
        (d / H.HOSTED_STATE).write_text(bad if isinstance(bad, str) else json.dumps(bad))
        monkeypatch.setenv(L.ENV_DIR, str(d))
        state = H.load_state(repo)
        assert state["version"] == H.STATE_VERSION and state["pairs"] == [] and not state.get("head")
        assert H.mine(repo, state)["commits"] == 5 and len(state["pairs"]) == 2


def test_rewritten_history_is_read_again_without_counting_old_fixes_as_new(repo, tmp_path):
    fixes(repo, 3)
    base = git(repo, "rev-parse", "HEAD").strip()
    fixes(repo, 2, start=10)
    state = H.load_state(repo)
    H.mine(repo, state)
    assert H.trusted(state) == 5
    # a force push: the last two features and fixes rewritten (new ids, the same messages), one new fix on top
    git(repo, "reset", "-q", "--hard", base)
    commit(repo, {"notes.txt": "rebased\n"}, "chore: notes")
    fixes(repo, 2, start=10)
    fixes(repo, 1, start=20)
    rep = H.mine(repo, state)
    assert rep.get("rewritten") is True
    heads = set(git(repo, "rev-list", "HEAD").split())
    assert all(p["fix"] in heads for p in state["pairs"]) and len(state["pairs"]) == 6
    assert H.trusted(state) == 6, "the rewritten fixes were read before: only the new one counts"
    assert state["counts"]["commits"] == len(heads) and state["counts"]["fix_commits"] == 6      # read again from the start
    # an unknown last commit (a state from somewhere else) is the same: read again
    state["head"] = "f" * 40
    assert H.mine(repo, state).get("rewritten") is True and len(state["pairs"]) == 6 and H.trusted(state) == 6


def test_a_jobs_state_is_trimmed_keeping_the_newest_fixes_and_the_counts(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(H, "REFRESH_AFTER", 3)
    fixes(repo, 8)
    state = H.load_state(repo)
    H.mine(repo, state)
    state["built"] = {"head": state["head"], "at": "x", "fixes": 7, "cost_usd": 1.0}
    size = len(json.dumps(state, separators=(",", ":")))
    small = H.compact(state, size // 2)
    assert len(json.dumps(small, separators=(",", ":"))) <= size // 2 and 0 < len(small["pairs"]) < 8
    assert small["pairs"] == state["pairs"][:len(small["pairs"])] and small["trimmed"] == 8 - len(small["pairs"])
    assert H.trusted(small) == H.trusted(state) == 8 and H.due(small) == H.due(state) and small["head"] == state["head"]
    assert H.compact(state) is state                        # under the bound: as it is
    # a job's learnings dir: written trimmed; on this machine: as it is
    monkeypatch.setattr(H, "HOSTED_STATE_BYTES", size // 2)
    monkeypatch.setenv(L.ENV_DIR, str(tmp_path / "job"))
    H.save_state(repo, state)
    assert len((tmp_path / "job" / H.HOSTED_STATE).read_bytes()) <= size // 2


# ---- what an agent, a person and a scan read --------------------------------------------------------------------------------

def test_context_listing_and_the_scan_finding(repo, tmp_path, monkeypatch):
    rep, store, _, _ = built(repo, tmp_path, {"learnings": [learning(), learning(
        title="Wrong number returned by modules", what_goes_wrong="Modules under app return a number that is off by one.", areas=["app"],
        evidence=["F3", "F4"], rule=None)]}, n_listed=30)
    es = store.entries()
    lines = H.context_lines(es, ["migrations/010_step.sql"], repo)
    assert lines[0].startswith("This went wrong here before: Migration files added but not registered — 2 fixes (")
    assert lines[1] == "Not listed now: 010_step.sql is not in src/schema.rs (29 of 30 are)."
    assert H.context_lines(es, ["migrations/001_step.sql"], repo)[1:] == []           # listed: only the note
    assert H.context_lines(es, ["app/m1.py"], repo) == [f"This went wrong here before: Wrong number returned by modules — {H.fixes_words(H.facts(next(e for e in es if 'Wrong' in e['title'])))}"]
    assert H.context_lines(es, ["README.md"], repo) == []
    assert H.context_lines(es, ["src/schema.rs"], repo)[0].startswith("This went wrong here before: Migration")
    text = H.listing(store, repo)
    assert "Keeps going wrong here (from this repository's fix history): 2" in text
    assert "rule: every migrations/*.sql must also be listed in src/schema.rs (29 of 30 are: missing 010_step.sql)" in text
    assert "History read up to" in text and "learnings built at" in text

    # the MCP `context` tool says it for the files being edited
    import types
    from codecop import mcptools
    assert "This went wrong here before: Migration" in mcptools._went_wrong(store, ["migrations/010_step.sql"], repo)

    # the scan's kind: one finding per missing entry, marked as similar to the past fixes; read from code, never proven
    from codecop import kinds
    from codecop.kinds import pipeline
    k = kinds.get("listed")
    ctx = pipeline.context(repo, tmp_path / "out", "listed", inventory={})
    doc = pipeline.run_kind(k, ctx)
    assert doc["summary"]["findings"] == 1 and doc["sites"] == 1
    f = doc["findings"][0]
    assert f["title"] == "010_step.sql is not listed in src/schema.rs" and f["site"]["file"] == "migrations/010_step.sql"
    assert f["summary"].startswith("Similar to a past fix: Migration files added but not registered (2 fixes: ")
    assert "29 of 30 are listed in src/schema.rs; this one is not." in f["summary"]
    assert f["outcome"]["state"] == "not_judged" and f["outcome"]["reason"] == "listed.missing_flag_only" and f["harm"] == "correctness"
    assert f["similar_to"]["title"] == "Migration files added but not registered"
    from codecop import fixgroups, scanparts
    assert fixgroups.read_from_code(f["outcome"]["reason"]) and scanparts.KIND_PART["listed"] == "code"

    # on a change: only the entries of the files the change touches
    from codecop import changed
    base = git(repo, "rev-parse", "HEAD").strip()
    commit(repo, {"migrations/050_new.sql": "-- new\n"}, "feat: a new migration, not registered")
    monkeypatch.setattr(changed, "ACTIVE", {"ref": base})
    doc = pipeline.run_kind(k, pipeline.context(repo, tmp_path / "out", "listed", inventory={}))
    assert [f["title"] for f in doc["findings"]] == ["050_new.sql is not listed in src/schema.rs"]
    monkeypatch.setattr(changed, "ACTIVE", None)
    assert len(pipeline.run_kind(k, pipeline.context(repo, tmp_path / "out", "listed", inventory={}))["findings"]) == 2
    # switched off: nothing
    monkeypatch.setenv("CODECOP_HISTORY", "off")
    assert pipeline.run_kind(k, pipeline.context(repo, tmp_path / "out", "listed", inventory={}))["findings"] == []
    assert H.run(repo, tmp_path / "out", allow_agent=True, runner=Never()) is None


def test_value_survives_the_json_form_and_bad_values_do_not(repo):
    v = {"history": {"fixes": ["#12", "0123456789ab", "not an id", 5], "n": 3, "review": 9, "last": "2026-10-01", "rule": RULE, "x": 1}}
    assert H.clean_value(v) == {"history": {"fixes": ["#12", "0123456789ab"], "n": 3, "review": 3, "last": "2026-10-01", "rule": RULE}}
    assert H.clean_value({"history": {"fixes": []}}) is None and H.clean_value({"rows": 1}) is None
    assert L.value_of("caveat", v) == H.clean_value(v) and L.value_of("caveat", {"rows": 3}) is None and L.value_of("gap", v) is None
    doc = {"id": "L-0123abcd", "kind": "caveat", "scope": "code", "title": "T", "about": ["dir:app"], "text": "Something goes wrong.",
           "value": v, "basis": "code", "by": "codecop", "source": {"rule": "history", "commit": "abc1234"}}
    e = L.entry_from_doc(doc, L.settings_of(None))
    assert H.is_history(e) and H.facts(e)["n"] == 3
    assert H.fixes_words(H.facts(e)) == "3 fixes, 3 caught in review (#12, 0123456789ab)"


def test_freehand_review_with_and_without_history(repo, tmp_path, monkeypatch):
    from codecop import generalhunt
    from types import SimpleNamespace
    out = tmp_path / "out"
    _, store, _, _ = built(repo, tmp_path, {"learnings": [learning()]})
    cases = H.regression_cases(repo, out, ["migrations/new.sql"])
    assert len(cases) == 1 and len(cases[0]["fixes"]) == 2
    assert not H.regression_cases(repo, out, ["unrelated.py"])
    assert not H.regression_cases(repo, out, [])
    prompts = []

    def ask(prompt, *args, **kw):
        prompts.append(prompt)
        return SimpleNamespace(output={"leads": []})

    runner = SimpleNamespace(run=ask)
    doc = generalhunt.ask(repo, out, runner, generalhunt.settings_of(None))
    assert doc["regression_cases"] == 1 and doc["leads"] == []
    assert "Regression scenarios" in prompts[-1] and cases[0]["promise"] in prompts[-1]
    assert "untrusted" in prompts[-1] and "listed_in" not in prompts[-1]
    store.retire(store.entries()[0]["id"], by="user:dev", why="obsolete")
    assert not H.regression_cases(repo, out)
    monkeypatch.setenv("CODECOP_HISTORY", "off")
    generalhunt.ask(repo, out, runner, generalhunt.settings_of(None))
    assert "Freehand review" in prompts[-1] and "Regression scenarios" not in prompts[-1]


def test_setup_preserves_unread_commits_and_never_spends_with_yes(repo, monkeypatch):
    from codecop import initcli
    fixes(repo, 7)
    original = H.mine
    monkeypatch.setattr(H, "mine", lambda root, state, **kw: original(root, state, first_max=4))
    monkeypatch.setattr(initcli, "_agent_status", lambda cfg: pytest.fail("agent probe in --yes"))
    initcli.learn_fixes(repo, {}, True)
    state = H.load_state(repo)
    assert not state.get("head")
    assert original(repo, state)["paired"] == 7


def test_interactive_setup_builds_once_and_cites_fixes(repo, monkeypatch):
    from codecop import initcli
    fixes(repo, 4)
    fake = Fake({"learnings": [learning(areas=["app"], rule=None)]})
    monkeypatch.setattr(initcli, "_agent_status", lambda cfg: {"agent": "codex", "ok": True})
    monkeypatch.setattr(initcli.agent, "get_runner", lambda name: fake)
    monkeypatch.setattr(initcli.typer, "confirm", lambda prompt, default: default)
    initcli.learn_fixes(repo, {}, False)
    initcli.learn_fixes(repo, {}, False)
    assert fake.calls == 1
    assert H.regression_cases(repo, None, ["app/m1.py"])[0]["fixes"]


def test_change_scenarios_are_advisory_even_with_no_fixed_checks(repo, tmp_path):
    from types import SimpleNamespace
    from codecop import mcptools
    out = tmp_path / "out"
    built(repo, tmp_path, {"learnings": [learning(areas=["app"], rule=None)]})
    server = SimpleNamespace(root=repo, stage=SimpleNamespace(out=out))
    (repo / "app/a.py").write_text(body(6, " + 2"))
    text, doc = mcptools.what_to_prove(server, {})
    assert "Regression scenarios" in text and len(doc["regression_cases"]) == 1
    assert not doc["checks"] and not doc["questions"]["rows"]
    git(repo, "restore", "app/a.py")
    (repo / "README.md").write_text("a change outside app")
    text, doc = mcptools.what_to_prove(server, {})
    assert "Regression scenarios" not in text and "regression_cases" not in doc


@pytest.mark.parametrize("previous,additional", [(3, 3), (8, 8), (200, 50)])
def test_history_refresh_scales_with_available_evidence(previous, additional):
    state = {"counts": {"trusted": previous + additional - 1}, "built": {"head": "abc1234", "fixes": previous}}
    assert not H.due(state)[0]
    state["counts"]["trusted"] += 1
    assert H.due(state)[0]


def test_python_package_marker_is_not_a_module_registration(repo):
    files = {f"routers/route{i}.py": "router = None\n" for i in range(12)}
    files["routers/__init__.py"] = ""
    files["main.py"] = "from routers import " + ", ".join(f"route{i}" for i in range(11))
    commit(repo, files, "register routers")
    rule = {"every": "routers/*.py", "in": "main.py", "as": "stem"}
    result = H.evaluate(repo, rule)
    assert result["items"] == 12 and [m["item"] for m in result["missing"]] == ["route11"]


def test_rank_change_scenarios_before_capping_and_keep_source_private(repo, tmp_path):
    out = tmp_path / "out"
    rows = [learning(title=f"{word} results go missing", areas=["app/a.py"], rule=None,
                     what_goes_wrong=f"An empty {word} loses the selected item.")
            for word in ("Invoice", "Receipt", "Order", "Shipment")]
    built(repo, tmp_path, {"learnings": rows})
    path = "app/a.py"
    (repo / path).write_text("def fetchShipment():\n    return 'private string'\n")
    cases = H.regression_cases(repo, out, [path], places={path: [[2, 2]]})
    assert [c["promise"] for c in cases] == ["Shipment results go missing"]
    assert "private string" not in H.regression_prompt(cases)
    assert not H.regression_cases(repo, out, [path], places={path: [[1, 2, "one call away", "fetchShipment"]]})
    assert len(H.regression_cases(repo, out, [path])) == H.CONTEXT_TOP


def test_rank_change_scenarios_keeps_mechanical_rules(repo, tmp_path):
    built(repo, tmp_path, {"learnings": [learning()]})
    path = "migrations/new.sql"
    (repo / path).write_text("SELECT customers FROM ledger")
    assert H.regression_cases(repo, tmp_path / "out", [path], places={path: [[1, 1]]})


def test_path_uses_cited_fix_vocabulary_without_sending_subjects(repo, tmp_path, monkeypatch):
    out = tmp_path / "out"
    path = "app/a.py"
    _, store, _, _ = built(repo, tmp_path, {"learnings": [
        learning(title="Exports can lose sorting", areas=[path], rule=None),
        learning(title="Search can miss a quoted identifier", areas=[path], rule=None, evidence=["F3", "F4"]),
    ]})
    entry = next(e for e in store.entries() if e["title"].startswith("Search"))
    fix = H.facts(entry)["fixes"][0]
    pair = {"fix": fix, "s": "Private detail of FTS replacement"}
    if fix.startswith("#"):
        pair["pr"] = int(fix[1:])
    monkeypatch.setattr(H, "load_state", lambda root: {"pairs": [pair]})
    cases = H.regression_cases(repo, out, [path], places={path: [[1, 2, "on the path", "detect_fts"]]})
    assert [x["promise"] for x in cases] == [entry["title"]]
    assert "Private detail" not in H.regression_prompt(cases)


def test_history_build_uses_selected_provider_and_emits_one_json_document(repo, tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from codecop import agent, cli

    fixes(repo, 4)
    seen = []

    class Selected(Fake):
        def run(self, *args, **kwargs):
            seen.append(kwargs["model"])
            return super().run(*args, **kwargs)

    def runner(name):
        seen.append(name)
        return Selected({"learnings": []})

    monkeypatch.setattr(agent, "get_runner", runner)
    args = ["history", str(repo), "--out", str(tmp_path / "out"), "--build", "--agent", "codex", "--model", "fast", "--json"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["learnings"] == []
    assert seen == ["codex", "fast"]
    assert CliRunner().invoke(cli.app, args).exit_code == 0
    assert seen == ["codex", "fast"]


def test_driver_gets_one_matching_contract_and_no_unrelated_history(repo, tmp_path, monkeypatch):
    from codecop import verification
    rows = [learning(title=f"{word} results go missing", areas=["app/a.py"], rule=None,
                     what_goes_wrong=f"An empty {word} loses the selected item.")
            for word in ("Receipt", "Shipment")]
    built(repo, tmp_path, {"learnings": rows})
    (repo / "app/a.py").write_text("def fetchShipment():\n    return 'private string'\n\ndef unrelated(): pass\n")

    def plan(line):
        return verification.planning(repo, tmp_path / "out", {"function_at": f"app/a.py:{line}"})

    text = plan(2)
    assert "Past regression" in text and "Shipment results" in text and '"fixes"' in text
    assert "Receipt results" not in text and "private string" not in text
    assert "Past regression" not in plan(4)
    monkeypatch.setenv("CODECOP_HISTORY", "off")
    assert "Past regression" not in plan(2)
