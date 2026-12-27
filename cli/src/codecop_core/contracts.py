"""Immutable v1 records. Use make_item to bind a row to a run."""
import json
from dataclasses import dataclass, fields
from functools import cache
from hashlib import sha256
from typing import Literal, Self, get_args, get_origin, get_type_hints

ASPECTS = ("query", "regex", "setting", "outbound call", "model call", "route", "screen",
           "background work", "validation or parsing", "permission", "migration", "security")
# The kinds of check, each on unless switched off for a project (codecop checks): the reviewer agents and the checklist.
CHECKS = {"missing": "missing anywhere else", "rules": "business rules", "breaks": "break look", "security": "security look",
          "screens": "screens look", "second_look": "second look", "decisions": "decisions look",
          "checklist": "CodeCop's checklist"}
# CodeCop's own lines, switched off like a check: the one on the developer's screen, the console's address in a
# local-only pull request text, and CodeCop's name in a pull request text. Never part of a review round.
SHOWN = {"status_line": "CodeCop's line on your screen", "console_link": "console address in a local pull request text and published line",
         "name_in_pr": "CodeCop's name in a pull request text",
         "prompt_code": "code CodeCop puts in front of the agent when your prompt names it"}
Mode = Literal["working", "committed"]
Lifecycle = Literal["draft", "proposed", "active", "withdrawn", "stale", "retired"]
Strings = tuple[str, ...]


