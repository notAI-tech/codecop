"""Create and refresh GitHub pull requests with a bounded CodeCop review."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import quote

import typer

from . import cicmd, onboard_sync, onboarding, prprefs
from .proofs import change, github, push as proofs

app = typer.Typer(help="Preview, open or update a pull request.", invoke_without_command=True)
prprefs.register(app)


@app.command("guard", hidden=True)
def guard_cmd():
    from .prguard import guard
    return guard()


START, END = github.REVIEW_START, github.REVIEW_END


def _body(existing: str, review: str, summary: str = "") -> str:
    """Replace only one unambiguous, whole-line block. Preserve even trailing whitespace."""
    if START in review or END in review:
        raise ValueError("The generated review contains reserved markers.")
    newline = "\r\n" if "\r\n" in existing else "\n"
    block = newline.join([START, *review.splitlines(), END])
    if START in existing or END in existing:
        lines = existing.splitlines(keepends=True)
        markers = [line.rstrip("\r\n") for line in lines if START in line or END in line]
        if markers != [START, END]:
            raise ValueError("Ambiguous CodeCop review markers. Keep exactly one complete block.")
        before, _, tail = existing.partition(START)
        after = tail.partition(END)[2]
    else:
        before, after = existing, ""
        if before:
            before += newline * 2
    summary = newline.join(summary.splitlines())
    if summary and summary not in before + after:
        before += summary + newline * 2
    body = before + block + after
    if len(body) > 65536:
        raise ValueError("The pull request description exceeds GitHub's 65,536 character limit.")
    return body


def _team_review(doc, counts, url, *, sync="ready"):
    lines = ["### CodeCop review", "", *github.review_lead(doc, counts, compact=True)]
    if doc.get("_additional_review"):
        lines += ["", doc["_additional_review"]]
    if sync == "failed":
        lines += ["", "**Evidence sync failed.** This revision may be missing from the console.", "",
                  f"[Open project]({url})"]
    elif sync == "pending":
        lines += ["", f"Evidence sync pending · [Open project]({url})"]
    else:
        if sync == "partial":
            lines += ["", "**Some recordings did not reach the console.**"]
        lines += ["", f"[Review evidence in CodeCop]({url})"]
    return "\n".join(lines)


def _connected(root, team, doc, branch, number, counts, warnings, *, approved=""):
    from . import client

    server, org = team["server"].rstrip("/"), team["org"]
    console = f"{server}/o/{quote(org, safe='')}"
    sync = "ready"
    retry = f"codecop pr update {number}" if approved else "codecop prove push"
    try:
        token = client.load_token(server)
        if not token:
            raise ValueError("No console token")
        result = proofs.push(client.Client(server, token), org, root, doc, repo=team["repo"],
                             branch=branch, pr_number=number, **({"approved": approved} if approved else {}))
        url = f"{console}/building/changes/{int(result['table']['id'])}"
        if any(not f["sent"] for f in result["files"]):
            sync = "partial"
            warnings.append(f"Some recordings did not reach the console. Run {retry} to retry.")
    except (proofs.PushError, client.ApiError, OSError, ValueError, KeyError, TypeError):
        warnings.append(f"Proof sync failed. Check console access and retry with {retry}.")
        return _team_review(doc, counts, _project_url(team), sync="failed")
    return _team_review(doc, counts, url, sync=sync)


def _project_url(team):
    return (f"{team['server'].rstrip('/')}/o/{quote(team['org'], safe='')}"
            f"/pulls?project={quote(team['project'], safe='')}")


def _push(root, head, branch):
    import subprocess
    origin = change.git(root, "remote", "get-url", "origin").strip()
    if change.git(root, "remote", "get-url", "--push", "--all", "origin").splitlines() != [origin]:
        raise ValueError("The push destination differs from origin. Push manually and retry.")
    # Preserve the user's hooks. Push exactly the checked commit, without tags or force.
    proc = subprocess.run(["git", "-C", str(root), "push", "--no-follow-tags", "origin",
                           f"{head}:refs/heads/{branch}"], capture_output=True)
    if proc.returncode:
        raise ValueError("Git push failed. Check the branch and origin, then push manually and retry.")


def _check_pr(pr, repo, branch, base, head=None):
    for key, ref in (("head", branch), ("base", base)):
        side = pr[key]
        if (side.get("repo") or {}).get("full_name", "").lower() != repo.lower() or side["ref"] != ref:
            raise ValueError("Check out the pull request branch. Both branches must belong to origin.")
    if pr["state"] != "open" or (head and pr["head"]["sha"] != head):
        raise ValueError("The open pull request must point at your current commit. Push first or use --push.")


def publish(root: Path, *, title: str = "", summary: str = "", base: str = "", number: int | None = None,
            draft: bool = False, push: bool = False, logs: bool = False, recordings: bool = False, token: str = "",
            behavior: list[dict] | None = None) -> dict:
    """Publish a same-repository PR. Never infer permission to push a branch."""
    from .archmap.change import pr_details

    root = prprefs.checkout(root)
    repo, branch = proofs.team_remote_name(root), proofs.branch_of(root)
    created = number is None
    title, summary = title.strip(), summary.strip()
    if not repo or not branch or branch.startswith("codecop-evidence/"):
        raise ValueError("Use a feature branch with a github.com origin.")
    if created and not (title and summary):
        raise ValueError("A title and summary are required to open a pull request.")
    if not created and (type(number) is not int or number < 1 or base or draft or title):
        raise ValueError("Updates take a positive pull request number and an optional summary.")
    if len(summary) > 600:
        raise ValueError("Keep the PR summary within 600 characters. CodeCop adds the evidence separately.")
    if START in summary or END in summary:
        raise ValueError("Keep CodeCop review markers out of the summary.")
    token = token or os.environ.get("GH_TOKEN") or cicmd._comment_token("GITHUB_TOKEN", github.API)
    if not token:
        raise ValueError("Run gh auth login or set GH_TOKEN or GITHUB_TOKEN.")
    state = onboarding.state(root)
    team = onboard_sync.connected(root) if state.get("team") else None
    if state.get("team") and not team:
        raise ValueError("The saved console connection is no longer valid. Run codecop login and codecop init again.")

    def call(method, path, body=None):
        return cicmd._github(method, f"{github.API}/repos/{repo}{path}", token, body)

    warnings = []
    opened = None
    try:
        if created:
            default = call("GET", "")["default_branch"]
            base = base or default
            if branch == default:
                raise ValueError("Check out a feature branch before opening a pull request.")
            base_sha = call("GET", f"/branches/{quote(base, safe='')}")["commit"]["sha"]
        else:
            pr = call("GET", f"/pulls/{number}")
            base, base_sha = pr["base"]["ref"], pr["base"]["sha"]
            _check_pr(pr, repo, branch, base)
            _body(pr.get("body") or "", "", summary)
        if branch == base or base.startswith("codecop-evidence/"):
            raise ValueError("Use separate feature and base branches.")
        head = change.sha_of(root, "HEAD")
        merge = change.git(root, "merge-base", base_sha, head, ok=True).strip()
        if not merge or merge == head:
            raise ValueError("Fetch origin and ensure the feature has commits beyond the base.")
        doc, counts, files, labels = github.collect(
            root, base_sha, logs and not team, attachments=recordings and not team, verify=True)
        ch = doc["change"]
        if ch["commit"] != head or ch["base"] != merge:
            raise ValueError("Checkout changed. Retry from the latest head.")
        from .archmap import pr_review
        from .archmap.progressive import scope_files
        reviewing = behavior or doc.get("ui_changes")
        if reviewing and not push:
            remote_head = (call("GET", f"/branches/{quote(branch, safe='')}")["commit"]["sha"]
                           if created else pr["head"]["sha"])
            if remote_head != head:
                raise ValueError("Push the latest commit first or use --push.")
        investigation = pr_review.prepare(root, doc, behavior, warnings)
        existing = "" if created else pr.get("body") or ""
        before, _, tail = existing.partition(START)
        doc["_pr_base_tip"] = base_sha
        doc["_pr_summary"] = "\n".join((before, tail.partition(END)[2], summary)).strip()
        logic = "" if team else pr_details(root, merge, head, scope_files=scope_files(doc), include_touched=False)

        def local(commit=None):
            section = github._body(repo, doc, counts, files if commit else {}, labels, commit)
            return section.removeprefix(github.MARKER).strip() + ("\n\n" + logic if logic else "")

        # Mark connected PRs on the initial POST so a fast webhook never
        # mistakes this for an unmanaged PR and posts a duplicate comment.
        initial = _team_review(doc, counts, _project_url(team), sync="pending") if team else local()
        if created:
            body = _body(f"## Summary\n\n{summary}", initial)
        if not team and files:
            _body(body if created else pr.get("body") or "", local("0" * 40), "" if created else summary)
        pr_review.ensure_current(root, base_sha, head, branch)
        if push:
            _push(root, head, branch)
        if created:
            if call("GET", f"/branches/{quote(branch, safe='')}")["commit"]["sha"] != head:
                raise ValueError("Push the latest commit first or use --push.")
            pr = call("POST", "/pulls", dict(title=title, body=body, base=base, head=branch, draft=draft))
            number = opened = pr["number"]
            summary = ""

        def current():
            pr = call("GET", f"/pulls/{number}")
            _check_pr(pr, repo, branch, base, head)
            if pr["base"]["sha"] != base_sha:
                raise ValueError("The base moved. Fetch and retry.")
            return pr.get("body") or ""

        existing = current()
        if team:
            review = _connected(root, team, doc, branch, number, counts, warnings)
        else:
            commit = github._upload(call, f"codecop-evidence/pr-{number}", files) if files else None
            review = local(commit)
        if files or team:
            existing = current()
        body = _body(existing, review, summary)
        if existing != body:
            call("PATCH", f"/pulls/{number}", {"body": body})
    except (cicmd.GitHubError, change.ChangeError, ValueError, OSError) as exc:
        if opened:
            raise ValueError(f"Opened PR #{opened}. Retry the review with codecop pr update {opened}. {exc}") from exc
        raise ValueError(str(exc)) from exc
    return dict(number=number, url=f"https://github.com/{repo}/pull/{number}", repo=repo, head=head,
                created=created, body=body, warnings=warnings, investigation=investigation,
                local_gaps=doc.get("local_gaps", []),
                review_suggestions=doc.get("review_suggestions") or [])


def _run(as_json, **options):
    try:
        result = publish(Path.cwd(), **options)
    except (ValueError, change.ChangeError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps(result))
    else:
        typer.echo(result["url"])
        from .proofs import advice
        for hint in advice.lines(result):
            typer.echo(hint)
        for gap in result.get("local_gaps", []):
            typer.echo(gap)
        for warning in result["warnings"]:
            typer.echo(warning, err=True)


@app.command("create-with-attachments", hidden=True)
def create_legacy(title: str = typer.Option(...), summary: str = typer.Option(...), base: str = typer.Option(""),
           draft: bool = typer.Option(False), push: bool = typer.Option(False, "--push", help="Push HEAD to origin first."),
           recordings: bool = typer.Option(False, "--recordings", help="Include reviewed local recordings and screenshots on GitHub."),
           logs: bool = typer.Option(False, "--logs", help="Include local proof logs on GitHub."),
           as_json: bool = typer.Option(False, "--json")):
    """Review this change locally and open a GitHub PR. Attachments are opt-in."""
    _run(as_json, title=title, summary=summary, base=base, draft=draft, push=push, logs=logs, recordings=recordings)


@app.command("update-with-attachments", hidden=True)
def update_legacy(number: int, summary: str = typer.Option("", help="Add a paragraph without replacing the author's text."),
           push: bool = typer.Option(False, "--push", help="Push HEAD to origin first."),
           recordings: bool = typer.Option(False, "--recordings", help="Include reviewed local recordings and screenshots on GitHub."),
           logs: bool = typer.Option(False, "--logs", help="Include local proof logs on GitHub."),
           as_json: bool = typer.Option(False, "--json")):
    """Refresh the review section of an existing GitHub pull request."""
    _run(as_json, number=number, summary=summary, push=push, logs=logs, recordings=recordings)


def _preview_cli(*, action="", preview_id="", as_json=False, draft=False, **options):
    from . import prpreview
    root = Path.cwd()
    try:
        if preview_id:
            if any(options.values()):
                raise ValueError("Use --preview alone. To change the contents, make a new preview.")
        else:
            if action == "update" and options.get("number") is None:
                raise ValueError("Specify the PR number or use --preview ID.")
            if options.get("controls"):
                options["controls"] = json.loads(options["controls"])
            if options.get("behavior"):
                options["behavior"] = json.loads(options["behavior"])
            result = prpreview.preview(root, **options)
            preview_id = result["preview_id"]
            if (result.get("sync") or {}).get("blocked"):
                if action:
                    raise ValueError(result["sync"]["blocked"])
                typer.echo(json.dumps(result) if as_json else result["text"])
                return
            if not action:
                if as_json:
                    typer.echo(json.dumps(result))
                else:
                    typer.echo(result["text"])
                    if not result["repo"] or not result["branch"]:
                        typer.echo("To publish, use a feature branch with a github.com origin and preview again.")
                        return
                    command = "update" if options.get("number") else "create"
                    typer.echo(f"\nTo publish, run codecop pr {command} --preview {preview_id}")
                return
            if as_json:
                raise ValueError("To publish noninteractively, run codecop pr --json first and pass --preview ID.")
            typer.echo(result["text"])
            question = "Update this PR?" if action == "update" else "Open this draft PR?" if draft else "Open this PR?"
            if result.get("sync"):
                question = question.rstrip("?") + " and share the listed evidence with the team?"
            if not typer.confirm(question):
                typer.echo("Nothing published.")
                return
        result = prpreview.publish(root, preview_id=preview_id, draft=draft, update=action == "update")
        typer.echo(json.dumps(result) if as_json else result["text"])
    except (ValueError, change.ChangeError, OSError) as exc:
        if as_json:
            typer.echo(json.dumps({"error": str(exc)}))
        else:
            typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.callback()
def preview(ctx: typer.Context,
            base: str = typer.Option("", help="Target branch for a new pull request."),
            number: int | None = typer.Option(None, min=1, help="Read the current PR from GitHub to preview an update."),
            title: str = typer.Option("", help="Defaults to the latest commit subject."),
            summary: str = typer.Option("", help="Explain why the change matters to reviewers."),
            behavior: str = typer.Option("", help="Cited product decisions as JSON with review_id and changes."),
            controls: str = typer.Option("", help="JSON groups of configuration keys, effect and source at file:line."),
            as_json: bool = typer.Option(False, "--json")):
    """Preview the committed change privately. Use --number to read an existing PR from GitHub."""
    if ctx.invoked_subcommand is None:
        _preview_cli(base=base, number=number, title=title, summary=summary, controls=controls or None, behavior=behavior or None, as_json=as_json)
    elif base or number is not None or title or summary or controls or behavior or as_json:
        raise typer.BadParameter("Place options after the subcommand.")


@app.command()
def create(title: str = typer.Option(""), summary: str = typer.Option(""), base: str = typer.Option(""),
           draft: bool = typer.Option(False), preview_id: str = typer.Option("", "--preview"),
           as_json: bool = typer.Option(False, "--json")):
    """Preview and confirm a new GitHub pull request, or publish an inspected preview by ID."""
    _preview_cli(action="create", title=title, summary=summary, base=base, draft=draft,
                 preview_id=preview_id, as_json=as_json)


@app.command()
def update(number: int | None = typer.Argument(None), summary: str = typer.Option(""),
           preview_id: str = typer.Option("", "--preview"), as_json: bool = typer.Option(False, "--json")):
    """Preview and confirm a PR description update, or publish an inspected preview by ID."""
    _preview_cli(action="update", number=number, summary=summary, preview_id=preview_id, as_json=as_json)
