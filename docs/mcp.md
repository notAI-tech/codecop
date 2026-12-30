# Review changes with a coding agent

CodeCop is a local MCP server and a skill. Your coding agent checks its own change in rounds before a pull request:
CodeCop hands out the questions and briefs, the agent runs what it needs and hands in answers and proof, and CodeCop
keeps the record and writes the pull request text. CodeCop makes no model calls of its own and needs no account.

## Set up

Install the [plugin](../plugins/codecop/README.md) in Claude Code or Codex. It supplies the skill, starts the server
and adds four hooks. Or install the CLI (`pipx install codecop`, Python 3.11+) and register the server yourself:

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
| `preview_pr` | Renders the pull request title and text locally, even offline, and returns a preview ID. `number` updates an existing pull request. |
| `publish_pr` | Creates or updates a requested pull request on GitHub using the saved preview ID. Rechecks the review and branch before writing. |

## A review round

1. `review` lists what to check. It offers four starting looks (missing pieces, business rules changed, what would
   make it break, where it lets someone do or see what they should not), says what in a change gives a reason for each
   and what CodeCop saw in this one; the coding agent starts those the change needs, each with only its brief, and
   names the others in note `skipped` with a reason, before the second look starts, which judges each choice; the
   review record keeps the reasons. A fresh second look is required on each changed version unless the project
   switched it off. A commit with unchanged content carries the existing review forward. The decisions look runs when the developer decided things beyond the opening request. Every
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
   changed, send a `not_checked` entry whose `what` starts with `Screens`. Give a specific reason in `why` or `detail`.
   A missing screenshot keeps the review incomplete unless nothing visible changed. The preview remains available.
