# The pull request text

CodeCop writes the pull request from the last review round of the branch. Nothing reaches GitHub until the developer
approves one preview.

## Preview and publish

Commit the change and review it again: a preview of a dirty checkout is local only. Then `preview_pr` (or
`codecop preview-pr --title "..." --base main`) shows the destination, the title and the full text, any proof files
that would be uploaded for a connected project, a preview ID and an approval digest. Edits after the preview need a
new one. Push the branch to GitHub yourself and sign in to the GitHub CLI (`gh auth login`): publishing needs both.
`publish_pr` with that preview ID and digest creates the pull request, or updates it when the preview named a `number`.

## What the text holds

A connected project that shares its review record gets a short text, because the whole review is one click away
on the console: the opening; one line on what was checked (the risky places on the changed lines by their kind and
how they were checked, the tests the author ran with their counts, which fresh AI reviewers looked, the
screenshots), taken from the review's records; one line that counts the serious and small fixes, the problems still
open and what was not tested, with a link to the review's page; one line for each problem still open and each
request of the developer not carried out; what the round left unanswered; the assumption to confirm; where to
start reading; and the last line on the review. The detail
of each problem, the before and now, the screenshots with their marks and everything folded are on the review's page.
Publishing the short text stores no pictures in the repository.

A local project, and a connected project that does not share its review record, gets the longer text. It is still
short on purpose: what a reviewer needs is in the open, everything else is counted in a fold or kept in the record
(`codecop view` on the author's machine). In the open, in this order:

- **What changes for users**: the author's one sentence (`pitch` in note); without it, the review's `# ` title and
  the sentences under it.
- **Fixed while building**: how many serious problems of this change (security, lost data, wrong result, slow or down,
  cost) were fixed before the pull request, each by its kind and title, and how many small ones. The other fixes
  are called small only when each has a stated impact; without one they are counted as fixes. A fix without a proof
  file says it rests on the author's word. A problem that was already in the code is never counted here. When nothing
  was found, one calm line says so.
- **Before and now**: when the change alters one or two behaviours for users, each before and now; three or more are
  folded.
- **Still open**: each open problem of this change in a caution box with its place and the author's full detail; a
  developer's request not carried out, or only partly, in a warning box; and one line for what the round left
  unanswered (fresh agents' points, places on the changed lines, earlier problems not checked again, a failed or
  missing test run, changed screens without screenshots or a reason, round 1's second look not run,
  screenshots without a screens look).
  Absent when nothing is open.
- **Assumption to confirm** shows the most consequential assumption, with a link to the code when available.
- **Not tested yet**: each thing nobody checked, with its reason in the words the project pages use; the author's own
  words for each are in a fold under it.
- **Where to start reading**: up to three places the author names (`look_here` in note), each linked to its line at
  the reviewed commit.
- **Screens**: for each screen with a before and an after screenshot and marks, one picture CodeCop draws: both
  sides cropped to the marked element, enlarged and outlined, with the mark's words. Up to three are shown; a
  screenshot without marks or with one side only is shown as it is, after them or folded. Two identical screenshots
  are left out, and a mark that shows a problem already in the code is never drawn. On publish CodeCop stores the
  pictures as one commit on a side reference of the pull request's repository (`refs/codecop/shots/<branch>`, not a
  branch and not fetched by a clone) and links them there, so only people who can see the repository can see them;
  the preview says how many it will store. When storing them fails, the text goes without the pictures. Under them,
  one small line counts the screenshots and marks.
- **One line on the review**: the reviewed commit (only when the round read a commit, not uncommitted edits), how
  many fresh AI reviewers answered across the change, including reports left before the first note, which looks
  the author skipped entirely or chose not to repeat on the last round, and which did not run or were switched off.
  An agent whose own rules do not let it run the security look is named (the MCP client's name): the look was
  declined, or is no longer handed to that agent after two declines.
  It also says how many of the risky places on the changed lines were checked with a proof file, how many on the author's
  word and how many not at all; that the change
  matches the developer's requests when all were carried out, and who judged it (with no count and on the author's
  word when CodeCop recorded none of the developer's messages and the author added none); that the new tests fail
  without the change, when a run on the base or with the fix taken out failed as meant; the security reviewer's other
  points answered without a problem; when the last round with edits came after the last round in which a fresh
  reviewer ran, that none ran in it (the second look is then not also named as not run); and where the full record
  is.

  When the change adds or removes settings or changes their defaults, that small last line also names them.

  Where the full record is: a project sharing its review record links the review's page in its line of counts;
  otherwise the record stays on the author's machine (`codecop view`), and a local project also shows the address of
  the console a team can share the record on, the one `codecop login` signs in to.
  `codecop checks --off console_link` leaves that address out for the project; the `preview_pr` reply says so whenever
  the text carries it.

  A developer who does not want CodeCop named in the pull request runs `codecop checks --off name_in_pr` once in the
  checkout: the text then names neither CodeCop nor `codecop view` nor the console's address, and the rest of the
  text is unchanged. A short text keeps its link to the review's page. The two hidden marks around the section
  (`<!-- codecop:start -->` and `<!-- codecop:end -->`, not shown on the page) stay, because an update finds the
  section by them.

Folded, each with its count: the remaining and small fixes; three or more behaviours that change for users, before
and now; problems already in the code, found on the way and not from this change; the author's other assumptions to
confirm; the author's reason for each look skipped or not repeated; each hint that a long file grew or a
definition repeats, with the author's answer. When the checkout is local only (no
console holds the record), also this change's lessons; the author's full review stays in `codecop view`.

Kept out of the text, still in the record: the fresh agents' points and the author's answers, the places in the
changed code, test counts and commands, proof file names and the reviewers' own reports. Exploit steps are never
printed.

## After publication

When the pull request merges, the learnings and facts it carried become active for the project; when it closes
without merging, they are withdrawn.
