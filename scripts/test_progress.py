"""Unit tests for progress.py on synthetic data (no network)."""
import datetime as dt
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("PROGRESS_TRACKER_HOME", tempfile.mkdtemp(prefix="pt-test-"))
os.environ["PROGRESS_TRACKER_SHARED"] = ""  # never the real shared copy
import progress  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 12, 12, 0, tzinfo=UTC)
PAT = re.compile(r"^m(\d{2})$")


def ts(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def issue(n, labels, created, closed=None):
    return {"number": n, "labels": [{"name": l} for l in labels], "created_at": ts(created),
            "state": "closed" if closed else "open", "closed_at": ts(closed) if closed else None}


page_chip = progress.page.chip
WINDOW = {"days": 7, "tz": "America/Los_Angeles", "start": "2026-10-05T19:00:00Z", "end": "2026-10-12T19:00:00Z"}


def listing(path, issues, prs):
    """What GitHub's issue and pull request lists answer (one page), or None for any other path."""
    items = issues if "/issues?" in path else prs if "/pulls?" in path else None
    if items is None:
        return None
    since = re.search(r"since=([^&]+)", path)
    items = [dict({"created_at": ts(NOW)}, **i) for i in items]
    items = [dict(i, updated_at=i.get("updated_at") or i["created_at"]) for i in items]
    items = [i for i in items if not since or i["updated_at"] >= since.group(1)]
    by = "updated_at" if "sort=updated" in path else "created_at"
    size = int(re.search(r"per_page=(\d+)", path).group(1))
    at = (int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1]) - 1) * size
    return sorted(items, key=lambda i: (i[by], i["number"]), reverse="direction=desc" in path)[at:at + size]


class IssueCounts(unittest.TestCase):
    def test_done_counts_closed_and_merged_references_as_of_cutoff(self):
        issues = [
            issue(1, ["agent:build", "m05"], NOW - dt.timedelta(days=10), closed=NOW - dt.timedelta(days=2)),
            issue(2, ["agent:build", "m05"], NOW - dt.timedelta(days=10)),            # merged PR references it
            issue(3, ["agent:build", "m05"], NOW - dt.timedelta(hours=3)),            # created after the day cutoff
            issue(4, ["agent:build"], NOW - dt.timedelta(days=10)),                   # foundation (no module label)
            issue(5, ["question"], NOW - dt.timedelta(days=10)),                      # not tracked
        ]
        merged_for = {2: NOW - dt.timedelta(hours=20)}
        res = progress.ModuleResolver({"trackedIssueLabels": ["agent:build"]}, issues, "o/r")
        now = progress.issue_counts(issues, NOW, res, merged_for)
        self.assertEqual(now["M05"], {"total": 3, "closed": 1, "done": 2, "started": 2})
        self.assertEqual(now[progress.FOUNDATION], {"total": 1, "closed": 0, "done": 0, "started": 0})
        day = progress.issue_counts(issues, NOW - progress.DAY, res, merged_for)
        self.assertEqual(day["M05"], {"total": 2, "closed": 1, "done": 1, "started": 1})  # issue 3 not yet filed, PR not yet merged
        week = progress.issue_counts(issues, NOW - progress.WEEK, res, merged_for)
        self.assertEqual(week["M05"], {"total": 2, "closed": 0, "done": 0, "started": 0})

    def test_not_planned_and_duplicate_closures_leave_the_base(self):
        issues = [issue(1, ["m05"], NOW - dt.timedelta(days=5), closed=NOW - dt.timedelta(days=1)),
                  {**issue(2, ["m05"], NOW - dt.timedelta(days=5), closed=NOW - dt.timedelta(days=1)), "state_reason": "not_planned"},
                  {**issue(3, ["m05"], NOW - dt.timedelta(days=5), closed=NOW - dt.timedelta(days=1)), "state_reason": "duplicate"},
                  {**issue(4, ["m05"], NOW - dt.timedelta(days=5), closed=NOW - dt.timedelta(days=1)), "state_reason": "completed"}]
        c = progress.issue_counts(issues, NOW, progress.ModuleResolver({}, issues, "o/r"))
        self.assertEqual(c["M05"], {"total": 2, "closed": 2, "done": 2, "started": 2})

    def test_multi_module_issue_counts_for_each(self):
        issues = [issue(1, ["m05", "m07"], NOW - dt.timedelta(days=1), closed=NOW - dt.timedelta(hours=1))]
        c = progress.issue_counts(issues, NOW, progress.ModuleResolver({}, issues, "o/r"))
        self.assertEqual(c["M05"]["done"], 1)
        self.assertEqual(c["M07"]["done"], 1)


class AttributePr(unittest.TestCase):
    def test_attribution_order(self):
        issues = [issue(120, ["m09"], NOW - dt.timedelta(days=3))]
        res = progress.ModuleResolver({}, issues, "o/r")
        d2m = {"orders": "M05", "payments": "M05"}
        self.assertEqual(progress.attribute_pr({"labels": [{"name": "m02"}], "title": "x"}, res, d2m), ["M02"])
        self.assertEqual(progress.attribute_pr({"labels": [], "title": "feat: M13 forms builder"}, res, d2m), ["M13"])
        self.assertEqual(progress.attribute_pr({"labels": [], "title": "fix: thing (#120)"}, res, d2m), ["M09"])
        self.assertEqual(progress.attribute_pr({"labels": [], "title": "feat(orders,payments): totals"}, res, d2m), ["M05"])
        self.assertEqual(progress.attribute_pr({"labels": [], "title": "chore: bump deps"}, res, d2m), [])


class Resolvers(unittest.TestCase):
    def test_label_source_with_custom_id_format(self):
        issues = [issue(1, ["module:9.12"], NOW - dt.timedelta(days=3)), issue(2, ["module:9.5", "epic"], NOW - dt.timedelta(days=3))]
        res = progress.ModuleResolver({"moduleLabelPattern": r"^module:9\.(\d+)$", "moduleIdFormat": "9.{n}",
                                       "moduleMentionPattern": r"\b(?:ESS-)?9\.(\d{1,2})\b", "excludeIssueLabels": ["epic"]},
                                      issues, "o/r")
        self.assertEqual(res.of_issue(issues[0]), ["9.12"])
        self.assertFalse(res.is_tracked(issues[1]))
        self.assertEqual(res.from_text("ESS-9.7.3 pricing and 9.40 attribution"), ["9.7", "9.40"])

    def test_epic_source_links_both_directions(self):
        epic_a = {**issue(10, ["epic"], NOW - dt.timedelta(days=9)), "title": "[E03] Tasks and inbox", "body": "Stories:\n- [ ] S30 -- #31\n"}
        epic_b = {**issue(11, ["epic"], NOW - dt.timedelta(days=9)), "title": "Epic D — Organize flow", "body": "### Child issues\n- [ ] #41\n"}
        epic_c = {**issue(12, ["epic"], NOW - dt.timedelta(days=9)), "title": "EPIC — Licence service", "body": ""}
        s31 = {**issue(31, ["story"], NOW - dt.timedelta(days=8)), "body": "Epic: Tasks (o/r#10). Story S30."}
        s32 = {**issue(32, ["story"], NOW - dt.timedelta(days=8)), "body": "Epic: Tasks (o/r#10)."}  # cites the epic; epic does not list it
        i41 = {**issue(41, [], NOW - dt.timedelta(days=8)), "body": "TH-230 folder picker"}
        loose = {**issue(50, ["story"], NOW - dt.timedelta(days=8)), "body": "no epic"}
        issues = [epic_a, epic_b, epic_c, s31, s32, i41, loose]
        res = progress.ModuleResolver({"moduleSource": "epics", "epicIdPattern": r"^(?:\[E|Epic )([A-Z0-9]+)\]?", "moduleIdFormat": "E{n:02d}",
                                       "trackedIssueLabels": []}, issues, "o/r")
        self.assertEqual(res.names, {"E03": "Tasks and inbox", "D": "Organize flow", "#12": "EPIC — Licence service"})
        self.assertEqual(res.of_issue(s31), ["E03"])
        self.assertEqual(res.of_issue(s32), ["E03"])
        self.assertEqual(res.of_issue(i41), ["D"])
        self.assertEqual(res.of_issue(loose), [])
        self.assertFalse(res.is_tracked(epic_a))  # epics are modules, not work items
        counts = progress.issue_counts(issues, NOW, res)
        self.assertEqual(counts["E03"]["total"], 2)
        self.assertEqual(counts[progress.FOUNDATION]["total"], 1)

    def test_sort_key_is_numeric_and_stable(self):
        ids = ["9.10", "Epic E", "M05", "9.2", "#84", "M00", "E07", "Epic D", "9.1"]
        self.assertEqual(sorted(ids, key=progress.sort_key), ["M00", "M05", "E07", "9.1", "9.2", "9.10", "Epic D", "Epic E", "#84"])