3. `note` records the answers. For material behaviour risks the existing reviewer appends
   `| Verify: <action and expected result>` to the point and can add `| Suggest: <possible fix>`.
   The coding agent chooses the fix. It links a finding by `from`, gives the observation in `detail` and saves
   fresh run output as `proof`, including for a dismissal (`mistake`) or a base reproduction (`pre_existing`).
   Unverified risks stay open with a reason and blocker assessment. CodeCop checks the attachment and its
   freshness. For visibility checks marked `| UI:`, it also compares the requested states with
   [the saved browser observations](#visibility-checks). The agent judges the broader claim.
   For each other new reviewer point except a decisions point: when the agent changed
   code, tests or docs because of it, or it is still wrong, it is a finding in this round's list, fixed or not,
   with the point's id in `from`. Otherwise the answer starts with `no change needed` and quotes a line or cites a
   saved run, or with `not checked` and says why. The whole findings list is sent again when it changes.
   Findings carry a short title in plain words (what goes wrong and for whom), a
   `detail` with the cause, numbers and code names, a state (`open`, `fixed`, `pre_existing` or `mistake`), where
   they are, what raised them and their impact. Problems that were there before the change are shown as existing and never
   change the verdict; one the agent fixed all the same is recorded as fixed and as existing (`existing: true`).
   During PR review, “fix everything” covers regressions and missing parts of the requested behaviour, even
   across files. Leave unrelated base bugs alone unless the developer asks for them or the task depends on
   fixing them. Record the base evidence and explain any necessary exception.
4. After fixes, `review` again: open findings come back with F ids to retest. The second look reads the files changed
   since the last round it read. It checks fixes and affected callers, using the earlier commit when available
   or the base diff of affected files for an uncommitted snapshot. Other looks and their answers carry over (the decisions look while no new
   developer message was recorded). When only the commit changed (the reviewed working tree committed as it was), the
   last round's record carries over and `preview_pr` needs no new round. A latest test run that failed stays open until
   a run passes or is blocked, or a finding or not-checked entry names the failing test the run gave as its `error`;
   one from before this round's changes, until the tests run again or a not-checked entry starting with "Tests" says
   why not. An unrelated existing problem or not-tested entry does not clear it.
5. For a requested PR, call `preview_pr`, then `publish_pr` with the returned `preview_id`. If asked to show the PR first, wait after showing the preview.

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

The Stop hook reminds the agent once per unfinished review. The prompt hook saves a checkout fingerprint per
session even when prompt retention is off. If HEAD and the working tree are unchanged at Stop, the hook stays
quiet. When Codex supplies a thread ID, another Codex session cannot consume that thread’s reminder.
Without a prompt fingerprint the hook falls back to the review record. At startup the plugin
explains how to route PR writes. CodeCop does not require an early draft. If a project needs one for tracking,
an authorized agent can open it directly. The hook reminds the agent to complete review, fix blockers and update the same draft.
The hook blocks `gh pr ready` until the current checkout has a complete review.
Use `number` and the current draft state to update an existing PR. The same review requirements apply.

The pre-tool hook checks commands throughout a shell call, including after `cd`, commits and pushes. It covers
`gh pr create` and `gh pr edit`, literal GitHub pull request REST writes and inline create/update mutations
via `gh api` or `curl`, and GitHub MCP create and title/body update events when the client exposes them.
If one command needs routing, the client blocks the entire call before running it. Run ordinary work separately.
The hook cannot inspect arbitrary scripts, dynamic commands or tools hidden by the client. Set `codecop.managePRs`
to false in the repository's local Git config to opt out. The prompt hook keeps each message the developer types, with its time, session id and branch, in a
file of CodeCop's state folder for that checkout (`~/.local/state/codecop`, readable by you only). It keeps nothing
while the decisions look is switched off (`codecop checks --off decisions`). At `review`, the
messages recorded on the branch, and up to five that the same session sent just before the first of them (the task
often comes before the branch), go to `messages.md` in the review folder for the decisions look; when none carries
the branch (the agent made it in the turn the task came in), the latest session's messages do. They never leave
your machine (see [sharing](sharing.md)). Claude Code also runs this hook for turns it starts itself: a
background agent's report is left out, and others (a scheduled task) are kept and the decisions look is told to set them aside. Without the hook
the decisions come from the agent's own account, and the pull request says so. All hooks let actions through on
failure.


### Completing a review

Once the draft and proof are ready, start a fresh agent with only `brief.md`. Record its report and answer its
points. If the reviewer cannot run, send `second_look_unavailable` with `attempt` and `error`. This preserves the
failure and leaves the review incomplete. Only specialist reviews can be skipped.

Record behaviour in `changes` or send `[]` for unchanged behaviour. Capture the changed state, mark the affected
elements with `marks[].change` for visible rules and request independent inspection using `screens-brief.md`.
Replacing an image requires another inspection. Use the `unchanged` reason for screen files with no visible change.

Fix safe, in-scope blockers before requesting review unless the developer asked for review only. Rerun tests,
record the fix with proof in `note`, then call `review` again on the changed code. CodeCop makes no edits itself.
Findings default to blocking unless the impact is `user_confusion` or `upkeep`. Set `blocker` explicitly when
the impact alone is misleading. Give every open finding a short `reason` explaining why it can wait or what
prevents a safe fix. An open blocker stays incomplete even with a reason. Resubmit under the same title, location and source ids
or use the earlier round's F id. Omitted open findings stay on the record. Explain a dismissal or pre-existing issue in `detail` or `reason` even if a proof file is attached.
Give skipped checks a concrete cause, including `detail` when the tag is generic (such as `unchanged`).
Explain unmet decisions in `missing`. A bare “not needed” leaves the review incomplete.

The PR leads with the two most important rules in the supplied order. Blockers stay visible. For more than
two deferrals, local PRs fold the list and connected PRs link to the full review when testing is shared.
Use `codecop view` to inspect the complete evidence and the reasons behind review decisions.

Use `preview_pr` for reviewed drafts and saved descriptions too. A preview can show missing checks. A request to commit, push or save text alone never authorizes publication.
When checks are missing, obtain explicit developer approval of those gaps before
passing `allow_incomplete: true` to `publish_pr` or `--allow-incomplete` to `publish-pr`.

## Visibility checks

For a material concern about a control appearing or disappearing, the existing reviewer can ask
for specific evidence on the same point, for example:

```text
- Escape also closes the application panel | Verify: press Escape and wait for the dialog to close | UI: dialog=hidden panel=visible
```

Use simple lowercase aliases for the controls. With Node Playwright 1.63+, run the action once
inside the normal browser check, using the helper URL from the handout.

```js
const { verifyUI } = await import(helperURL)
const dialog = page.getByRole('dialog')
const panel = page.getByRole('complementary')
await verifyUI(page, {
  point: 'S1', path: proofsDir + '/escape.json', targets: { dialog, panel },
  act: () => page.keyboard.press('Escape'),
  settle: () => dialog.waitFor({ state: 'hidden' })
})
```

Wait for the actual application transition in `settle`. The helper records the named controls before
the action, after the wait and again at least 500 ms later. Each visible locator must resolve to one
accessible control. The file contains aliases, roles and boxes. It omits page text, field values and
accessible names. Use synthetic data and review the file before attaching it.

To dismiss the example, attach `proofs/escape.json` in the finding's `proof`, with `from: "S1"`,
`state: "mistake"` and the observed result in `detail`. Use `hidden` for a control that disappears,
`appears` for one that becomes visible, and `visible` for final visibility regardless of the initial
state. Both later samples must match every requested state. A missing or conflicting
result leaves verification outstanding even if a separate log says PASS. Fix the issue or record
it as open with a reason and blocker assessment. Ordinary verification requests accept their
usual evidence.

Visibility cannot establish that a control accepts input, retains data or stays open indefinitely.
Exercise those claims separately. The helper records what the agent's locators observed. CodeCop
does not independently authenticate the recording or choose locators.

## Marked screenshots

Use the module URL from the review handout with Node Playwright. Once you have asserted the
expected state, pass a locator for the element that demonstrates the rule. The helper measures
it in viewport CSS pixels and returns one entry for the usual `note.screens` array.

```js
const demo = await import(helperURL)
const saved = await demo.screenshot(page, {
  path: proofsDir + '/saved.png',
  component: 'Feedback',
  element: page.getByRole('status'),
  rule: 2,
  caption: 'The application shows the edited feedback.'
})
```

Use a new absolute PNG path for each capture. Use the 1-based rule number or its C id.
For comparisons add `side` and `of`. The helper scrolls the locator into view and checks
its position before and after capture. Inspect the image for obstructions. For multiple
marks on a single image, the manual `marks` format is still available.

Pass `mask: [locator]` for a visible field to hide in the PNG. Each locator must match
one visible element. Masking does not protect a GIF. Never record a flow with sensitive data.

## Optional workflow demo

For a short interaction, record the same Playwright check that collects marked screenshots. Use one
clean page with synthetic data. Skip recording if setup, sign-in, private data or other tabs could appear.
Use the helper URL in the review handout and the review folder's `proofs` directory for `proofsDir`.
Use Node Playwright 1.59 or newer. When setting up a fresh check, install current Playwright in a temporary
directory. Leave the project's dependencies and lockfiles alone. Older installations can skip the demo.

```js
const { start } = await import(helperURL)
const stop = await start(page)
// Run the usual workflow, assertions and screenshots here.
const gif = await stop(proofsDir + "/flow.gif") // before closing the browser
```

On supported Playwright versions (tested on 1.66), GIFs highlight targets and click positions
with action titles hidden. Older clients without styling support record a plain GIF.
Skip recording for timing-sensitive checks because Playwright pauses for 250 ms before each highlighted action.

The helper samples the live interaction and encodes it in a separate offline page using bundled
[gifenc](https://github.com/mattdesl/gifenc) 1.0.3. No FFmpeg or encoder download is required.
If `gif` is null, keep the screenshots. Never rerun a check just to record it.

Inspect the entire recording before including it. In `note`, send
`"demo": {"path": "proofs/flow.gif", "shows": "Add and edit feedback", "reviewed": true}`.
The CLI equivalent is `codecop note --demo '{"path":"proofs/flow.gif","shows":"Add and edit feedback","reviewed":true}'`.
Set `demo` to `[]` to clear it. A rejected replacement clears the old clip. A changed version needs its own demo.

The limit is 15 seconds and 2 MiB. Existing WebM workflows can still use FFmpeg on PATH.
If conversion fails, continue with screenshots. The WebM stays local. An explicitly included GIF goes to
the repository when the PR is published, including when sharing reviews. It is separate from console sync.
The recording cannot replace marked screenshots or a requested verification result.
