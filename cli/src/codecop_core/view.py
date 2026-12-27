"""`codecop view`: this project's pages from this machine's records, on 127.0.0.1 only.

The pages are the team console's own (codecop_core/pages); here they read through the four functions below instead of
the console's database. Nothing is sent anywhere, there is no sign-in and no database: each page reads the local store
as it is now. Shown: the checkout's project with its linked checkouts, this machine's records only, connected or not.
"""
import getpass
import json
import re
import secrets
import socket
import subprocess
import webbrowser
from pathlib import Path

from . import home, repos
from .contracts import Item
from .publish import round_records
from .sync import record

ORG = {"id": 0, "slug": "local", "name": "This computer", "owner": True}


def _repo(project: str) -> str:
    """The repository's name as the console writes it: owner/name, or the folder's name when there is no Git remote."""
    name = project.removeprefix("github.com/")
    return (Path(name).name if Path(name).is_absolute() else name).lower()


def who(root) -> str:
    """Who runs the reviews here, a name only: the Git user name, else the system user name."""
    try:
        name = subprocess.run(["git", "config", "user.name"], cwd=root, capture_output=True, text=True).stdout.strip()
    except OSError:
        name = ""
    return name or getpass.getuser()


def rows(rt, sender: str, checkouts=None) -> list[dict]:
    """The checkout's records as the pages read them (as the console's load returns them): each round's records as
    sync sends them (publish.round_records, sync.record), then the lessons of each run; the pull request of a record
    published in one, with that pull request as CodeCop last read it from GitHub."""
    store, repo = rt.store, _repo(rt.store.project)
    names, branches, published, previews = store.operations(), {}, {}, {}
    for key, pid, number in store.publications():
        if number and pid:
            preview = previews[pid] = previews.get(pid) or store.preview(pid)
            published[key] = (number, preview.head, preview.target.title)
    pulls = {p["number"]: dict(p, repo=repo) for p in store.pulls()}
    with store._db() as db:
        if checkouts is not None:  # Local page metadata, never a record or part of a publication.
            asked = db.execute("SELECT body FROM settings WHERE id=3").fetchone()
            checkouts[repo] = dict(folder=rt.root.name, asked=asked[0] if asked else None,
                                   branch=home._git(rt.root, "branch", "--show-current").decode().strip())
        runs = [run for run, in db.execute("SELECT id FROM runs ORDER BY rowid")]
        team = [Item.from_json(body) for body, in db.execute(
            "SELECT body FROM received WHERE json_extract(body,'$.data.type')='Fact'")]
    out, seen, lessons = [], set(), []

    def add(item):
        if item.id in seen:
            return
        seen.add(item.id)
        number, head, title = published.get(item.id, (None, None, ""))
        row = record(store, item, names, branches, number, head, title)
        # A lesson as it stands here; one not yet in a pull request applies on its branch, as a proposed one does.
        body = dict(row["item"], lifecycle="proposed" if item.lifecycle == "draft" else item.lifecycle)
        out.append(dict(id=item.id, kind=item.kind, pr=number, head=head, title=title, branch=row["branch"], repo=repo,
                        body=body, round=row.get("round"), received_at=None, retired_by=None, retired_at=None,
                        sender=sender, pull=pulls.get(number)))
    for kind in ("Settings", "RuntimeFiles"):
        if catalog := store.catalog(kind=kind):
            add(catalog)
    for run_id in runs:
        # Known difference from the console: each round's section texts are rendered again now, from the store as it is,
        # while the console keeps what sync sent after that round. An older round can read differently once later
        # rounds exist (its fresh agents' points, for one). Not fixed in the alpha.
        items = store.current_items(run_id)
        if any(i.kind == "review" for i in items):
            for item in round_records(rt, store.run(run_id), share=True)[0]:
                add(item)
        lessons += [i for i in items if i.kind in ("learning", "fact")]
    for item in lessons:
        add(item)
    for item in team:
        if (item.data.runtime or item.data.expectation) and item.id not in seen:
            out.append(dict(id=item.id, kind=item.kind, body=json.loads(item.to_json()), repo=repo,
                            branch="", pr=None, head=None, pull=None, sender=item.by, round=None))
    return out


