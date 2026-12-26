"""The project pages, one module each, so each page's builder works in their own files. The team console and
`codecop view` both serve them; nothing here reads a database or knows who is signed in.

overview.py (Overview and the findings list), product_map.py, changes.py (the list of every behaviour change, out of
the menu and reached from the Product map), environment.py, learnings.py, review.py. Each module has a
register(app, state) adding its routes, one view function per page, and the computations only that page uses.
Shared: views.py (the records as reviews and findings, words for tags), ui.py (time range, charts, filters) and web.py
(rendering). Templates and static files are in templates/ and static/.

The pages read through `state`, which the console and the local view each give:
    state.templates                          the Jinja environment (web.environment)
    await state.member(request, org, project) the page's Ctx, or raises web.WebError (404)
    await state.load(project_id)              the project's records in order, as rows (views.link_marks applied)
    await state.files(project_id)             the stored files: sha256 -> mime
    await state.file(project_id, sha)         (mime, bytes) of one stored file, or None
"""

from __future__ import annotations

from pathlib import Path

from blacksheep import Content, Request, Response

from .web import not_found

HERE = Path(__file__).resolve().parent
SHOWN = ("image/png", "image/jpeg", "image/webp", "text/plain", "application/json")


def register(app, state) -> None:
    from . import changes, environment, learnings, overview, product_map, review

    async def file(request: Request, org: str, project: str, sha: str) -> Response:
        ctx = await state.member(request, org, project)
        found = await state.file(ctx.project["id"], sha)
        if not found:
            raise not_found()
        mime, content = found
        mime = mime if mime in SHOWN else "application/octet-stream"
        if mime == "text/plain":
            mime = "text/plain; charset=utf-8"
        return Response(200, [(b"Cache-Control", b"private, max-age=86400")], Content(mime.encode(), content))

    app.router.add_get("/o/{org}/p/{project}/files/{sha}", file)
    for module in (overview, product_map, changes, environment, learnings, review):
        module.register(app, state)
