---
description: Totals and module progress table across your active repositories (last 7 days at the same time of day), published as one artifact per repository plus an overview; --verbose for the full report
argument-hint: "[--verbose] [--only owner/repo,...] [--skip owner/repo,...]"
allowed-tools: Bash(python3 *), Bash(python *), Bash(git *), Bash(gh *), Read, Write, Agent, Artifact
---

Produce the build-progress report and publish it as one artifact per repository (each with its own stable URL, so it
can be shared with that repository's partner alone), plus one overview artifact when more than one repository ran.

**Default: the totals and the module progress table.** Each page holds the totals tiles (started, done, still to be
built, pull requests merged, each with its 7-day change), the module table (the bar from 7 days ago above today's
bar, started / done, the 7-day and 1-day change, PRs, frontend / backend / wiring, state) and any warnings, nothing
else. Run steps 1, 6 and 7 and skip steps 2 to 5: no notes are drafted or fact-checked, and no agent is spawned.

**`--verbose` in `$ARGUMENTS`: the full report.** The page follows the build-status layout: a plain-language summary
first, then tiles with the 7-day change, the module table, Moved most / Furthest behind, Biggest untouched gaps /
Near done, "What changed in the last 7 days, in plain terms", Coming next, How to read this. Run every step.

The numbers come from a script. In verbose mode, the plain-terms words come from one agent and are checked by a different agent before
anything is published; never publish bullets that were not checked. Run unattended except where a step says otherwise.

The window is the last 7 days at the same time of day (David S: "build status = last 7 days at the same time of day"),
never Monday to today. The 1-day change is a secondary figure.

## Steps

1. Run the generator (it reads the repository list from `~/.claude/progress-tracker/repos.json`, creating it from the
   plugin default on first use; `PROGRESS_TRACKER_HOME` overrides that directory):

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/progress.py" report $ARGUMENTS
   ```

   Where `python3` is not installed (Windows), use `python` for every script step. It prints a markdown summary, the
   paths of the overview `report.html` and `report.json` (under `~/.claude/progress-tracker/out/<date>/`, with a copy
   in `out/latest/`), and one line per repository:
   `repo-html: <owner/repo> | <artifact title> | <path>`. It needs GitHub read access through `gh` or a `GH_TOKEN` /
   `GITHUB_TOKEN`, and a local checkout of each repository for the frontend / backend / wiring columns (the current
   directory when it is a clone, else a blobless clone under `~/.claude/progress-tracker/repos/`). If a repository
   fails, the others still report; the failure is listed at the end.

   The first run for a repository fetches everything from GitHub and saves it under
   `~/.claude/progress-tracker/cache/`; every later run fetches only what changed since and is much shorter.
   In a Claude project's threads the saved copy is also kept in the project files, so a new thread starts from it. A run
   that fails (a rate limit, a dropped connection) keeps what it did read, so run the same command again. Add
   `--full` only when asked to, after issues were deleted or moved to another repository, or when the numbers look
   wrong: it throws the saved copy away and fetches everything again.

   `$ARGUMENTS` passes `--verbose` through when it was given; without it the script writes pages with the totals and the table, and
   prints only the module table per repository. In verbose mode without notes, each page opens with a short factual
   paragraph generated from the numbers and has no plain-terms section. Steps 2 to 5 add the words.

   **Default (no `--verbose`): go straight to step 6.**

2. **Plan the notes (verbose only).** Yesterday's checked notes are reused; only what is new gets written and checked.

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/progress.py" notes-plan <out dir>/report.json
   ```

   It prints one line per repository and writes `<notes>/<slug>.plan.json`, where `<notes>` is `<out dir>/notes` and
   `<slug>` is the repository lowercased with non-alphanumerics replaced by `-` (`Velocity-Org/ranch-rides` becomes
   `velocity-org-ranch-rides`). The plan holds:
   - `carried`: bullets from the last checked notes whose pull requests are all still in the window, by module;
   - `skipped`: pull requests an earlier run read and chose not to describe;
   - `todo`: pull requests merged in the window that no carried bullet covers;
   - `recheck`: modules that have carried bullets and new pull requests;
   - `intro`, `coming`: the last run's.

   When a repository's line says `nothing new` (no pull request merged and none left the window since the notes
   were checked), the script has already written its checked notes file: skip steps 3 and 4 for that repository.
   When bullets were only dropped and there is no `todo`, step 3 still runs, to rewrite the intro. With no earlier notes everything is `todo`, which is a first run.