class IssueRefs(unittest.TestCase):
    def test_keyword_rule_takes_lists_and_ignores_context_citations(self):
        body = ("Ref #107  The first M15 slice. #106 (functional) and #110 (security) were read for context.\n"
                "Fourteen requirement ids, each on an open Essentials issue (#193, #196, #209) and named.\n"
                "Issues #346, #347 and #348; Closes #12,#13. See #544 for the lost PRs.")
        self.assertEqual(progress.issue_refs("fix: thing (#120)", body),
                         {120, 107, 193, 196, 209, 346, 347, 348, 12, 13})
        self.assertIn(110, progress.issue_refs("x", body, "any"))
        self.assertEqual(progress.issue_refs("Ref #16", "", "keyword"), {16})

class CodeColumns(unittest.TestCase):
    def test_week_snapshot_carries_current_hook_usage(self):
        """A hook wired long ago must not read as improved this week (reviewer finding F1)."""
        class FakeTree:
            files = ["packages/api-client/src/hooks/orders.ts", "apps/admin/src/routes/orders/index.tsx"]
            def exists(self, path): return any(f == path or f.startswith(path.rstrip("/") + "/") for f in self.files)
            def glob_prefix(self, d, p): return [f for f in self.files if f.startswith(d.rstrip("/") + "/" + p)]
            def first_added(self, path): return NOW - dt.timedelta(days=60)
            def grep_files(self, pattern, pathspec): return ["apps/admin/src/routes/orders/index.tsx"]
            def read(self, path): return "export function useOrderList() {}"
        probes = {"paths": {"backendDomains": "services/middleware/src/domains", "frontendRoutes": "apps/{app}/src/routes",
                            "frontendSrc": "apps/{app}/src", "hooks": "packages/api-client/src/hooks"}}
        mod = {"id": "M05", "name": "Orders", "backend": [], "frontend": [["admin", "orders"]], "hooks": ["orders"]}
        used_now = {}
        now = progress.code_status(FakeTree(), probes, mod, None, used_now)
        week = progress.code_status(FakeTree(), probes, mod, NOW - progress.WEEK, used_now)
        self.assertEqual(now["connection"]["state"], "done")
        self.assertEqual(week["connection"]["state"], "done")
        self.assertNotIn("▲", page_chip(now["connection"], week["connection"]))



class Formatting(unittest.TestCase):
    def test_pct_and_deltas(self):
        self.assertIsNone(progress.pct(0, 0))
        self.assertEqual(progress.pct(1, 3), 33.3)
        self.assertEqual(progress.fmt_delta(2.5), "+2.5 pt")
        self.assertEqual(progress.fmt_delta(-0.3, ""), "-0.3")
        self.assertEqual(progress.fmt_delta(0.0), "0 pt")
        self.assertEqual(progress.fmt_delta(None), "–")

    def test_render_keeps_module_order_and_escapes(self):
        rows = [{"id": "M00", "name": "Foundation", "issues": {"total": 2, "closed": 1, "done": 1, "started": 1, "open": 1}, "pct": 50.0,
                 "delta_day": 0.0, "delta_week": 10.0, "closed_day": 0, "closed_week": 1, "prs_merged_day": 0,
                 "prs_merged_week": 2, "prs_open": 1},
                {"id": "M05", "name": "Orders <b>", "issues": {"total": 4, "closed": 0, "done": 2, "started": 3, "open": 2}, "pct": 50.0,
                 "delta_day": 25.0, "delta_week": 50.0, "closed_day": 1, "closed_week": 2, "prs_merged_day": 1,
                 "prs_merged_week": 3, "prs_open": 0,
                 "code": {"frontend": {"ratio": 0.5, "state": "partial", "detail": ["admin/orders (2)"]},
                          "backend": {"ratio": 1.0, "state": "done", "detail": ["orders: routes"]},
                          "connection": {"ratio": 0.0, "state": "none", "detail": ["orders: no hook"]}},
                 "code_week": {"frontend": {"ratio": 0.0, "state": "none", "detail": []},
                               "backend": {"ratio": 1.0, "state": "done", "detail": []},
                               "connection": {"ratio": 0.0, "state": "none", "detail": []}}}]
        summary = {"issues_total": 6, "issues_started": 4, "issues_done": 3, "done_pct": 50.0, "issues_closed": 3, "issues_closed_strict": 1, "pct": 50.0, "delta_day": 12.5,
                   "delta_week": 30.0, "closed_day": 1, "closed_week": 3, "closed_prev_week": 0, "prs_merged_day": 1,
                   "prs_merged_week": 5, "prs_merged_prev_week": 2, "prs_open": 1, "prs_per_day_week": 0.71,
                   "pct_points_per_pr_week": 6.0, "issues_per_pr_week": 0.6}
        report = {"date": "2026-10-12", "generated_at": "2026-10-12T12:00:00Z", "failures": [],
                  "repos": [{"repo": "o/r", "title": "R", "generated_at": "x", "has_code_columns": True, "warnings": ["w1"],
                             "summary": summary, "modules": rows}]}
        rows[1]["id"] = "M05<i>"
        report["window"] = WINDOW
        rows[0]["week"] = {"started": 0, "done": 0, "total": 2}
        rows[1]["week"] = {"started": 1, "done": 0, "total": 4}
        html_out = progress.page.render_html(report)
        self.assertLess(html_out.index("M00"), html_out.index("M05"))
        self.assertIn("Orders &lt;b&gt;", html_out)
        self.assertIn("M05&lt;i&gt;", html_out)
        self.assertNotIn("M05<i>", html_out)
        rows[1]["id"] = "M05"
        self.assertIn("\u25b2", html_out)  # frontend improved over the week
        self.assertIn("w1", html_out)
        md = progress.render_markdown(report)
        self.assertIn("| M05 Orders <b> | 50.0% | +25.0 | +50.0 | 3/4 | 2/4 | 0 | 3 | ◐ | ✓ | ✗ |", md)
        self.assertNotIn("Overall:", md)  # default: the module table only
        self.assertIn("Overall:", progress.render_markdown(report, verbose=True))


