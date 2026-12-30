# The pull request text

CodeCop writes the pull request from the last review round of the branch. When asked to create or update a PR, the agent publishes after review without a second confirmation. A request to push a branch alone stops at the push. If asked to show the PR first, the agent waits after showing the preview.

## Preview and publish

Commit the change and review it again: a preview of a dirty checkout is local only. Then `preview_pr` (or
`codecop preview-pr --title "..." --base main`) shows the destination, the title and the full text, any proof files
that would be uploaded for a connected project and a preview ID. Edits after the preview need a
new one. Push the branch to GitHub yourself and sign in to the GitHub CLI (`gh auth login`): publishing needs both.
`publish_pr` with that preview ID creates the pull request, or updates it when the preview named a `number`.

## What the text holds

A project sharing reviews links to the console for screenshots and supporting evidence. Other projects
keep the full review in `codecop view` on the author's machine. An explicitly submitted demo appears in
either PR format. Review instructions such as “check again and fix issues” are process requests. Report
unmet product requirements separately.

- **What changes for users**: the author's one sentence (`pitch` in note); without it, the review's `# ` title and
  the sentences under it.
- **Before and now** shows the first two rules, then folds additional rules in local PRs.
- **Blockers and unmet requirements** stay visible. Local PRs show all significant deferrals and fill up to
  three places with minor ones. The remaining count points to the review record.
- **Fixed** highlights serious fixes. Additional fixes remain in the record and fold in local PRs.
- **Assumption to confirm** shows the most consequential assumption, with a link to the code when available.
- **Not tested yet**: each thing nobody checked, with its reason in the words the project pages use; the author's own
  words for each are in a fold under it.
- **Where to start reading**: up to three places the author names (`look_here` in note), each linked to its line at
  the reviewed commit.
- **Screens** show the marked area and its explanation even when only the new screen exists. Multiple
  marks are numbered to match the captions below the image. Simple before/after PNG pairs appear together.
  Longer comparisons stack. Local PRs include up to three visual groups, including the optional demo.
  The first example of each rule takes priority in rule order. Order screenshots with the main flow first.
  Additional screenshots remain in the record. Identical pairs and marks for pre-existing problems are omitted.
  On publish CodeCop stores the
  pictures as one commit on a side reference of the pull request's repository (`refs/codecop/shots/<branch>`, not a
  branch and not fetched by a clone) and links them there, so only people who can see the repository can see them;
  the preview says how many it will store. When storing them fails, the text goes without the pictures. Earlier screenshots keep their review-round warning.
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

  Projects sharing testing records link directly to the review. Other projects point to
  `codecop view` on the author's machine, regardless of the author's console sign-in.

  A developer who does not want CodeCop named in the pull request runs `codecop checks --off name_in_pr` once in the
  checkout: the text then names neither CodeCop nor `codecop view`, and the rest of the
  text is unchanged. A short text keeps its link to the review's page. The two hidden marks around the section
  (`<!-- codecop:start -->` and `<!-- codecop:end -->`, not shown on the page) stay, because an update finds the
  section by them.

The full review and lessons stay in the record. Local PRs fold additional fixes, rules, older issues
and assumptions under their counts.

**Reviewer concerns dismissed** appears collapsed for both local and shared reviews. Each row shows one
concern the agent dismissed after a reviewer requested verification, with the agent's short reason.
Multiple points settled by the same finding share one row. Shared reviews link to the findings and evidence.
Minor suggestions, security concerns and dismissals without current proof stay out of this table.

Kept out of the text, still in the record: the fresh agents' points and the author's answers, the places in the
changed code, test counts and commands, proof file names and the reviewers' own reports. Exploit steps are never
printed.

## After publication

When the pull request merges, the learnings and facts it carried become active for the project; when it closes
without merging, they are withdrawn.
