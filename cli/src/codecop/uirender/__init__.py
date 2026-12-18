"""The frontend part's render sandbox: render a repository's UI in a container and run the generic checks on it.

Three steps, each its own module:

- `stage.py`: the repository's files into a cache volume (a container with no network), then the Node install
  (`exec.NODE_INSTALL_SCRIPT`: the lockfile frozen, no install script, the only step with a network).
- `run.py`: one render job in a container with no network, a read-only root, no capabilities, not root, a memory cap
  and a hard timeout; `driver.cjs` inside it starts a component harness (Vite, the repository's real component) or the
  app's own dev server (API answers from the render profile, through Playwright's page.route), then runs the generic
  checks per rendered element at the widths and themes the caller passes, and the agent's probe scripts.
- `profile.py`: the render profile (how each route or component renders), built once per repository by the agent and
  repaired by it on a render error.

Nothing of the repository runs on the host: it runs only in the render and install containers.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

DEFAULTS = {
    "image": "codecop-ui-render:1",     # families/images/Dockerfile.ui-render
    "memory": "5g",                     # the render container: Chromium plus a dev server with a capped heap; /tmp is a
                                        # tmpfs and counts too (Vite's prebundled dependencies land there). A real app
                                        # with a 6 MB generated file needed about 4.5 GB; an OOM kill is named in coverage
    "cpus": 2, "pids": 512,
    "tmp_size": "1g",                   # the render container's /tmp (Chromium's profile, Vite's cache, the output)
    "dev_heap_mb": 450,                 # NODE_OPTIONS=--max-old-space-size for the app's dev server
    "timeout_s": 900,                   # one render job, inside the container (a hard limit) and outside it; the targets
                                        # that finished before it are kept (a slow one no longer loses the others)
    "ready_timeout_s": 120,             # the dev server or the harness answering its first request
    "goto_timeout_s": 120,              # a page's first load (a dev server compiles the route on it)
    "harness_wait_s": 30,               # a harness page's load and wait_for (one try)
    "settle_ms": 1200,                  # after load, before the checks
    "max_clicks": 30,                   # clicks for "console error on click", per page (the first width and theme)
    "click_wait_ms": 400,
    "max_elements": 400,
    "max_shots": 60,                    # problem screenshots per target                # checked per page and variant; the rest are "not checked: element limit"
    "install_timeout_s": 900,
    "cache_only": False,               # review checks may render only with previously prepared dependencies
    "stage_max_mb": 160,                # the repository's files sent to the volume (after the exclusions); a real app's
                                        # frontend was 60 MB
    "stage_file_max_kb": 4096,          # a larger file is left out (images, data, archives)
    "stage_source_max_kb": 32768,       # the same for source code and styles: a generated API client is often over 4 MB,
                                        # and every component importing it fails without it
    "local_packages": [],               # folders of packages already installed on the host (a package a registry will not
                                        # serve the sandbox): left out of the install, then copied into node_modules (stage.py)
    "package_sources": [],              # [{name, repo, subdir, ref}]: a package built from its source repository (a local path
                                        # or a git URL; hosted: a connected repository) in the sandbox, packed, and installed in
                                        # place of the registry's (stage.py); the commit used is in coverage
    "npmrc": "",                        # a path to a private registry's .npmrc: read only from CODECOP_CONFIG's file or
                                        # CODECOP_NPMRC_FILE, at install time (npmrc.py); a checkout's codecop.toml is ignored
    "npmrc_max_kb": 64,                 # a private registry's .npmrc (npmrc.py: never from the checkout, never ~/.npmrc unasked)
    "source_build_timeout_s": 600,      # one package source's build and pack (no network)
    "cache_volume_prefix": "codecop-ui",
    "widths": [1054, 1440],             # the caller passes the product profile's widths; these when it passes none
    "themes": ["light"],
    "profile_budget_usd": 6.0,          # the render profile agent step, every call together (a build or an extension)
    "profile_share": 0.5,               # ... and at most this share of what the run budget has left when it starts, never
                                        # so much that the review cannot make its first call (kinds/ui/flow.profile_cap)
    "profile_max_tries": 3,             # the first answer and its repairs (plus one call per further area of the focus)
    "profile_call_usd": 2.5,            # one agent call at most (a large app's first answer passed 1.5 and was lost); a
                                        # call its cap stops is split in two smaller ones
    "profile_focus_per_call": 16,       # listed elements per profile call, grouped by folder
}

# Out-dir layout: the part's files are under <out>/ui/.
#   ui/render_profile.json                         the render profile (profile.py); the runner seeds the stored one here
#   ui/render.json                                 the last render job's summary: per target, state and counts
#   ui/render/<target>/result.json                 per element: state, checks, problems and their files
#   ui/render/<target>/page-<width>-<theme>.png    the page as rendered
#   ui/render/<target>/shots/<n>.png               one per problem (the element outlined), and the probes' shots
#   ui/render/<target>/probes/<n>.json             one per problem and per probe script: {schema_version, check, element,
#                                                  width, theme, passed, result}
#   ui/render/log-<method>.txt                     the container's last lines (dev server, Vite, driver)
#   ui/artifacts/<finding id>/<name>               a finding's evidence (publish(): screenshot-<width>-<theme>.png, probe-<check>.json)
FRONTEND_DIR = "ui"
PROFILE_FILE = "render_profile.json"

# One state per element (the coverage states the render can say; review and prove add theirs later).
STATES = ("fine", "problem", "not_rendered")
# The generic checks, in the order they run.
CHECKS = ("overflow", "covered", "no_handler", "console_error", "no_name", "not_focusable")
# Why an element or a target was not rendered (coverage reasons).
REASONS = {
    "runtime_not_available": "no container runtime",
    "no_lockfile": "no package-lock.json, pnpm-lock.yaml, yarn.lock, bun.lock or bun.lockb",
    "install_failed": "the dependency install failed",
    "stage_failed": "the repository's files could not be copied to the sandbox",
    "too_large": "the repository's files are larger than the stage limit",
    "render_setup_failed": "the harness or the dev server did not start",
    "page_failed": "the page did not load",
    "timeout": "the render ran out of time",
    "out_of_memory": "the render ran out of memory",
    "element_not_found": "the element was not on the rendered page",
    "hidden": "the element is on the page but not visible",
    "element_limit": "more elements than the per-page limit",
    "not_in_profile": "the render profile has no way to render it",
    "unsupported_framework": "the component harness supports React components only",
    "needs_backend": "needs a real backend or database",
}


def settings(overrides: dict | None = None) -> dict:
    """DEFAULTS with the caller's [frontend.render] settings on top (unknown keys ignored)."""
    out = dict(DEFAULTS)
    for k, v in (overrides or {}).items():
        if k in DEFAULTS and v is not None:
            out[k] = v
    return out