class ReposConfig(unittest.TestCase):
    def test_add_toggle_remove(self):
        home = Path(tempfile.mkdtemp(prefix="pt-cfg-"))
        progress.HOME, progress.CONFIG_PATH = home, home / "repos.json"
        progress.main(["repos", "add", "acme/widgets", "--title", "Widgets"])
        cfg = progress.load_config()
        self.assertTrue(progress.find_repo(cfg, "acme/widgets")["enabled"])
        progress.main(["repos", "disable", "acme/widgets"])
        self.assertFalse(progress.find_repo(progress.load_config(), "acme/widgets")["enabled"])
        progress.main(["repos", "remove", "acme/widgets"])
        self.assertIsNone(progress.find_repo(progress.load_config(), "acme/widgets"))
        self.assertEqual(progress.main(["repos", "enable", "not/there"]), 1)
        self.assertEqual(progress.main(["repos", "add", "bad name"]), 2)

    def test_default_settings_reach_an_existing_install_without_overwriting(self):
        home = Path(tempfile.mkdtemp(prefix="pt-cfg-"))
        default = home / "default.json"
        default.write_text('{"repos": [{"repo": "acme/widgets", "title": "Default", "foundationForUnlinkedPrs": true}]}',
                           encoding="utf-8")
        (home / "repos.json").write_text('{"repos": [{"repo": "Acme/Widgets", "title": "Mine", "enabled": false}]}',
                                         encoding="utf-8")
        progress.HOME, progress.CONFIG_PATH, saved = home, home / "repos.json", progress.DEFAULT_CONFIG
        progress.DEFAULT_CONFIG = default
        try:
            r = progress.find_repo(progress.load_config(), "acme/widgets")
        finally:
            progress.DEFAULT_CONFIG = saved
        self.assertTrue(r["foundationForUnlinkedPrs"])
        self.assertEqual((r["title"], r["enabled"]), ("Mine", False))

    def test_every_install_counts_the_labels_the_default_always_tracks(self):
        home = Path(tempfile.mkdtemp(prefix="pt-cfg-"))
        issues = [{"number": n, "title": "T", "body": "", "state": "open", "labels": [{"name": x} for x in ls]}
                  for n, ls in ((1, ["agent:build"]), (2, ["imported-feature"]), (3, ["other"]), (4, ["imported-feature", "ci"]))]
        saved = progress.HOME, progress.CONFIG_PATH
        progress.HOME, progress.CONFIG_PATH = home, home / "repos.json"
        try:
            counts = []
            for old in (None, ["agent:build"], ["agent:build", "imported-feature"]):  # new install, older install, edited by hand
                if old is None:
                    progress.CONFIG_PATH.unlink(missing_ok=True)
                else:
                    progress.save_config({"repos": [{"repo": "HPortHealth/app", "trackedIssueLabels": old,
                                                     "alwaysTrackedIssueLabels": ["renamed-since"]}]})
                entry = progress.find_repo(progress.load_config(), "HPortHealth/app")
                res = progress.ModuleResolver(entry, issues, "HPortHealth/app")
                counts.append([i["number"] for i in issues if res.is_tracked(i)])
        finally:
            progress.HOME, progress.CONFIG_PATH = saved
        self.assertEqual(counts, [[1, 2]] * 3)

    def test_open_partner_work_is_left_out_until_it_is_done(self):
        res = progress.ModuleResolver({"trackedIssueLabels": ["agent:build"]}, [], "o/r")
        mk = lambda state, *ls: {"number": 1, "state": state, "labels": [{"name": x} for x in ("agent:build", *ls)]}  # noqa: E731
        self.assertFalse(res.is_tracked(mk("open", "waiting-on-partner")))
        self.assertTrue(res.is_tracked(mk("open", "waiting-on-partner", "done")))
        self.assertTrue(res.is_tracked(mk("closed", "waiting-on-partner")))
        self.assertTrue(res.is_tracked(mk("open")))

    def test_partner_work_is_listed_and_its_pull_requests_still_count(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        issue = lambda n, *l: {"number": n, "title": f"T{n}", "body": "", "state": "open", "state_reason": None,  # noqa: E731
                               "labels": lab("agent:build", "m01", *l), "created_at": "2026-09-01T00:00:00Z",
                               "closed_at": None, "updated_at": "2026-10-10T00:00:00Z"}
        wait = "waiting-on-partner"
        issues = [issue(1), issue(2, wait, "bug"), issue(3, wait, "epic"), issue(4, wait, "main-red"), issue(5, wait)]
        pr = lambda n, t: {"number": n, "state": "open", "merged_at": None, "created_at": "2026-10-10T00:00:00Z",  # noqa: E731
                           "title": t, "body": "", "labels": []}
        prs = [pr(20, "feat: x (#5)"), pr(21, "feat: y (#5, #2)")]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                return prs if "/pulls" in path else [] if "/commits" in path or "/events" in path else (
                    [{"name": "m01", "description": "M01 Identity"}] if "/labels" in path else issues)

        entry = {"repo": "o/r", "trackedIssueLabels": ["agent:build"], "excludeIssueLabels": ["epic"],
                 "manageLabels": False, "foundationForUnlinkedPrs": True}
        r = progress.analyze_repo(entry, Fake(), NOW, False)
        self.assertEqual(r["summary"]["issues_total"], 1)
        self.assertEqual([w for w in r["warnings"] if "outside partner" in w],
                         ["1 open requirement(s) that rely on an outside partner are not counted: #5"])
        self.assertEqual({m["id"]: m["prs_open"] for m in r["modules"]}["M01"], 2)


class RepoPages(unittest.TestCase):
    def test_each_repository_gets_a_page_titled_after_it(self):
        self.assertEqual(progress.repo_page_title({"title": "Homeport Health platform"}), "Homeport Health platform build progress")
        report = {"date": "2026-10-12", "generated_at": "2026-10-12T12:00:00Z", "failures": [], "repos": [],
                  "window": {"days": 7, "tz": "UTC", "start": "2026-10-05T12:00:00Z", "end": "2026-10-12T12:00:00Z"}}
        html_page = progress.page.render_html(report, "R & D build progress")
        self.assertIn("<title>R &amp; D build progress</title>", html_page)
        self.assertIn("<title>Build progress</title>", progress.page.render_html(report))


class AssignModulesTest(unittest.TestCase):
    def test_infers_from_text_pr_and_files_and_lists_the_rest(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        mk = lambda n, l, title="": {"number": n, "title": title or f"T{n}", "body": "", "state": "open", "labels": lab(*l),  # noqa: E731
                                     "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-10T00:00:00Z"}
        issues = [mk(1, ["m01", "story"]), mk(2, ["m02", "story"]), mk(3, ["story"], "Adds M02 export"), mk(4, ["story"]),
                  mk(5, ["story"]), mk(6, ["story"])]
        pr = lambda n, t, l=(): {"number": n, "state": "closed", "merged_at": "2026-10-12T00:00:00Z", "title": t, "body": "", "labels": lab(*l)}  # noqa: E731
        prs = [pr(20, "Ship #4", ["m01"]), pr(21, "Ship #5")]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else [{"filename": "apps/api/src/billing/x.ts"}] if "/files" in path else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                return prs if "/pulls" in path else [] if "/commits" in path else lab("m01", "m02") if "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "labels", "moduleLabelPattern": r"^m(\d{2})$", "moduleIdFormat": "M{n:02d}",
                 "trackedIssueLabels": ["story"], "qaLabels": [], "doneLabels": []}
        old = progress.load_probes
        progress.load_probes = lambda name: {"modules": [{"id": "M01", "name": "Core", "backend": ["apps/api/src/core"]},
                                                         {"id": "M02", "name": "Billing", "backend": ["apps/api/src/billing"]}], "paths": {}}
        try:
            r = progress.analyze_repo(entry, Fake(), NOW, False)
        finally:
            progress.load_probes = old
        totals = {m["id"]: m["issues"]["total"] for m in r["modules"]}
        self.assertEqual(totals, {"M00": 1, "M01": 2, "M02": 3})
        self.assertTrue(any("#6" in w and "no module" in w for w in r["warnings"]))


class DoneDateTest(unittest.TestCase):
    def test_a_late_done_label_does_not_make_old_work_finish_today(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        issue = lambda n, l: {"number": n, "title": f"T{n}", "body": "", "state": "open", "labels": lab(*l),  # noqa: E731
                              "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-18T00:00:00Z"}
        epic = issue(1, ["epic"]); epic["title"] = "[E01] Core"; epic["body"] = "#2"
        issues = [epic, issue(2, ["story", "done"])]
        prs = [{"number": 9, "state": "closed", "merged_at": "2026-10-01T00:00:00Z", "created_at": "2026-09-30T00:00:00Z",
                "title": "Story #2", "body": "", "labels": []}]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                if path.endswith("/events"):  # the label went on long after the merge
                    return [{"event": "labeled", "created_at": "2026-10-18T00:00:00Z", "label": {"name": "done"}}]
                return prs if "/pulls" in path else [] if "/commits" in path else lab("done") if "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "epics", "epicLabel": "epic", "epicIdPattern": r"^\[E(\d+)\]",
                 "moduleIdFormat": "E{n:02d}", "trackedIssueLabels": ["story"], "manageLabels": False}
        r = progress.analyze_repo(entry, Fake(), NOW, False)
        self.assertEqual(r["summary"]["issues_done"], 1)
        self.assertEqual(r["summary"]["delta_week"], 0.0)  # done a fortnight ago on the merge date, not this week

    def test_closing_today_counts_as_done_today_by_close_date(self):
        closed_at = (NOW - progress.DAY / 2).strftime("%Y-%m-%dT%H:%M:%SZ")
        issue = lambda n, state, closed: {"number": n, "title": f"T{n}", "body": "", "state": state, "state_reason": None,  # noqa: E731
                                          "labels": [{"name": "story"}], "created_at": "2026-09-01T00:00:00Z",
                                          "closed_at": closed, "updated_at": "2026-10-18T00:00:00Z"}
        issues = [issue(2, "closed", closed_at), issue(3, "closed", "2026-10-02T00:00:00Z"), issue(4, "open", None)]
        prs = [{"number": 9, "state": "closed", "merged_at": "2026-10-01T00:00:00Z", "created_at": "2026-09-30T00:00:00Z",
                "title": "Story #2", "body": "", "labels": []},
               {"number": 10, "state": "closed", "merged_at": "2026-10-01T00:00:00Z", "created_at": "2026-09-30T00:00:00Z",
                "title": "Story #3", "body": "", "labels": []}]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                return prs if "/pulls" in path else [] if "/commits" in path or "/events" in path or "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "labels", "moduleLabelPattern": r"^(?!)(\d+)$", "moduleIdFormat": "M{n:02d}",
                 "trackedIssueLabels": ["story"], "manageLabels": False}
        s = progress.analyze_repo(entry, Fake(), NOW, False)["summary"]
        self.assertEqual(s["delta_day"], 0.0)  # started weeks ago: the started meter does not move
        self.assertEqual(s["done_day"], 1)  # but #2 was closed today, so it is done today by close date
        self.assertEqual(s["done_delta_day"], 33.4)  # 66.7 - 33.3, each rounded first like the other deltas


