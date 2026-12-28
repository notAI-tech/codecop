# Review changes with a coding agent

CodeCop is a local MCP server and a skill. Your coding agent checks its own change in rounds before a pull request:
CodeCop hands out the questions and briefs, the agent runs what it needs and hands in answers and proof, and CodeCop
keeps the record and writes the pull request text. CodeCop makes no model calls of its own and needs no account.

## Set up

Install the [plugin](../plugins/codecop/README.md) in Claude Code or Codex. It supplies the skill, starts the server
and adds three hooks. Or install the CLI (`pipx install codecop`, Python 3.11+) and register the server yourself:

```sh
claude mcp add codecop -- codecop mcp      # Claude Code
codex mcp add codecop -- codecop mcp       # Codex
codecop skill install                      # the skill for Claude Code (--project for this checkout only)
codecop skill install --agents-md          # also write the guidance into AGENTS.md
```

`codecop mcp --print-config` prints the stdio configuration for other clients. Use the plugin or a manual
registration, not both.

## The tools

Every call takes `checkout`, the absolute Git root.

| Tool | What it does |
|---|---|
| `context` | Recalls lessons, facts, earlier work and problems an earlier review recorded as already in the code (while no later review says fixed) of this project that match `goal`, the closest matches first, and the commands of earlier reviews that were slow or did not finish. For a build, up to four lines give runtime facts marked Verified or Estimated first, then paired deployment files with literal declarations. While this checkout knows of an open pull request, `context` and `review` first ask GitHub whether it was merged or closed. A goal of `table:NAME`, `queue:NAME`, `route:PATH`, `setting:NAME` or `function:NAME` lists other readers and writers of that name in this checkout and in records other projects sent through the team console; `regex:PATTERN` gives hostile inputs to time the pattern with; `history:N` reads the repository's past pull requests (below). `refresh_pr` reads the comments of one pull request, only when the developer asks. |
| `search` | Finds code in this checkout and its linked checkouts. It reads the files as they are and keeps no record; it needs no review, GitHub or console, and outside a Git checkout it says so and writes nothing. `query` is required; `kind` is one of `code` (the default), `lines`, `outline`, `callers` and `impact`, and any other kind is an error naming these. `code` returns the source of the best matches: definitions the query names exactly, whatever their length (`Class.method` narrows to the method in that class; a query of one name gets all its definitions, a plain word in a sentence only one it names alone), then those whose name parts carry the query's rarer words; then further places as `path:line signature` (at most 3 blocks, 150 lines and about 16,000 characters of code, 10 further places; nothing when nothing matches well). A block marked whole has every line of the definition, none shortened; a part names the lines it shows and the lines left out, to read from the file; a definition the file no longer holds whole is left out. `code` gives likely places, not every occurrence. `lines` (a name or a regex; `^` anchors at each line's start) lists matching lines under the function or class each sits in, marking definitions and references by name (not resolved); it shows about 60 lines and says how many more there are. `outline` (a path, or `PATH:LINE` from that line on) lists a file's functions and classes with line ranges; `callers` lists where a name is called, by name and not resolved, under the function or class each call sits in, and `impact` adds where those are called. They read the references the grammars' own tags name: calls in Python, Ruby, Rust, Go, Java, JavaScript, PHP and Scala; also uses of a class or type in Go, Java, JavaScript, TypeScript, PHP, Scala and C# (C# names method calls as sends; TypeScript adds JavaScript's calls); none in C, C++ and Swift. An attribute read, a string or a decorator is not a call: `lines` finds those, and an empty answer says so. Both say what they leave out: names defined in more than two places are not followed, at most 20 names are followed, at most 500 uses of a name are read, six line numbers per place are listed. Files parse with tree-sitter's official grammars (Python, JavaScript, TypeScript, Go, PHP, Java, Ruby, Rust, C#, C, C++, Scala, Swift); other files give plain `path:line` hits. `code`, `callers` and `impact` read an index kept in CodeCop's state folder, never in the checkout: one SQLite file per checkout with each file's definitions and references by name, brought up to date for the files that changed on each call (the first build of a large repository takes seconds). Ranking by words needs SQLite's FTS5; a Python whose SQLite lacks it matches names only, and an answer that finds nothing says so. |
| `review` | The first review asks how this repository runs for real users unless a runtime fact already exists. Deployment questions take plain answers and never block publication. Starts a review round of the working change (or the commits against `base`) and returns the procedure: questions, places to answer for, earlier findings to retest, and a folder outside the checkout with briefs for fresh agents. `check` instead checks one thing on request, with or without a change: a path with lines (`src/db.py:10-40`) or pasted text. It returns the places CodeCop's patterns find there, what a change would be asked about each, the other readers and writers of a table and hostile inputs for a regex, and asks for a better version with before and after numbers. It keeps no record. |
| `note` | Saves the round once: findings, answers per id, what was not checked, steps and their time, learnings, facts, business-rule changes, screenshots, the developer's decisions and the agent's own assumptions, and how the change connects to the project's other repositories (`connects`: the repository's name, never a checkout path, how, and where). For settings the hand-out names, send `descriptions` as a map such as `{"REGION": "Chooses where files are stored."}`. A fact takes `{subject, value, basis, dimension?, proof?}`. Use dimension `runtime` with the subjects `where it runs`, `machines`, `storage` and `migrations and jobs`. Cite `path:line` in the basis (prefix a linked file with its checkout folder name). Ask the developer about gaps, including which branch or values file serves real users. CodeCop marks a runtime fact Verified if its value has at least one token starting with a digit and every such token appears whole on a cited line. A proof file containing the value also verifies it. Otherwise it marks it Estimated. CodeCop reads the file once and rechecks citations at review. Descriptions or facts alone save no round, and CodeCop reports skipped entries and lines cut to 200 characters. The product map lists static reads, defaults visible in source and these descriptions. The current list is shared with testing records. Business rules, problems and screenshots name the part of the product they are about (`component`), and a non-advisory place's answer must name its part and what a person calls it (`{answer, part, name}`: the variable or flag, the table, the route or command, the service, the screen); the hand-out and the business-rules reader list the names used before, those given to the same files first. The reports are read from the review folder. While working, send `learnings` alone in `note` to record known traps, failing tests or exposed credentials (location only, never the value) immediately. Resend only refused entries. These lessons survive round updates and apply on every branch of this checkout until published. Like history lessons, they travel as records with the next pull request and sync when sharing is on. `link` alone records other checkouts of the same product. |
| `preview_pr` | Renders the pull request title and text locally, even offline, and returns a preview ID and approval digest. `number` updates an existing pull request. |
| `publish_pr` | Creates or updates the pull request on GitHub, only with the preview ID and the digest the developer approved. |

