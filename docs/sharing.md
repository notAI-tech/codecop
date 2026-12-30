# Sign-in and sharing with a team console

CodeCop works fully on your machine. A team can also connect a project to a CodeCop console, so reviews, learnings
and evidence reach teammates and their next `context` calls.

## Sign in

```sh
codecop login                  # prints a link and a code to approve in the browser
codecop login --finish         # completes the approved sign-in
codecop whoami                 # verifies the account and lists its organizations
```

`--server` picks another console. The sign-in is kept in the system keychain, or, when there is no keychain, in
`~/.config/codecop/credentials.json` (readable by you only); `CODECOP_TOKEN` and `CODECOP_SERVER` override it.
`codecop logout` removes it.

`codecop whoami` uses the current CLI credential to request `GET /api/v1/me` from the configured console.
It sends no repository details or review data. The console records the token’s last use. The command works
outside Git. In a checkout it also shows the configured project and the learning and testing sync settings.
These settings do not prove a sync succeeded. A local project stays local even when you are signed in.
The command exits with status 1 when it cannot verify the account. A rejected credential, an older console
without the endpoint and a network failure are reported separately. It leaves the saved credential in place.

## The developer's messages

The plugin's prompt hook keeps the messages you type to the coding agent in CodeCop's state folder on your machine, so
a fresh agent can check the change against your decisions; with the decisions look switched off for the project
(`codecop checks --off decisions`) it keeps nothing. They never leave your machine: they are not synced, not
captured as proof and not put in a pull request, and they are never written inside the checkout. The pull request and
the console get the decisions only as the coding agent wrote them in its own words.

## The line on your screen

At the end of a turn in which the plugin's Stop hook does not hold the agent back, it shows one line in Claude Code
and Codex with the newest state of the record: the published pull request, else that the pull request text is ready,
else the round with the problems found, fixed and open and what is not tested. The first two end with where the full
record is. Projects sharing testing records link to the review. Other projects show `codecop view`. It appears only when it differs from the last line shown for the checkout; it is a hook message for your screen, the hook adds
nothing to the agent's context, and `codecop checks --off status_line` switches it off for the project.

## Code in front of the agent

When a prompt you type in the main session names a function, method or class written as code (`fooBar`, `foo_bar`,
`name(`, `Class.method`, or a dotted name by its last part) and that name is defined in the repository, the plugin's
prompt hook puts its definition in front of the agent with your message: at most three definitions and about 80 lines,
each block marked whole or part. A name with more than two definitions gets at most three of its places instead of
code. The agent is told it can find more with CodeCop's `search` tool, and you see one line saying what was put there;
the first such line in a session also names the switch that turns it off. Every other prompt gets nothing.

The hook never waits for CodeCop's index of the repository to be built: the first time a prompt names code in a
checkout, the index is built in the background and that prompt gets nothing; once the index is built, later prompts
that name code get it. The index is kept in CodeCop's state folder on your machine, never inside the checkout, and is
never sent anywhere. It is on by default; `codecop checks --off prompt_code` turns it off for the project, and the
`search` tool stays available.

## Connect a checkout

```sh
codecop sync connect ORGANIZATION/PROJECT      # connect and send what is queued
codecop sync status                            # destination and choices
codecop sync now                               # send what is queued again
```

ORGANIZATION is your organisation's name on the console, whose start page and Settings show these commands with it
filled in; PROJECT is a name you choose for this repository, and the first connect creates the project.

The checkout needs a Git remote (`git remote add origin URL`): the console knows a project by its repository, so
`sync connect` refuses a checkout without one and changes nothing. After connecting, and in `sync status`, it prints
the address of the project's page on the console.

Connecting moves what the checkout already did local-only into the project and sends it at once: a review in progress
goes on from its last round. To keep something back, choose on `sync connect` itself, before that first transfer:
`codecop sync connect ORGANIZATION/PROJECT --no-testing` or `--no-learnings`. `codecop sync share --no-learnings`
(or `--learnings`, `--testing`, `--no-testing`) changes the choice later. `codecop sync disconnect` goes back to local
only; saved records stay.

Two choices, both on by default: `learnings` (learnings and facts) and `testing` (the review, findings, steps,
business-rule changes, screenshots with their marks, the review texts and the proof files).

With `testing`, the product map also shares one current settings list per repository. It includes names, flag
labels, defaults visible in source, the file and line of each read, and any descriptions the coding agent supplied.
The list identifies the branch and scan time, and each round includes settings added or removed and default changes with their before and after values.
The list comes from the working tree, including changes outside the review. CodeCop never reads the runtime values
for this list. Other checkouts of that repository receive the descriptions on sync.

The same `testing` choice shares deployment file names and literal declarations, setting locations, refreshed
citation marks, branch and scan time. Runtime facts follow the `learnings` choice. A fact’s proof file stays local.
The team console shows a repository’s declarations only after that repository connects, and linked checkout paths never leave this machine.

With `testing`, each round also carries:

- the reviewed commit, whether the working tree had uncommitted changes, the changed file paths with lines added and
  removed, and the kinds of code touched;
- for a later round, the round it builds on and the files it read again, or that it carried a round over unchanged
  at a new commit;
- what was not checked, each line with its reason and, when the coding agent names it, the service or tool it needed
  (for example `postgres`);
- each timed step's short command, and for a step that stopped, its one failing line and what it needed;
- the developer's decisions and the coding agent's assumptions as the coding agent wrote them in its own words,
  whether the change follows each decision and where, how many of the developer's messages were recorded and the
  session id of the latest one;
- each reviewer agent's points and the coding agent's answer to each, and its answers to CodeCop's own questions,
  by id;
- the reviews the coding agent chose not to start, each with its reason;
- the part of the product a business rule or finding concerns, when the coding agent names it;
- for each place CodeCop lists in the change, its file and line, that line of code (up to 160 characters) and the
  coding agent's answer about it, with the proof files the answer names;
- the CodeCop version and a short operating system name (for example `Linux 6.8 x86_64`).

Each review round is sent when it is noted, also when it never becomes a pull request: its testing records and files
go then. Learnings go only with a published pull request, which also sends its pull request number with the round's
records again. For each pull request CodeCop published, the console also receives its target branch, address, whether
it is a draft, and its state (open, merged or closed, with the time) as CodeCop last read it from GitHub. CodeCop
reads it when it creates or updates the pull request, when it refreshes its comments, and at each `context` and
`review` while it knows of an open pull request of that repository: one list request to GitHub, given at most 10
seconds, none when nothing is open, never reading comments or writing to GitHub. A merge puts the pull request's
learnings in force; a close withdraws them. A connected `context` also syncs. The console tells each member's CodeCop
which pull requests of that repository it still has as open, so the merge is seen at any member's next `context` or
`review` there and reaches everyone; merged or closed is never taken back to open.