class PathRulesTest(unittest.TestCase):
    PROBES = {"modules": [
        {"id": "M01", "name": "Files", "match": ["app/core/src/organize/*", "app/ui/src/screens/pff-*"], "keywords": ["organize"]},
        {"id": "M02", "name": "Buying", "match": ["app/ui/src/screens/gift-*", "backend/src/modules/commerce/*", "backend/*"], "keywords": ["checkout"]}]}

    def test_longest_literal_glob_wins_and_a_pr_goes_where_most_files_are(self):
        r = progress.PathRules(self.PROBES)
        self.assertEqual(r.for_path("backend/src/modules/commerce/x.ts"), "M02")
        self.assertEqual(r.for_path("app/ui/src/screens/pff-results/a.tsx"), "M01")
        self.assertIsNone(r.for_path("docs/readme.md"))
        self.assertEqual(r.for_files(["app/core/src/organize/a.ts", "app/core/src/organize/b.ts", "backend/x.ts"]), "M01")
        self.assertIsNone(r.for_files(["app/core/src/organize/a.ts", "backend/x.ts"]))  # a tie places nothing

    def test_screen_names_and_keywords_place_an_issue_by_its_text(self):
        r = progress.PathRules(self.PROBES)
        self.assertEqual(r.for_text("gift-redeem: redemption fills the cart"), "M02")
        self.assertEqual(r.for_text("Wire the checkout to organize"), None)  # one keyword each: no winner
        self.assertEqual(r.for_text("Production organize flow"), "M01")


class InferLinksTest(unittest.TestCase):
    def test_links_by_leading_requirement_id_then_by_topic_and_never_to_an_epic(self):
        issue = lambda n, title, body="", labels=(): {"number": n, "title": title, "body": body, "labels": [{"name": x} for x in labels]}  # noqa: E731
        issues = [issue(1, "TH-230 — Production organize: folder picker"), issue(2, "Cloud sync of the journal across devices", "journal sync across devices over the cloud"),
                  issue(3, "EPIC — Cloud sync", "journal sync cloud devices epic", ["epic"]), issue(4, "Billing page lists invoices", "invoices billing")]
        pr = lambda n, title, body="": {"number": n, "title": title, "body": body}  # noqa: E731
        links = progress.infer_pr_links([pr(10, "Folder picker", "implements TH-230 on mac"), pr(11, "The journal now syncs across devices through the cloud"),
                                         pr(12, "Rename a variable")], issues)
        self.assertEqual(links[10][0::2], (1, "id"))
        self.assertEqual((links[11][0], links[11][2]), (2, "topic"))
        self.assertNotIn(12, links)
        self.assertNotEqual(links[11][0], 3)