CONTENT_TYPES = {".png": "image/png", ".json": "application/json"}


def artifact(out_dir: Path, path: Path, kind: str) -> dict:
    """{kind: screenshot | probe, path (relative to the out dir), sha256, bytes, content_type}: one evidence file."""
    data = Path(path).read_bytes()
    return {"kind": kind, "path": str(Path(path).relative_to(out_dir)), "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data), "content_type": CONTENT_TYPES.get(Path(path).suffix, "application/octet-stream")}


def publish(out_dir: Path, art: dict, finding_id: str, problem: dict) -> dict:
    """A render file as a finding's evidence: copied to ui/artifacts/<finding id>/ under the contract's name
    (screenshot-<width>-<theme>.png, probe-<check>.json); the artifact of the copy."""
    import re
    import shutil
    out_dir = Path(out_dir)
    fid = re.sub(r"[^a-z0-9]", "", str(finding_id).lower()) or "x"
    if art["kind"] == "screenshot":
        name = f"screenshot-{int(problem.get('width') or 0)}-{'dark' if (problem.get('theme_seen') or problem.get('theme')) == 'dark' else 'light'}.png"
    else:
        name = f"probe-{re.sub(r'[^a-z0-9_]', '_', str(problem.get('check') or 'probe'))}.json"
    dest = out_dir / FRONTEND_DIR / "artifacts" / fid / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(out_dir / art["path"], dest)
    return artifact(out_dir, dest, art["kind"])
