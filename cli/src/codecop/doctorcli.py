"""Environment diagnostics for local scans."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape

from . import statedir

console = Console()


def doctor(
    path: Optional[Path] = typer.Argument(None, help="A scanned repository: also say which server version its scan will be benchmarked on."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json. Default: its out dir in CodeCop's state dir, outside the repository"),
) -> None:
    """Check what a scan needs: container runtime, sandbox images, agent CLI, disk space.

    Per engine: the versions the sandbox supports, the image a scan uses when a repository names no version, and the
    images already pulled. With PATH: the version that repository targets and the one it will be benchmarked on,
    which is another when the repository targets a server older than the sandbox supports."""
    import subprocess

    from .cli import _target_version, load_config
    from .workevents import setup_issue
    root = path.resolve() if isinstance(path, Path) else None
    diagnostic_root = root or Path.cwd()
    ok = True

    def line(good: bool, label: str, detail: str) -> None:
        console.print(f"  {'[green]ok[/green]  ' if good else '[red]fail[/red]'} {label}: {detail}")

    runtime = None
    from .engines.base import runtime_on_path
    for name in ("docker", "podman"):
        if runtime_on_path(name):
            running = subprocess.run([name, "info"], capture_output=True).returncode == 0
            line(running, name, "running" if running else "installed but not running")
            runtime = runtime or (name if running else None)
    if runtime is None:
        ok = False
        setup_issue(diagnostic_root, "container_runtime", "No running container runtime for the sandbox")
        line(False, "container runtime", "Docker or Podman must be installed and running for the sandbox")
    else:
        from . import engines
        # one sandbox image per engine: an engine whose image is missing cannot be benchmarked, the others still can
        pulled = []
        inv_path = ((out if isinstance(out, Path) else None) or (statedir.default_out(root) if root else None))
        inv = json.loads((inv_path / "inventory.json").read_text()) if inv_path and (inv_path / "inventory.json").exists() else None
        if root and inv is None:
            console.print(f"  [yellow]note[/yellow] no inventory.json in {inv_path}: run `codecop discover` to see which version this repository targets")
        for name in engines.supported():
            eng = engines.get(name)
            if eng.in_process:
                line(True, f"{eng.label} sandbox", eng.supported_text() + "; no image needed")
                continue
            have = subprocess.run([runtime, "image", "inspect", eng.doctor_image], capture_output=True).returncode == 0
            line(have, f"{eng.label} sandbox image", (eng.doctor_image if have else
                 f"{eng.doctor_image} is not pulled: `{runtime} pull {eng.doctor_image}`")
                 + f" (the default: used when a repository names no version). Supported: {eng.supported_text()}")
            local = subprocess.run([runtime, "images", "--format", "{{.Repository}}:{{.Tag}}", eng.image.split("/", 1)[-1]],
                                   capture_output=True, text=True).stdout.split()
            tags = sorted({t.rsplit(":", 1)[-1] for t in local if t.rsplit(":", 1)[0].endswith(eng.image.split("/", 1)[-1])} - {"<none>"},
                          key=lambda t: (engines.version_numbers(t) or (10 ** 6,), t))
            if tags:
                console.print(f"        {eng.label} images already pulled: {', '.join(tags)}. A repository's own version is pulled on first use.")
            if have:
                pulled.append(eng.doctor_image)
            if root and (inv or load_config(root).get("engine", {}).get("version")):
                requested, source = _target_version(root, inv, name, None)
                if requested:
                    plan = eng.resolve_version(requested, source)
                    there = engines.image_ready(plan["image"], runtime, pull=False)[0]
                    line(there, f"{eng.label} for this repository",
                         f"targets {requested} ({source}); benchmarked on {plan['version']}, image {plan['image']}"
                         + ("" if there else f" is not pulled: `{runtime} pull {plan['image']}` (a scan pulls it before the first agent call)")
                         + (f". {plan['note'][0].upper() + plan['note'][1:]}" if plan["note"] else ""))
        ok = ok and bool(pulled)
        if pulled:
            df = subprocess.run([runtime, "run", "--rm", "--entrypoint", "df", pulled[0], "-Pk", "/"], capture_output=True, text=True)
            try:
                free_gb = int(df.stdout.strip().splitlines()[-1].split()[3]) / 1e6
                line(free_gb >= 5, "sandbox disk", f"{free_gb:.1f} GB free" + ("" if free_gb >= 5 else ": under 5 GB, large benchmarks will fail"))
                if free_gb < 5:
                    setup_issue(diagnostic_root, "sandbox_disk", "Less than 5 GB free for sandbox benchmarks")
                ok = ok and free_gb >= 1
            except (IndexError, ValueError):
                line(False, "sandbox disk", "could not measure")
        else:
            setup_issue(diagnostic_root, "sandbox_image", "No sandbox image was available locally")
            line(False, "sandbox disk", "could not measure: no sandbox image is pulled")
    # kinds of finding with engines of their own (the regex kind: one engine per language runtime); never a failure
    from . import kinds as kinds_mod
    for k in kinds_mod.all_kinds():
        for good, label, detail in (getattr(k, "doctor", None) or (lambda: []))():
            console.print(f"  {'[green]ok[/green]  ' if good else '[yellow]none[/yellow]'} {k.label.lower()} {getattr(k, 'doctor_word', 'engine')} {label}: "
                          + escape(detail or "available")
                          + ("" if good else f" ({getattr(k, 'doctor_missing', 'its patterns are reported as could not be judged')})"),
                          markup=True, highlight=False)
    # the agent a paid step would run now (--agent, CODECOP_AGENT, [agent] provider), its model, and the other providers
    from . import agent as agent_mod
    if root:
        agent_mod.configure(load_config(root).get("agent"))
    try:
        st = agent_mod.status()
        line(st["ok"], f"agent {st['agent']} ({st['provider']})", f"model {st['model']}; " + (
            f"{st['how']}" if st["installed"] else f"the {st['binary']} CLI is not installed (needed for rank and profile)"))
        if not st["installed"]:
            setup_issue(diagnostic_root, "agent_install", "The configured agent CLI was missing from PATH")
        elif not st["ok"]:
            setup_issue(diagnostic_root, "agent_config", "The configured agent was unavailable")
        ok = ok and st["ok"]
        if st["ok"]:
            console.print(f"  [yellow]note[/yellow] {agent_mod.runner_class()().billing_note()}", highlight=False)
        for name in agent_mod.RUNNERS:
            other = agent_mod.status(name)
            if name != st["agent"]:
                console.print(f"  {'[green]ok[/green]  ' if other['ok'] else '[yellow]none[/yellow]'} agent {name} ({other['provider']}, optional): "
                              + (other["how"] if other["installed"] else f"the {other['binary']} CLI is not installed"), highlight=False)
    except agent_mod.AgentError as e:
        setup_issue(diagnostic_root, "agent_config", "The configured coding agent could not start")
        line(False, "agent", str(e))
        ok = False
    raise typer.Exit(0 if ok else 1)