class FoundationForUnlinkedPrsTest(unittest.TestCase):
    def test_prs_naming_no_tracked_issue_count_under_m00_merged_and_open(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        issues = [{"number": 1, "title": "T1", "body": "", "state": "open", "labels": lab("m01", "story"),
                   "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-10T00:00:00Z"}]
        pr = lambda n, t, state="closed": {"number": n, "state": state, "title": t, "body": "", "labels": lab("m01"),  # noqa: E731
                                           "created_at": "2026-10-11T00:00:00Z", "merged_at": "2026-10-12T00:00:00Z" if state == "closed" else None}
        prs = [pr(20, "Story #1"), pr(21, "Tidy the build"), pr(22, "Rename things", "open")]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else [] if "/files" in path else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                return prs if "/pulls" in path else [] if "/commits" in path else lab("m01") if "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "labels", "moduleLabelPattern": r"^m(\d{2})$", "moduleIdFormat": "M{n:02d}",
                 "trackedIssueLabels": ["story"], "qaLabels": [], "doneLabels": []}
        rows = lambda r: {m["id"]: (m["prs_merged_day"], m["prs_open"]) for m in r["modules"]}  # noqa: E731
        self.assertEqual(rows(progress.analyze_repo(dict(entry), Fake(), NOW, False)), {"M01": (2, 1)})
        r = progress.analyze_repo(dict(entry, foundationForUnlinkedPrs=True), Fake(), NOW, False)
        self.assertEqual(rows(r), {"M00": (1, 1), "M01": (1, 0)})
        self.assertFalse(any("name no tracked issue" in w for w in r["warnings"]))  # handled: M00 holds them, no warning

    def test_unattributed_is_expected_keeps_placement_and_drops_the_warning(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        issues = [{"number": 1, "title": "T1", "body": "", "state": "open", "labels": lab("m01", "story"),
                   "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-10T00:00:00Z"},
                  {"number": 2, "title": "T2", "body": "", "state": "open", "labels": lab("story"),
                   "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-10T00:00:00Z"}]
        prs = [{"number": 21, "state": "closed", "title": "Tidy the build", "body": "", "labels": lab("m01"),
                "created_at": "2026-10-11T00:00:00Z", "merged_at": "2026-10-12T00:00:00Z"}]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else [] if "/files" in path else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                named = [{"name": "m01", "description": "M01 Orders"}]  # a named module, so only the unattributed warnings are in play
                return prs if "/pulls" in path else [] if "/commits" in path else named if "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "labels", "moduleLabelPattern": r"^m(\d{2})$", "moduleIdFormat": "M{n:02d}",
                 "trackedIssueLabels": ["story"], "qaLabels": [], "doneLabels": []}
        loud = progress.analyze_repo(dict(entry), Fake(), NOW, False)
        self.assertTrue(any("name no tracked issue" in w for w in loud["warnings"]))
        self.assertTrue(any("no module" in w for w in loud["warnings"]))
        r = progress.analyze_repo(dict(entry, unattributedIsExpected=True), Fake(), NOW, False)
        self.assertEqual({m["id"]: m["prs_merged_day"] for m in r["modules"]}, {"M00": 0, "M01": 1})  # the PR stays in its module
        self.assertEqual(r["warnings"], [])