def digest(value) -> str:
    return sha256(json.dumps(value, default=_encode, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _encode(obj):
    optional = {"original", "notice", "text_hash", "what", "component", "needs", "error", "passed", "failed", "existing", "off", "detail", "seen", "working", "screen", "scanned_on", "verified", "supplied"}  # left out when None, so older records keep their digest
    return {"type": type(obj).__name__, "v": 1, **{k: v for k, v in vars(obj).items() if v is not None or k not in optional}}


_hints = cache(get_type_hints)


def _check(t, x, decode=False):
    origin, args = get_origin(t), get_args(t)
    if origin is Literal:
        if x in args:
            return x
    elif origin is tuple:
        if isinstance(x, list if decode else tuple):
            if args[-1] is ...:
                return tuple(_check(args[0], y, decode) for y in x)
            return tuple(_check(a, y, decode) for a, y in zip(args, x, strict=True))
    elif args:
        for option in args:
            try:
                return _check(option, x, decode)
            except (TypeError, ValueError):
                pass
    elif decode and issubclass(t, Record):
        if isinstance(x, dict) and x.get("type") == t.__name__ and type(x.get("v")) is int and x["v"] == 1:
            hints = _hints(t)
            if set(x) - {"type", "v"} - hints.keys():
                raise ValueError("unknown field")
            return t(**{k: _check(a, x[k], True) for k, a in hints.items() if k in x})
    elif type(x) is t:
        return x
    raise ValueError(f"expected {t}")


@dataclass(frozen=True)
class Record:
    def __post_init__(self):
        for f in fields(self):
            _check(_hints(type(self))[f.name], getattr(self, f.name))

    def to_json(self) -> str:
        return json.dumps(self, default=_encode, sort_keys=True, allow_nan=False)

    @classmethod
    def from_json(cls, raw: str) -> Self:
        return _check(cls, json.loads(raw), True)


@dataclass(frozen=True)
class Ref(Record):
    path: str
    line: int
    sha256: str


@dataclass(frozen=True)
class File(Record):
    path: str
    sha256: str
    ranges: tuple[tuple[int, int], ...] = ()
    new: bool = False
    deleted: bool = False
    skipped: str = ""


@dataclass(frozen=True)
class Scope(Record):
    project: str
    destination: str
    repo: str
    checkout: str
    branch: str
    base_sha: str
    merge_base: str
    head: str
    mode: Mode
    tree_hash: str
    files: tuple[File, ...] = ()
    dirty: bool = False

    @property
    def label(self):
        return self.head[:10] + (" (working tree " + self.tree_hash[:10] + ")" if self.dirty else "")

    @property
    def identity(self):
        return self.project, self.repo, self.checkout, self.branch  # the store file is already per destination


@dataclass(frozen=True)
class Run(Record):
    id: str
    lineage: str
    scope: Scope


@dataclass(frozen=True)
class Operation(Record):
    name: str
    aliases: Strings = ()

    @property
    def id(self):
        return digest(self.name.strip().casefold())


@dataclass(frozen=True)
class Site(Record):
    aspect: str
    operation: str
    refs: tuple[Ref, ...]
    sources: Strings
    text_hash: str | None = None

    @property
    def id(self):
        return digest((self.aspect, self.operation, sorted((r.path, r.line, self.text_hash) for r in self.refs)))


@dataclass(frozen=True)
class Inventory(Record):
    sites: tuple[Site, ...]
    skipped: Strings = ()


@dataclass(frozen=True)
class Blob(Record):
    sha256: str
    mime: str
    bytes: int
    width: int | None = None
    height: int | None = None
    name: str = ""
    tracked: str = ""


@dataclass(frozen=True)
class Change(Record):
    before: str
    after: str
    before_refs: tuple[Ref, ...]
    after_refs: tuple[Ref, ...]
    component: str | None = None  # the part of the product, in the project's own words; None when not given


@dataclass(frozen=True)
class Report(Record):
    field: str
    text: str
    blobs: tuple[Blob, ...] = ()


@dataclass(frozen=True)
class Learning(Record):
    globs: Strings
    say: str
    example: str
    source: str
    regex: str = ""
    also: Strings = ()
    scope: Literal["changed_lines", "new_files", "all"] = "changed_lines"
    ask: str = ""
    proof: str = ""
    counter_example: str = ""
    aspect: str = ""
    seen: tuple[int, ...] | None = None  # a lesson from the repository's history: the pull requests it rests on
    working: bool | None = None  # recorded while working, independent of any review

    @property
    def outside_review(self):
        return bool(self.seen or self.working)


@dataclass(frozen=True)
class Fact(Record):
    subject: str
    dimension: str
    value: str
    basis: str
    as_of: str
    verified: bool | None = None
    supplied: bool | None = None

    @property
    def runtime(self):
        return self.dimension.strip().casefold() == "runtime"

    @property
    def expectation(self):
        return self.dimension.strip().casefold() == "expectation"


@dataclass(frozen=True)
class Work(Record):
    title: str
    status: str
    detail: str


@dataclass(frozen=True)
class Finding(Record):
    """One problem as the coding agent handed it in. corrects on its Item links it to the same finding in an
    earlier round. sources: the ids that raised it (empty: not said)."""
    title: str
    state: Literal["open", "fixed", "pre_existing", "mistake"]
    where: str = ""
    impact: str = ""
    sources: Strings = ()
    blobs: tuple[Blob, ...] = ()
    missing: Strings = ()
    component: str | None = None  # the part of the product, in the project's own words; None when not given
    existing: bool | None = None  # True: fixed here, and in the code before the change (left as it was: state pre_existing)
    detail: str | None = None  # the cause, numbers and code names behind the plain title; None when not given
    screen: str | None = None  # from a screens look point: which of its questions (value.SCREEN); None otherwise


@dataclass(frozen=True)
class Step(Record):
    """One step the coding agent timed itself. kind and blocked_by: tags from tags.json or the agent's own. what: the
    command in a few words, cut short, with the checkout's own path left out; None in records made before it was sent."""
    kind: str
    seconds: float
    outcome: Literal["done", "blocked", "gave_up"]
    blocked_by: str = ""
    what: str | None = None
    needs: str | None = None  # the one service or tool that was missing when it stopped; None when not given
    error: str | None = None  # the one failing line when it stopped, or the first failing test; None when not given
    passed: int | None = None  # tests the run reported passing; None when not given
    failed: int | None = None  # tests the run reported failing; None when not given


@dataclass(frozen=True)
class Review(Record):
    """One review round as the latest note left it; the Item's at is when that note arrived. lineage: the digest
    shared by the rounds of one branch's work, so the latest round can be taken."""
    round: int
    started: str
    findings: Strings  # the round's complete list
    points: tuple[tuple[str, bool, Strings], ...] = ()  # id, answered, ids of the findings naming it
    agents: tuple[tuple[str, str], ...] = ()  # fresh agent, "ran", "carried" (from the last round) or "not run"
    files: Strings = ()  # the changed paths
    not_checked: Strings = ()  # each not-checked line's reason tag, "" when none was given
    client: str = ""
    lineage: str = ""
    steps: tuple[Step, ...] = ()
    off: Strings | None = None  # the kinds of check (CHECKS) switched off for this round; None when none was


@dataclass(frozen=True)
class Connection(Record):
    """Another repository of the project that the change uses or is used by, as the coding agent found it. repo: that
    repository's own name (never a checkout path); how: one plain sentence; where: path:line here."""
    repo: str
    how: str
    where: str = ""


@dataclass(frozen=True)
class Setting(Record):
    name: str
    flag: bool
    reads: tuple[tuple[str, int, str], ...]  # path, line, default as written (empty if unknown)
    description: str = ""


@dataclass(frozen=True)
class Settings(Record):
    entries: tuple[Setting, ...]
    scanned_on: str | None = None


@dataclass(frozen=True)
class RunFile(Record):
    kind: str
    name: str
    path: str
    line: int
    declarations: tuple[tuple[str, str, str, int], ...]  # key, literal, relative path, line
    members: Strings = ()


@dataclass(frozen=True)
class RuntimeFiles(Record):
    entries: tuple[RunFile, ...]
    scanned_on: str = ""
    more: bool = False
    set_in: tuple[tuple[str, str, str, int], ...] = ()
    checks: tuple[tuple[str, bool], ...] = ()  # refreshed citations by immutable fact id


Data = Settings | RuntimeFiles | Report | Change | Learning | Fact | Work | Finding | Review | Connection


@dataclass(frozen=True)
class Item(Record):
    id: str
    run_id: str
    operation: str
    refs: tuple[Ref, ...]
    by: str
    at: str
    data: Data
    lifecycle: Lifecycle = "draft"
    corrects: str = ""
    origin: str = ""

    @property
    def kind(self):
        return type(self.data).__name__.lower()


def make_item(run: Run | None, operation: str, refs: tuple[Ref, ...], by: str, at: str,
              data: Data, lifecycle: Lifecycle = "draft", corrects: str = "") -> Item:
    run_id = run.id if run else ""  # a repository snapshot has no review run
    key = (run_id, operation, refs, by, at, data, corrects)
    return Item(digest(key), run_id, operation, refs, by, at, data, lifecycle, corrects)


@dataclass(frozen=True)
class Match(Record):
    learning_id: str
    refs: tuple[Ref, ...]
    missing_paths: Strings = ()
    lapsed: bool = False


@dataclass(frozen=True)
class Sharing(Record):
    testing: bool = True
    learnings: bool = True


@dataclass(frozen=True)
class Checks(Record):
    off: Strings = ()  # kinds of check (CHECKS) switched off for the project
    agents: Strings = ()  # "name=1", then "name=off": an agent whose own rules do not let it run the security look

    def declines(self):
        return dict(entry.rsplit("=", 1) for entry in self.agents)


@dataclass(frozen=True)
class Validation(Record):
    valid: bool
    hits: int
    samples: Strings
    errors: Strings


@dataclass(frozen=True)
class Context(Record):
    items: tuple[Item, ...]
    sites: tuple[Site, ...]
    gaps: Strings
    operations: Strings = ()
    helpers: Strings = ()
    comments: Strings = ()
    next: str = "done for this change"


@dataclass(frozen=True)
class Decision(Record):
    block: bool
    reason: str = ""


@dataclass(frozen=True)
class Target(Record):
    repo: str
    base: str
    branch: str
    title: str
    draft: bool
    number: int | None = None


@dataclass(frozen=True)
class Preview(Record):
    id: str
    target: Target
    run_id: str
    base_sha: str
    head: str
    item_ids: Strings
    body: str
    uploads: tuple[Blob, ...]
    original: str | None = None
    notice: str | None = None
    shared: tuple[Item, ...] = ()

    @property
    def digest(self):
        return digest((self.run_id, self.base_sha, self.head, self.item_ids,
                       self.target, self.body, self.uploads, self.original, self.notice, self.shared))


@dataclass(frozen=True)
class Receipt(Record):
    repo: str
    number: int
    url: str
    head: str
    digest: str


@dataclass(frozen=True)
class SyncResult(Record):
    sent: int
    pending: int
    errors: Strings