## A review round

1. `review` lists what to check. It offers four starting looks (missing pieces, business rules changed, what would
   make it break, where it lets someone do or see what they should not), says what in a change gives a reason for each
   and what CodeCop saw in this one; the coding agent starts those the change needs, each with only its brief, and
   names the others in note `skipped` with a reason, before the second look starts, which judges each choice; the
   pull request text and the review page show them. A second
   look runs in every first round; in a later round the coding agent may skip it with a reason (worth it after a fix
   that changed behaviour, not after an edit to documentation, tests or comments alone). The decisions look runs when the developer decided things beyond the opening request. Every
   kind of place CodeCop's patterns find on the changed lines (queries, regular expressions, new settings, model
   calls, routes, screens, background work, outbound calls, migrations, permission checks, parsing) is asked about
   with the proof it needs and counted in coverage. The security look's ways in are counted as places too; one at a
   route or permission check already asked about is that place. The rules it relied on can become lessons with the
   aspect `security`, which later security looks receive when they match the change.
2. The coding agent reads and runs what it needs, writes `review.md` and keeps proof files (test output,
   screenshots, query plans) in `proofs/`. A fresh second look reads the change after that. A fresh decisions look
   lists the developer's decisions from their messages, whether the change follows each, and the assumptions the
   change makes; the agent answers its points and sends the corrected lists in `note`.
   When the review identifies changed screen files and the screens check is on, capture each changed state in a browser,
   send the screenshots in `screens` and start the screens look. Only if no browser can run or nothing visible
   changed, send a `not_checked` entry whose `what` starts with `Screens`. Give the reason in a `why` tag,
   in `detail` or after `Screens` in `what`.
   Until either arrives, CodeCop keeps the note as incomplete and holds back `preview_pr`.
3. `note` records the answers. For each new reviewer point except a decisions point: when the agent changed
   code, tests or docs because of it, or it is still wrong, it is a finding in this round's list, fixed or not,
   with the point's id in `from`. Otherwise the answer starts with `no change needed` and quotes a line or cites a
   saved run, or with `not checked` and says why. The whole findings list is sent again when it changes.
   Findings carry a short title in plain words (what goes wrong and for whom), a
   `detail` with the cause, numbers and code names, a state (`open`, `fixed`, `pre_existing` or `mistake`), where
   they are, what raised them and their impact. Problems that were there before the change are shown as existing and never
   change the verdict; one the agent fixed all the same is recorded as fixed and as existing (`existing: true`).