class Local:
    """The four functions the pages read through (codecop_core/pages/__init__.py), from the local store."""

    def __init__(self, root: Path):
        from .pages.web import environment
        rt = home.open(root)
        self.runtimes = [rt, *(home.open(Path(p)) for p in repos.linked(rt.store.project)[0])]
        for runtime in self.runtimes:
            runtime.store.update_settings(runtime, wait=True)
        self.sender, self.csrf = who(root), secrets.token_urlsafe(24)
        self.project = {"id": 1, "slug": re.sub(r"[^\w.-]", "-", Path(root).name) or "project"}
        # The pages' one flag: this computer's view, and whether a lesson removed here also leaves the team console.
        self.templates = environment([], [], local="connected" if rt.store.destination != "local" else "alone")

    async def member(self, request, org: str, project: str | None = None):
        from .pages.web import Ctx, not_found
        if org != ORG["slug"] or project not in (None, self.project["slug"]):
            raise not_found()
        return Ctx(0, self.sender, self.csrf, [ORG], dict(ORG), True, self.project, [self.project])

    async def load(self, project_id: int) -> list[dict]:
        from .pages.views import link_marks
        checkouts = {}
        found = [r for rt in self.runtimes for r in rows(rt, self.sender, checkouts)]
        self.project["checkouts"] = checkouts
        link_marks(found)
        return found

    async def files(self, project_id: int) -> dict:
        found = {}
        for rt in self.runtimes:
            with rt.store._db() as db:
                for body, in db.execute("SELECT body FROM rows WHERE body LIKE '%\"sha256\"%'"):
                    for blob in json.loads(body)["data"].get("blobs") or ():
                        if (rt.blobs / blob["sha256"]).is_file():
                            found[blob["sha256"]] = blob["mime"]
        return found

    async def file(self, project_id: int, sha: str):
        mime = re.fullmatch("[a-f0-9]{64}", sha) and (await self.files(project_id)).get(sha)
        folder = next((rt.blobs for rt in self.runtimes if (rt.blobs / sha).is_file()), None)
        return (mime, (folder / sha).read_bytes()) if mime and folder else None


def app(root: Path):
    """The pages for the checkout at `root`, as an application served on 127.0.0.1."""
    from blacksheep import Application
    from blacksheep.server.routing import Router

    from . import pages
    from .pages.web import WebError, form, redirect, render
    state = Local(root)
    application = Application(router=Router())
    base = f"/o/{ORG['slug']}/p/{state.project['slug']}"

    async def guard(request, handler):
        try:
            return await handler(request)
        except WebError as exc:
            return render(state, "error.html", None, status=exc.status, title=exc.title, message=exc.message)

    async def home_page(request):
        return redirect(base)

    async def withdraw(request, project: str):
        """Remove a lesson here: it stops being given to coding agents on this machine (and, connected, the next sync
        withdraws a published one on the console too)."""
        await state.member(request, ORG["slug"], project)
        sent = await form(request)
        if not secrets.compare_digest(sent.get("_csrf", ""), state.csrf):
            raise WebError(403, "Form expired", "Reload the page and try again.")
        ids = sent.get("id", "").split()[:100]
        done = sum(rt.store.transition(ids, "retired") for rt in state.runtimes)
        return redirect(f"{base}/learnings?notice={'withdrawn' if done else 'not-withdrawn'}")

    application.middlewares.append(guard)
    application.router.add_get("/", home_page)
    application.router.add_post("/o/local/p/{project}/learnings/withdraw", withdraw)
    pages.register(application, state)
    application.serve_files(pages.HERE / "static", root_path="static", cache_time=0, index_document=None)
    return application


def main(root: Path) -> int:
    import uvicorn
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
    server = uvicorn.Server(uvicorn.Config(app(root), log_level="warning"))
    print(f"This project's pages, from this machine's records only: {url}\nNothing is sent anywhere. Ctrl+C stops it.",
          flush=True)
    webbrowser.open(url)
    server.run(sockets=[sock])
    return 0