class IssueAliasesTest(unittest.TestCase):
    def test_item_mentions_name_item_issues_and_closed_issues_count_as_done(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        iss = lambda n, t, state="open": {"number": n, "title": t, "body": "", "state": state, "labels": lab("story"),  # noqa: E731
                                          "created_at": "2026-09-01T00:00:00Z", "updated_at": "2026-10-10T00:00:00Z",
                                          "closed_at": "2026-09-20T00:00:00Z" if state == "closed" else None, "state_reason": None}
        issues = [iss(100, "AT-24: Write the guard"), iss(101, "AT-25: Doorways"), iss(102, "AT-26: Handles"),
                  iss(7, "Old requirement nobody named", "closed")]
        pr = lambda n, t, body="": {"number": n, "state": "closed", "title": t, "body": body, "labels": [],  # noqa: E731
                                    "created_at": "2026-10-11T00:00:00Z", "merged_at": "2026-10-12T00:00:00Z"}
        prs = [pr(20, "The guard (AT-24)"), pr(21, "Doorways", "agent-team step 1, AT-25 to AT-26"), pr(22, "Worklist item 24, not AT-3")]

        class Fake:
            gh = None
            def get(self, path):
                found = listing(path, issues, prs)
                return found if found is not None else [] if "/files" in path else {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                return prs if "/pulls" in path else [] if "/commits" in path or "/labels" in path else issues

        entry = {"repo": "o/r", "moduleSource": "labels", "moduleLabelPattern": r"^(?!)(\d+)$", "moduleIdFormat": "M{n:02d}",
                 "trackedIssueLabels": ["story"], "qaLabels": [], "doneLabels": [], "unattributedIsExpected": True}
        plain = progress.analyze_repo(dict(entry, closedCountsAsDone=False), Fake(), NOW, False)["summary"]
        self.assertEqual((plain["issues_started"], plain["issues_done"]), (0, 0))
        on = dict(entry, closedCountsAsDone=True,
                  issueAliases={"mention": r"\bAT-(\d+)(?:\s*(?:-|to)\s*(?:AT-)?(\d+))?", "title": r"^AT-(\d+)\b"})
        r = progress.analyze_repo(on, Fake(), NOW, False)
        self.assertEqual((r["summary"]["issues_started"], r["summary"]["issues_done"]), (4, 1))  # 24, 25, 26 started; #7 done
        self.assertTrue(r["closed_counts_as_done"])


class OpsLabelsTest(unittest.TestCase):
    def test_ci_and_ops_tickets_are_never_requirements(self):
        r = progress.ModuleResolver({"moduleSource": "labels"}, [], "o/r")
        for l in ("main-red", "steward", "fast-builder"):
            self.assertFalse(r.is_tracked({"number": 1, "labels": [{"name": l}]}))
        self.assertTrue(r.is_tracked({"number": 2, "labels": []}))


class BackdateAndBacklinkTest(unittest.TestCase):
    def test_planned_moves_created_back_and_built_by_names_the_issue(self):
        issues = [{"number": 9, "created_at": "2026-11-05T00:00:00Z", "body": "x\nPlanned: 2026-09-22\nBuilt by: #911, #914 and #3\n"},
                  {"number": 8, "created_at": "2026-09-01T00:00:00Z", "body": "Planned: 2026-10-01"}]
        prs = [{"number": 911, "body": "the guard"}, {"number": 914, "body": None}, {"number": 5, "body": "other"}]
        progress.backdate_and_backlink(issues, prs)
        self.assertEqual(issues[0]["created_at"], "2026-09-22T00:00:00Z")
        self.assertEqual(issues[1]["created_at"], "2026-09-01T00:00:00Z")  # never moved later
        self.assertEqual([progress.issue_refs("", p["body"] or "") for p in prs], [{9}, {9}, set()])


class WindowTest(unittest.TestCase):
    def test_seven_days_same_time_of_day(self):
        now = dt.datetime(2026, 10, 15, 18, 45, tzinfo=UTC)  # Thursday 11:45 PDT
        start = progress.window_start(now)
        self.assertEqual(start, dt.datetime(2026, 10, 8, 18, 45, tzinfo=UTC))
        self.assertEqual(now - start, dt.timedelta(days=7))

    def test_window_keeps_clock_time_across_dst_change(self):
        now = dt.datetime(2026, 11, 2, 19, 0, tzinfo=UTC)  # Mon 11:00 PST, after the 1 Nov change
        start = progress.window_start(now)
        local = start.astimezone(progress.ZoneInfo("America/Los_Angeles"))
        self.assertEqual((local.month, local.day, local.hour), (10, 26, 11))  # 11:00 PDT, not Monday-to-today

    def test_two_windows_do_not_overlap(self):
        now = dt.datetime(2026, 10, 15, 18, 45, tzinfo=UTC)
        w1 = progress.window_start(now)
        self.assertEqual(progress.window_start(w1), dt.datetime(2026, 10, 1, 18, 45, tzinfo=UTC))


def mod(i, n, started, done, w_started, w_done, name=None):
    return {"id": i, "name": name or f"Mod {i}", "issues": {"total": n, "closed": done, "done": done, "started": started, "open": n - done},
            "week": {"started": w_started, "done": w_done, "total": n}, "pct": 0, "delta_day": 1.0, "delta_week": 2.0, "prs_merged_week": 2}


def report_for(mods, has_code=False):
    summary = {"pct": 50.0, "done_pct": 25.0, "delta_day": 1.0, "delta_week": 2.0, "done_delta_day": 0.0, "prs_merged_week": 7,
               "prs_merged_prev_week": 4, "prs_merged_day": 1, "prs_open": 0, "prs_per_day_week": 1.0, "pct_points_per_pr_week": 0.5}
    return {"date": "2026-10-12", "generated_at": "2026-10-12T19:00:00Z", "window": WINDOW, "failures": [],
            "repos": [{"repo": "o/r", "title": "Ranch Rides", "has_code_columns": has_code, "warnings": [], "summary": summary, "modules": mods}]}


class LayoutTest(unittest.TestCase):
    MODS = [mod("9.1", 10, 9, 9, 5, 4, "Accounts"), mod("9.2", 10, 4, 1, 2, 0, "Orders"), mod("9.3", 10, 0, 0, 0, 0, "Reports")]

    def page(self, notes=None, verbose=True):
        return progress.page.render_html(report_for(self.MODS), "Ranch Rides build progress", notes, verbose)

    def test_sections_in_order(self):
        h = self.page(verbose=True)
        marks = ["class=\"kpis\"", "Module by module", "Moved most since", "Furthest behind", "Biggest untouched gaps", "<h2>Near done", "How to read this"]
        pos = [h.index(m) for m in marks]
        self.assertEqual(pos, sorted(pos))
        self.assertLess(h.index("context"), h.index("class=\"kpis\""))  # plain-language paragraph before the tiles

    def test_warnings_between_modules_and_notes_and_tight(self):
        rep = report_for(self.MODS)
        rep["repos"][0]["warnings"] = ["3 issue(s) labelled x", "second"]
        notes = {"o-r": {"checked": True, "intro": "i", "modules": {"Accounts": [{"text": "t", "evidence": []}]}}}
        h = progress.page.render_html(rep, "T", notes, verbose=True)
        self.assertLess(h.index("Module by module"), h.index("labeled x"))
        self.assertLess(h.index("labeled x"), h.index("in plain terms"))
        self.assertNotIn("labelled", h)
        self.assertEqual(h.count('class="note warn warns"'), 1)  # one tight block, not a page-level gap per line

    def test_change_colors_green_above_zero_red_otherwise(self):
        P = progress.page
        self.assertIn('class="up">+5%', P.chg(10, 15))
        self.assertIn('class="down">0%', P.chg(10, 10))
        self.assertIn('class="down">\u22122%', P.chg(10, 8))
        self.assertIn('class="up">+1%', P.dpt(0.6))
        self.assertIn('class="down">0%', P.dpt(0.0))
        self.assertIn('class="down">\u22121%', P.dpt(-1.0))
        self.assertNotIn('up', P.dpt(0.4))  # rounds to 0, so red

    def test_row_has_was_bar_above_now_bar_and_state(self):
        h = self.page(verbose=True)
        self.assertLess(h.index("pb was"), h.index("pb now"))
        self.assertIn("Near done</span>", h)   # Accounts: 90% done
        self.assertIn("Early</span>", h)       # Reports: nothing started
        self.assertIn("In progress</span>", h) # Orders
        self.assertIn("+50%", h)

    def test_state_done_only_when_every_requirement_done(self):
        self.assertEqual(progress.page.state(100, 100, True), "done")
        self.assertEqual(progress.page.state(100, 100, False), "near")  # 999 of 1000 rounds to 100%
        self.assertEqual(progress.page.STATE["done"], "Done")

    def test_still_to_be_built_wording(self):
        h = self.page(verbose=True)
        self.assertIn("still to be built (", h)
        self.assertNotIn("not found", h)

    def test_light_and_dark_and_no_em_dash(self):
        h = self.page({"o-r": {"checked": True, "intro": "Accounts moved \u2014 a lot.", "modules": {"Accounts": [{"text": "Sign in \u2014 now works", "evidence": ["PR #1"]}]},
                               "coming": [{"module": "Orders", "text": "Checkout", "evidence": []}]}})
        self.assertIn("prefers-color-scheme:dark", h)
        self.assertIn('data-theme="dark"', h)
        self.assertNotIn("\u2014", h)

    def test_unchecked_notes_never_render(self):
        h = self.page({"o-r": {"checked": False, "intro": "UNCHECKED CLAIM", "modules": {"Accounts": [{"text": "X", "evidence": []}]}}})
        self.assertNotIn("UNCHECKED CLAIM", h)
        self.assertNotIn("in plain terms", h)

    def test_checked_notes_and_coming_render(self):
        h = self.page({"o-r": {"checked": True, "intro": "Riders can sign in.", "modules": {"Accounts": [{"text": "Sign in works.", "evidence": ["PR #1"]}]},
                               "coming": [{"module": "Orders", "text": "Checkout.", "evidence": []}]}})
        self.assertIn("What changed in the last 7 days, in plain terms", h)
        self.assertIn("Riders can sign in.", h)
        self.assertIn("Coming next", h)

    def test_window_label_in_page(self):
        h = self.page(verbose=True)
        self.assertIn("last 7 days at the same time of day", h)
        self.assertIn("never Monday to today", h)

    def test_per_repo_pages_written(self):
        with tempfile.TemporaryDirectory() as d:
            pages = progress.write_pages(report_for(self.MODS), Path(d), {})
            self.assertEqual(pages[0][0], "Ranch Rides build progress")
            self.assertTrue(pages[0][2].is_file())
            self.assertIn("<title>Ranch Rides build progress</title>", pages[0][2].read_text())


    def test_default_page_is_the_totals_and_module_table(self):
        notes = {"o-r": {"checked": True, "intro": "Riders can sign in.", "modules": {"Accounts": [{"text": "Sign in works.", "evidence": ["PR #1"]}]},
                         "coming": [{"module": "Orders", "text": "Checkout.", "evidence": []}]}}
        rep = report_for(self.MODS)
        rep["repos"][0]["warnings"] = ["a warning"]
        h = progress.page.render_html(rep, "Ranch Rides build progress", notes)
        self.assertIn("Module by module", h)
        self.assertIn("pb was", h)
        self.assertIn("a warning", h)
        self.assertEqual(h.count('class="kpi"'), 4)
        self.assertLess(h.index('class="kpis"'), h.index("Module by module"))  # totals above the table
        for gone in ("Moved most since", "Furthest behind", "Biggest untouched gaps", "<h2>Near done",
                     "Riders can sign in.", "in plain terms", "Coming next", "How to read this"):
            self.assertNotIn(gone, h)

    def test_default_overview_has_one_table_per_repository(self):
        rep = report_for(self.MODS)
        rep["repos"].append({**rep["repos"][0], "repo": "o/s", "title": "Second build"})
        h = progress.page.render_html(rep)
        self.assertEqual(h.count("<table>"), 2)
        self.assertEqual(h.count('class="kpis"'), 2)  # each build's own totals, under its own heading
        self.assertLess(h.index("<h2>Second build</h2>"), h.rindex('class="kpis"'))
        self.assertNotIn("All active builds", h)

    def test_verbose_flag_reaches_the_pages(self):
        with tempfile.TemporaryDirectory() as d:
            short = progress.write_pages(report_for(self.MODS), Path(d), {})[0][2].read_text()
            full = progress.write_pages(report_for(self.MODS), Path(d), {}, verbose=True)[0][2].read_text()
        self.assertNotIn("Furthest behind", short)
        self.assertIn("Furthest behind", full)


class NotRequirementTests(unittest.TestCase):
    def test_defect_and_ci_issues_are_never_tracked(self):
        res = progress.ModuleResolver({"trackedIssueLabels": ["agent:build"]}, [], "o/r")
        lab = lambda *names: {"number": 1, "labels": [{"name": n} for n in names]}  # noqa: E731
        self.assertTrue(res.is_tracked(lab("agent:build", "m05", "kind:scope")))
        for bad in ("kind:defect", "kind:ci", "bug", "Bug", "flake", "main-red"):
            self.assertFalse(res.is_tracked(lab("agent:build", "m05", bad)), bad)

    def test_defect_and_ci_pull_requests_do_not_count(self):
        req, bug = {"number": 1, "labels": [{"name": "m05"}]}, {"number": 2, "labels": [{"name": "kind:defect"}]}
        tracked = lambda i: i is req  # noqa: E731
        ok = lambda title, named=(), labels=(): progress.is_requirement_pr(  # noqa: E731
            {"title": title, "labels": [{"name": n} for n in labels]}, list(named), tracked)
        self.assertTrue(ok("feat(m05): budgets screen"))
        self.assertTrue(ok("Fix the budgets screen layout per the spec"))  # a sentence, not a commit type
        self.assertFalse(ok("fix(m05): repair the budgets screen", [req]))  # a fix is a fix even when it cites a requirement
        self.assertTrue(ok("feat: budgets", [req, bug]))
        for title in ("fix(m05): wrong total", "ci: cache pnpm", "test(orders): cover edit", "chore!: bump", "Revert: x", "build(deps): y"):
            self.assertFalse(ok(title), title)
        self.assertFalse(ok("feat: guard deleteUser", [bug]))  # names only a defect ticket
        self.assertFalse(ok("feat: faster runners", labels=["kind:ci"]))
        self.assertTrue(ok("feat(m05): budgets", [req], labels=["fast-builder", "lane:1"]))  # who built it is not what it is


class Incremental(unittest.TestCase):
    def test_second_run_reads_only_changes_and_reports_the_same(self):
        lab = lambda *n: [{"name": x} for x in n]  # noqa: E731
        issue = lambda n, l: {"number": n, "title": f"T{n}", "body": "", "state": "open", "labels": lab(*l),  # noqa: E731
                              "created_at": "2026-09-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-01T00:00:00Z"}
        epic = issue(1, ["epic"]); epic["title"] = "[E01] Core"; epic["body"] = "#2 #3"
        issues = [epic, issue(2, ["story", "done"]), issue(3, ["story"])]
        pr = lambda n, ref, merged: {"number": n, "state": "closed" if merged else "open", "merged_at": merged,  # noqa: E731
                                     "created_at": "2026-09-30T00:00:00Z", "updated_at": merged or "2026-09-30T00:00:00Z",
                                     "title": f"Story #{ref}", "body": "", "labels": [], "head": {"big": 1}}
        prs = [pr(9, 2, "2026-10-01T00:00:00Z"), pr(10, 3, None)]
        calls = []

        class Fake:
            gh = None
            def get(self, path):
                calls.append(path)
                found = listing(path, issues, prs)
                if found is not None:
                    return found
                return {"default_branch": "main"}
            def paginate(self, path, per_page=100):
                calls.append(path)
                if path.endswith("/events"):
                    return [{"event": "labeled", "created_at": "2026-10-01T00:00:00Z", "label": {"name": "done"}}]
                return [] if "/commits" in path else lab("done")

        entry = {"repo": "o/r", "moduleSource": "epics", "epicLabel": "epic", "epicIdPattern": r"^\[E(\d+)\]",
                 "moduleIdFormat": "E{n:02d}", "trackedIssueLabels": ["story"], "manageLabels": False}
        plain = progress.analyze_repo(dict(entry), Fake(), NOW, False)["summary"]
        store = progress.load_store("o/r", fresh=True)
        first = progress.analyze_repo(dict(entry), Fake(), NOW, False, store=store)["summary"]
        self.assertEqual(first, plain)  # a store changes how much is fetched, never the numbers
        self.assertNotIn("head", store["prs"]["9"])
        store["synced"] = ts(NOW - progress.OVERLAP)
        progress.save_store("o/r", store)

        # nothing changed: the second run asks only for changes and looks up no label date again
        store, calls[:] = progress.load_store("o/r"), []
        again = progress.analyze_repo(dict(entry), Fake(), NOW + progress.DAY, False, store=store)
        self.assertEqual(again["summary"]["issues_done"], first["issues_done"])
        self.assertTrue(any("since=" in c and "/issues" in c for c in calls))
        self.assertTrue(any("sort=updated" in c for c in calls))
        self.assertFalse(any(c.endswith("/events") for c in calls))

        # PR 10 merges and its issue is marked done after the sync: both are picked up
        later = ts(NOW + progress.DAY)
        prs[1].update(state="closed", merged_at=later, updated_at=later)
        issues[2].update(labels=lab("story", "done"), updated_at=later)
        calls[:] = []
        after = progress.analyze_repo(dict(entry), Fake(), NOW + 2 * progress.DAY, False, store=store)
        self.assertEqual(after["summary"]["issues_done"], 2)
        self.assertEqual(sum(c.endswith("/events") for c in calls), 1)  # only the issue that changed

    def test_notes_plan_carries_bullets_still_in_the_window(self):
        merged = [{"number": 1, "title": "a", "modules": ["M01"]}, {"number": 2, "title": "b", "modules": ["M01"]},
                  {"number": 4, "title": "d", "modules": ["M02"]}, {"number": 5, "title": "e", "modules": ["M03"]}]
        prev = {"checked": True, "skipped": ["PR #4", "PR #7"], "modules": {
            "M01 Identity": [{"text": "kept", "evidence": ["PR #1"]}, {"text": "half gone", "evidence": ["PR #2", "PR #3"]}],
            "M03 Users": [{"text": "kept too", "evidence": ["PR #5"]}]}}
        plan = progress.plan_notes(merged, prev)
        self.assertEqual(plan["carried"]["M01 Identity"], [{"text": "kept", "evidence": ["PR #1"]}])
        self.assertEqual([p["number"] for p in plan["todo"]], [2])  # PR 3 left the window, so PR 2 is written up again
        self.assertEqual((plan["skipped"], plan["dropped"], plan["recheck"]), (["PR #4"], 1, ["M01 Identity"]))
        unchecked = progress.plan_notes(merged, dict(prev, checked=False))
        self.assertEqual((unchecked["carried"], len(unchecked["todo"])), ({}, 4))  # unchecked notes are never carried


class FirstRead(unittest.TestCase):
    """The first read of a repository too large for GitHub's numbered pages, and the copy other machines start from."""

    def setUp(self):
        self.env = os.environ.get("PROGRESS_TRACKER_SHARED")
        self.home, self.shared = (Path(tempfile.mkdtemp(prefix="pt-store-")) for _ in range(2))
        self.saved, progress.STORE_DIR = progress.STORE_DIR, self.home
        os.environ["PROGRESS_TRACKER_SHARED"] = str(self.shared)

    def tearDown(self):
        progress.STORE_DIR = self.saved
        os.environ["PROGRESS_TRACKER_SHARED"] = self.env or ""

    def repo(self, n, same_second=False):
        at = lambda k: ts(NOW - progress.DAY * 90 + progress.dt.timedelta(minutes=0 if same_second else k))  # noqa: E731
        return [{"number": k, "title": f"T{k}", "body": "", "state": "open", "labels": [{"name": "m01", "color": "f00"}],
                 "created_at": at(k), "updated_at": at(k), "user": {"login": "x"}} for k in range(1, n + 1)]

    def fake(self, issues, prs, limit):
        class Fake:
            def get(self, path):
                page_no = re.search(r"[?&]page=(\d+)", path)
                if page_no and int(page_no.group(1)) > limit:
                    raise RuntimeError("Pagination with the page parameter is not supported for large datasets (HTTP 422)")
                return listing(path, issues, prs)
        return Fake()

    def test_reads_everything_past_the_page_limit(self):
        issues, prs = self.repo(2500), self.repo(1500)
        saved, progress.MAX_PAGE = progress.MAX_PAGE, 10
        try:
            store = progress.load_store("o/r")
            gh = self.fake(issues, prs, limit=10)
            self.assertEqual(progress.sync_issues(gh, "o/r", store), 2500)
            self.assertEqual(progress.sync_prs(gh, "o/r", store), 1500)  # ten pages from each end
            with self.assertRaises(RuntimeError):  # never a silently short list
                progress.sync_prs(self.fake(issues, self.repo(2100), limit=10), "o/r", progress.load_store("o/r"))
        finally:
            progress.MAX_PAGE = saved
        self.assertEqual(len(store["issues"]), 2500)
        self.assertEqual(store["issues"]["7"]["labels"], [{"name": "m01"}])
        self.assertNotIn("user", store["prs"]["7"])  # only what the report reads is saved

    def test_more_than_a_page_changed_in_the_same_second(self):
        got = progress.read_issues(self.fake(self.repo(350, same_second=True), [], limit=10), "o/r", "2000-01-01T00:00:00Z")
        self.assertEqual(len(got), 350)

    def test_a_new_machine_starts_from_the_shared_copy_and_the_newer_copy_wins(self):
        store = progress.load_store("o/r")
        progress.save_store("o/r", store)
        self.assertEqual(list(self.shared.iterdir()), [])  # an unfinished first read is not shared
        store["synced"], store["label_at"] = "2026-10-02T00:00:00Z", {"1": "shared"}
        progress.save_store("o/r", store)
        progress.STORE_DIR = Path(tempfile.mkdtemp(prefix="pt-new-"))
        self.assertEqual(progress.load_store("o/r")["label_at"], {"1": "shared"})
        self.assertIsNone(progress.load_store("o/r", fresh=True)["synced"])
        progress.write_store(progress.store_path("o/r"), dict(store, synced="2026-10-03T00:00:00Z", label_at={}))
        self.assertEqual(progress.load_store("o/r")["synced"], "2026-10-03T00:00:00Z")
        progress.store_path("o/r", self.shared).write_bytes(b"cut short")
        self.assertEqual(progress.load_store("o/r")["synced"], "2026-10-03T00:00:00Z")

    def test_an_unwritable_shared_folder_does_not_fail_the_run(self):
        blocked = self.shared / "file"
        blocked.write_text("x")
        os.environ["PROGRESS_TRACKER_SHARED"] = str(blocked)
        store = dict(progress.load_store("o/r"), synced="2026-10-02T00:00:00Z")
        progress.save_store("o/r", store)
        self.assertEqual(progress.load_store("o/r")["synced"], "2026-10-02T00:00:00Z")


class RenamedRepo(unittest.TestCase):
    def test_an_existing_config_with_the_old_name_reads_the_new_one(self):
        home = Path(tempfile.mkdtemp(prefix="pt-cfg-"))
        (home / "repos.json").write_text('{"repos": [{"repo": "homeporthealth/app", "title": "Mine"}]}', encoding="utf-8")
        progress.HOME, progress.CONFIG_PATH = home, home / "repos.json"
        r = progress.find_repo(progress.load_config(), "HPortHealth/app")
        self.assertEqual((r["title"], r["modules"]), ("Mine", "homeporthealth-app"))


class FirstAdded(unittest.TestCase):
    def test_dates_files_and_folders_from_one_pass(self):
        repo = Path(tempfile.mkdtemp(prefix="pt-git-"))
        git = lambda *a, **env: progress.subprocess.run(  # noqa: E731
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a],
            check=True, capture_output=True, env={**os.environ, **env})
        git("init", "-q")
        for day, name in (("01", "a/x.ts"), ("03", "a/b/y.ts")):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(name)
            git("add", ".")
            git("commit", "-qm", name, GIT_COMMITTER_DATE=f"2026-10-{day}T00:00:00Z", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z")
        tree = progress.Tree(repo)
        day = lambda p: tree.first_added(p) and tree.first_added(p).day  # noqa: E731
        self.assertEqual([day(p) for p in ("a", "a/", "a/b", "a/b/y.ts", "a/x.ts", "gone")], [1, 1, 3, 3, 1, None])


class RetryTests(unittest.TestCase):
    def test_get_retries_a_dropped_connection_but_not_a_404(self):
        gh = progress.GitHub.__new__(progress.GitHub)
        calls = []

        def flaky(path):
            calls.append(path)
            if path == "gone":
                raise RuntimeError("GitHub API unavailable: gh: gh: Not Found (HTTP 404)")
            if len(calls) < 3:
                raise RuntimeError("GitHub API unavailable: gh: unexpected EOF; http: HTTP Error 404: Not Found")
            return {"ok": True}

        gh._get_once = flaky
        progress.time.sleep = lambda s: None
        self.assertEqual(gh.get("x"), {"ok": True})
        self.assertEqual(len(calls), 3)
        calls.clear()
        with self.assertRaises(RuntimeError):
            gh.get("gone")
        self.assertEqual(len(calls), 1)


class WeekBaseTest(unittest.TestCase):
    def test_week_ago_percent_uses_that_days_list(self):
        """The tiles must agree with the summary's delta_week: 7 days ago is started-then over total-then."""
        import page
        m = {"issues": {"total": 200, "started": 180, "done": 170}, "week": {"total": 100, "started": 80, "done": 70}}
        f, t = page.facts(m), page.totals([m])
        self.assertEqual((f["s0"], f["d0"], f["s1"]), (80, 70, 90))
        self.assertEqual(page.pct(t["s0"], t["n0"]), 80)


class PrFilesCacheTest(unittest.TestCase):
    def test_merged_pr_files_are_read_once(self):
        calls = []

        class Gh:
            def get(self, path):
                calls.append(path)
                return [{"filename": "services/middleware/src/domains/orders/routes.ts"}]

        store, pr = {}, {"number": 7, "merged_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z"}
        first = progress.pr_file_names(Gh(), "o/r", pr, store)
        self.assertEqual(progress.pr_file_names(Gh(), "o/r", pr, store), first)
        self.assertEqual(len(calls), 1)
        progress.pr_file_names(Gh(), "o/r", {"number": 8, "state": "open", "updated_at": "a"}, store)
        progress.pr_file_names(Gh(), "o/r", {"number": 8, "state": "open", "updated_at": "b"}, store)  # pushed to
        self.assertEqual(len(calls), 3)

    def test_unreadable_files_are_not_saved(self):
        class Gh:
            def get(self, path):
                raise RuntimeError("API rate limit exceeded (HTTP 403)")

        store = {}
        self.assertIsNone(progress.pr_file_names(Gh(), "o/r", {"number": 9, "merged_at": "x"}, store))
        self.assertEqual(store["pr_files"], {})
        self.assertIsNone(progress.pr_file_names(Gh(), "o/r", {"number": 9, "merged_at": "x"}, store, read=False))


if __name__ == "__main__":
    unittest.main()