3. **Draft the new notes (verbose only; one agent, Sonnet).** For each repository with a `todo`, spawn an agent to write
   `<notes>/<slug>.json`. Give it the plan path, the report.json path (`repos[].merged_prs` lists the pull requests
   merged after `repos[].window_start`, with their modules; defect and CI pull requests are already left out), the
   repository, the local checkout path, and these rules:
   - Copy the `carried` bullets as they are. Write new bullets only for the `todo` pull requests and mark each
     `"new": true`. A `todo` pull request that is documentation, tests or housekeeping only gets no bullet: add it to
     `skipped` (start from the plan's list) so later runs do not read it again.
   - Before describing a pull request, find its commit on the default branch in the local checkout and read the
     diff, not only the title and body. One whose commit is not on the default branch (it merged into a side branch)
     gets no bullet and is not added to `skipped`.
   - Write what a person using the product will notice, in plain words, grouped by module, from the user's side. No
     issue numbers, file names or code names in the text. American spelling; no em dashes; no "I" or "we".
   - Never say something is built, live or released unless a merged PR shows it; never say live unless the deployed
     commit contains it. A rule with no screen says so, and so does a screen with no menu entry. Staff-only behavior
     is labeled staff-only. A setting that is stored but not acted on says so. Something switched off by default, or
     not connected to the outside service it needs, says so.
   - Every bullet carries `evidence`: the PR numbers it rests on.
   - Rewrite `intro` for the whole window (2 to 4 plain sentences on the latest progress) and refresh `coming` from
     the pull requests open now, each with its PR in `evidence`.
   - Shape: `{"intro": "...", "modules": {"<id> <module name>": [{"text": "...", "evidence": ["PR #91"], "new": true}]}, "coming": [{"module": "<id> <name>", "text": "...", "evidence": ["PR #95"]}], "skipped": ["PR #92"]}`

4. **Fact-check what is new (verbose only; a different agent, Opus).** Spawn a fresh agent that did not write the draft. It checks,
   against the merged PRs, their commit messages, their diffs and the default branch as it is now:
   - every sentence of the intro, every `"new": true` bullet and every coming item: merged in the window and on the
     default branch, does no more than the sentence says (screen or only a rule; reachable from a menu or not;
     client-facing or staff-only; stored or acted on; on or off by default; connected or not), not called live unless
     deployed, counts right, style rules met;
   - every carried bullet in a `recheck` module, and any carried sentence anywhere that says something is missing,
     switched off or not connected: is it still true now that newer work has merged? These are checked against the
     code on the default branch, which is quick. Other carried bullets were checked on an earlier run and stay as
     they are.

   It overwrites the notes file with the corrected version, removes the `"new"` marks, adds `"checked": true`, and
   writes `<notes>/<slug>.factcheck.md` listing every sentence it checked as correct / rewritten / removed with the
   reason. Read that report yourself. If it rewrote more than a third of the new sentences, run the check once more
   on those (Sonnet), asking it to confirm the first check's negative statements too, since a wrong "not connected"
   misleads as much as a wrong "works". (The first Wyset page had 17 over-claims at this step; a Homeport draft
   written from titles and bodies alone had half its sentences rewritten.)

5. Re-render with the checked notes (verbose only):

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/progress.py" render <out dir>/report.json --notes-dir <out dir>/notes --verbose
   ```

   A notes file without `"checked": true` is ignored by the renderer. Rendering also saves the checked notes to
   `~/.claude/progress-tracker/out/latest/notes/`, which is what the next run's step 2 carries forward.

6. Publish each `repo-html:` page as its own artifact, using the artifact title printed on that line. Call the
   Artifact tool with `action: "list"` once and, for each page, look for an artifact with exactly that title; when one
   exists, publish to its `url` so the link stays the same day to day (read it first if this session has not
   published it). Otherwise, when an artifact is titled `Build progress` (the name versions before 0.8.6 used) and
   reading it shows it holds only this repository, publish to its `url`, which keeps the old link. Otherwise publish
   a new one with `icon: "chart"` and the description
   `Build progress by module for <owner/repo>, last 7 days`. Never put two repositories on one artifact URL, and never
   reuse the overview artifact for a repository page. When more than one repository ran, also publish the overview
   `report.html` under the title `Build progress`, to an artifact holding more than one repository or a new one. With
   one repository, skip the overview. For a test run, use a new title (for example `<Title> build progress (test)`) so no team's existing page is overwritten.

7. Reply with the markdown summary the script printed followed by one artifact link per repository, then the overview
   link if published, plus (verbose only) one line on anything the fact-check removed. Keep the module order as printed. If the
   script reported a warning or a failed repository, say so in one line each.

## Notes

- Started % = requirements with at least one PR opened or merged / all tracked requirements. Done = merged work that
  is also closed or labeled done. "Still to be built" = no PR names the requirement yet. Both bars use today's
  requirement list, so a bar moves only when the work moves.
- State pill: Done when every requirement is done; Near done at 85% or more done; Early under 30% started; otherwise In progress.
- Frontend / Backend / Wired columns come from the module probes file named in the repository's config entry
  (`config/modules/<name>.json`); a repository without one reports issue and PR progress only.
- `timezone` in `repos.json` (default `America/Los_Angeles`) sets which clock "the same time of day" means.
- To change which repositories are reported, use `/progress-repos` or pass `--only` / `--skip`.
