"""Plumbing every page uses, on the console and in `codecop view`: errors, the page's context, forms and rendering."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from blacksheep import Content, Request, Response
from jinja2 import Environment, FileSystemLoader, StrictUndefined


class WebError(Exception):
    def __init__(self, status: int, title: str, message: str = ""):
        super().__init__(title)
        self.status, self.title, self.message = status, title, message


def not_found() -> WebError:
    return WebError(404, "Not found", "Nothing here, or you are not a member of its organisation.")


def redirect(location: str) -> Response:
    return Response(303, [(b"Location", location.encode())])


def query(request: Request, name: str) -> str:
    values = request.query.get(name)
    return values[0].strip()[:300] if values else ""


async def form(request: Request) -> dict[str, str]:
    """The posted form as plain strings, read once per request (the CSRF check reads it first)."""
    if "codecop.form" not in request.scope:
        out = {}
        for key, value in (await request.form() or {}).items():
            if isinstance(value, list):
                value = value[0] if value else ""
            out[key] = value if isinstance(value, str) else ""
        request.scope["codecop.form"] = out
    return request.scope["codecop.form"]


@dataclass
class Ctx:
    """Who is signed in, their organisations, and the organisation and project the page is about."""
    user_id: int
    email: str
    csrf: str
    orgs: list = field(default_factory=list)
    org: dict | None = None
    owner: bool = False
    project: dict | None = None
    projects: list = field(default_factory=list)


def ago(value) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not value:
        return ""
    seconds = int((datetime.now(timezone.utc) - value).total_seconds())
    for size, unit in ((86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{seconds // size} {unit} ago"
    return "just now"


def when(value) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    return value.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC") if value else ""


def duration(seconds) -> str:
    from .ui import duration as words  # one helper for every page
    return words(seconds)


def environment(templates: list[Path], statics: list[tuple[Path, str]], **values) -> Environment:
    """The pages' templates and static files, then any of the giver's own (`templates`, `statics`: (folder, URL
    prefix)) found first. `asset(name)` is the file's URL in the first static folder that has it."""
    from . import HERE
    from .views import STORY  # How CodeCop works, in the side menu of every page
    env = Environment(loader=FileSystemLoader([*templates, HERE / "templates"]), autoescape=True,
                      undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
    env.filters.update(ago=ago, when=when, duration=duration)
    folders = [*statics, (HERE / "static", "/static")]

    def asset(name):
        folder, prefix = next((f, p) for f, p in folders if (f / name).is_file())
        return f"{prefix}/{name}?v={int((folder / name).stat().st_mtime)}"
    env.globals.update(asset=asset, story=STORY, **values)
    return env


def render(state, template: str, ctx: Ctx | None, status: int = 200, **values) -> Response:
    text = state.templates.get_template(template).render(ctx=ctx, **values)
    return Response(status, None, Content(b"text/html; charset=utf-8", text.encode()))