4. After fixes, `review` again: open findings come back with F ids to retest. The second look reads the files changed
   since the last round it read, and the other looks and their answers carry over (the decisions look while no new
   developer message was recorded). When only the commit changed (the reviewed working tree committed as it was), the
   last round's record carries over and `preview_pr` needs no new round. A latest test run that failed stays open until
   a run passes or is blocked, or a finding or not-checked entry names the failing test the run gave as its `error`;
   one from before this round's changes, until the tests run again or a not-checked entry starting with "Tests" says
   why not. An unrelated existing problem or not-tested entry does not clear it.
5. `preview_pr`, then `publish_pr` after the developer approves that exact preview.

With the checklist on, the review hand-out can flag growth in unusually long source files, new definitions with
the same name and kind as one elsewhere (the grammars miss Go and Rust constants), and additions heavy
on comments. Answer each T id in `answers` with what you changed or why it stays. No proof file is needed.
The pull request text shows each hint with your answer in a fold.

Learnings (a glob, what to say or ask, optional regex) come back in later reviews of matching files. The hand-out asks
the agent to teach CodeCop this way: a place its patterns missed comes back as a place (an `aspect` and a `regex`),
a check worth repeating as a question (`ask`; globs `**` for every change). Records stay
on your machine under `~/.local/state/codecop` unless you connect a console ([sharing](sharing.md)).

Lessons from the repository's past: once per repository, the reply of `preview_pr` asks the agent to offer the
developer a reading of the merged pull requests of the last year, up to 200 (newest first, cut at about 400,000
characters). On yes the agent calls `context` with goal
`history:200`: CodeCop reads them with `gh` (bots left out by GitHub's author type), writes `history.md` (kept on this
machine, never proof, never sent) and a brief into the review folder, and the agent starts one fresh background agent
with that brief. Its lessons go in `note` `learnings` with `seen`, the pull request numbers each rests on. CodeCop
refuses one, naming the fix, when it rests on fewer than two of them, cites one not in the reading or one that did not
touch its files, or its files would have been asked on more than one in eight of the changes read. They are accepted
after the code moved, and they and the round's own lessons do not replace each other.

## The CLI

The same tools run from a terminal: `codecop review`, `codecop note --answers '{...}'`,
`codecop context --goal "..."`, `codecop search --query "..." --kind lines`, `codecop preview-pr --title "..." --base main` and `codecop publish-pr`.
Bare `codecop` prints how many CodeCop calls this branch made, with their time and words, and what to do next. `codecop link PATH` and `codecop unlink PATH` manage linked
checkouts. `codecop checks` shows the kinds of check (each reviewer agent and CodeCop's checklist), all on by
default; `codecop checks --off security` switches one off for this project and `--on` back on. A kind switched off
is not handed out, and the pull request text and the round record say so. `codecop --help` lists everything.

An agent whose own rules do not let it run the security look begins its why in `note` `skipped` with `declined`.
After two declines (one carried into the round after fixes counts once), CodeCop stops handing the look to that
agent (the MCP client's name) in this project and the developer is told; a review in which the look answered
clears a single decline.
`codecop checks --on security` hands it out again to every agent.

## See the reviews on your machine

`codecop view` opens this project's pages in your browser: the Overview, the Product map, the problems, what was not
tested, the lessons and each review with its screenshots. They are the same pages a team console shows, drawn from
the records on this machine only, connected or not. The page server listens on 127.0.0.1 only, needs no sign-in and
sends nothing anywhere; Ctrl+C stops it. Removing a lesson there stops it being asked on this machine; when the
checkout is connected to a team console, the next sync withdraws it for the whole team too.

## Hooks

The plugin's Stop hook reminds the agent once per hand-out when a review is unfinished. Its shell hook routes direct
GitHub CLI pull request writes through CodeCop. Set `codecop.managePRs` to false in the repository's local Git config
to opt out. The prompt hook keeps each message the developer types, with its time, session id and branch, in a
file of CodeCop's state folder for that checkout (`~/.local/state/codecop`, readable by you only). It keeps nothing
while the decisions look is switched off (`codecop checks --off decisions`). At `review`, the
messages recorded on the branch, and up to five that the same session sent just before the first of them (the task
often comes before the branch), go to `messages.md` in the review folder for the decisions look; when none carries
the branch (the agent made it in the turn the task came in), the latest session's messages do. They never leave
your machine (see [sharing](sharing.md)). Claude Code also runs this hook for turns it starts itself: a
background agent's report is left out, and others (a scheduled task) are kept and the decisions look is told to set them aside. Without the hook
the decisions come from the agent's own account, and the pull request says so. All hooks let actions through on
failure.
