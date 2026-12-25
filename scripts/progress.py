#!/usr/bin/env python3
"""progress-tracker: daily build-progress report by module across repositories.

Standard library only. Data sources:
  * GitHub REST (issues, pull requests) through `gh api`, or urllib with GH_TOKEN / GITHUB_TOKEN.
  * A local git checkout of each repository (code presence per module and the date each path first appeared).

History needs no stored state: the 1-day and 7-day comparison points are recomputed from `created_at`,
`closed_at`, `merged_at` and git first-add dates, so any account can run the report on any day. What GitHub
returned is kept per repository under `cache/` only to make later runs fast (they fetch what changed since);
deleting it, or `report --full`, costs time and nothing else. Where a shared folder exists (see `shared_dir`) a copy
is kept there too, so a machine that has never run the report starts from it.

Usage:
  progress.py report [--only owner/repo,...] [--skip owner/repo,...] [--out DIR] [--notes-dir DIR] [--no-clone] [--json] [--full] [--verbose]
  progress.py notes-plan report.json [--prev DIR]
  progress.py render report.json [--notes-dir DIR] [--out DIR] [--verbose]
  progress.py repos list|enable|disable|add|remove [owner/repo] [--title T] [--modules NAME]
  progress.py config-path
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import copy
import datetime as dt
import fnmatch
import gzip
import html
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import page  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
HOME = Path(os.environ.get("PROGRESS_TRACKER_HOME") or (Path.home() / ".claude" / "progress-tracker"))
CONFIG_PATH = HOME / "repos.json"
CACHE_DIR = HOME / "repos"
DEFAULT_CONFIG = PLUGIN_ROOT / "config" / "repos.default.json"
MODULES_DIRS = [HOME / "modules", PLUGIN_ROOT / "config" / "modules"]
DAY = dt.timedelta(days=1)
WEEK = dt.timedelta(days=7)
UTC = dt.timezone.utc


DEFAULT_TZ = "America/Los_Angeles"


def window_start(now: dt.datetime, days: int = 7, tz: str = DEFAULT_TZ) -> dt.datetime:
    """The comparison point: `days` days back at the same local time of day (David S: build status = last 7 days
    at the same time of day, never Monday to today). Wall-clock arithmetic, so a DST change keeps the clock time."""
    return (now.astimezone(ZoneInfo(tz)) - dt.timedelta(days=days)).astimezone(UTC)


def log(msg: str) -> None:
    print(f"[progress-tracker] {msg}", file=sys.stderr)


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# ----------------------------------------------------------------------------- config

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        HOME.mkdir(parents=True, exist_ok=True)
        shutil.copy(DEFAULT_CONFIG, CONFIG_PATH)
        log(f"created {CONFIG_PATH} from the plugin default")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("repos", [])
    # a setting added to the plugin default reaches existing installs: keys an entry lacks are filled in from the
    # default entry for the same repo; keys the user set are never overwritten
    with open(DEFAULT_CONFIG, encoding="utf-8") as f:
        defaults = {r["repo"].lower(): r for r in json.load(f).get("repos", [])}
    former = former_names()
    for r in cfg["repos"]:
        r["repo"] = former.get(r["repo"].lower(), r["repo"])
        default = defaults.get(r["repo"].lower(), {})
        for k, v in default.items():
            r.setdefault(k, v)
        # not a user setting: `repos enable` and the like save it, and a saved copy would outlive a renamed label
        if "alwaysTrackedIssueLabels" in default:
            r["alwaysTrackedIssueLabels"] = default["alwaysTrackedIssueLabels"]
    return cfg


def former_names() -> dict[str, str]:
    """Old name -> current name of repositories that were renamed (`formerNames` in the plugin default). GitHub
    redirects an old name, but a token scoped to the new one is refused before the redirect."""
    with open(DEFAULT_CONFIG, encoding="utf-8") as f:
        return {old.lower(): r["repo"] for r in json.load(f).get("repos", []) for old in r.get("formerNames", [])}


def save_config(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")


def find_repo(cfg: dict, full: str) -> dict | None:
    return next((r for r in cfg["repos"] if r["repo"].lower() == full.lower()), None)


def cmd_repos(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.action == "list":
        for r in cfg["repos"]:
            flag = "on " if r.get("enabled", True) else "off"
            probes = r.get("modules") or "-"
            print(f"[{flag}] {r['repo']:<40} title={r.get('title') or r['repo']!r} modules={probes}")
        if not cfg["repos"]:
            print("(no repositories configured)")
        print(f"config: {CONFIG_PATH}")
        return 0
    if not args.repo:
        log("owner/repo is required")
        return 2
    full = args.repo.strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", full):
        log(f"not an owner/repo: {full}")
        return 2
    entry = find_repo(cfg, full)
    if args.action == "add":
        if entry is None:
            entry = {"repo": full, "enabled": True, "moduleSource": "labels", "moduleLabelPattern": r"^m(\d{2})$",
                     "trackedIssueLabels": [], "excludeIssueLabels": []}
            cfg["repos"].append(entry)
        entry["enabled"] = True
        if args.title:
            entry["title"] = args.title
        if args.modules:
            entry["modules"] = args.modules
        save_config(cfg)
        print(f"added/enabled {full}")
        return 0
    if entry is None:
        log(f"{full} is not configured; use `repos add {full}`")
        return 1
    if args.action in ("enable", "disable"):
        entry["enabled"] = args.action == "enable"
    elif args.action == "remove":
        cfg["repos"] = [r for r in cfg["repos"] if r is not entry]
    save_config(cfg)
    print(f"{args.action}d {full}")
    return 0


# ----------------------------------------------------------------------------- github

RETRY_DELAYS = (2, 4, 8, 16, 30)


def is_transient(msg: str) -> bool:
    """Whether a failed GitHub read is worth retrying. Judged on the first (primary) error: an HTTP status decides
    (5xx, 429, and a 403 that names a rate limit retry; 401/404/422 do not); without one, connection resets,
    truncated reads and timeouts retry."""
    msg = msg.removeprefix("GitHub API unavailable: ").split("; ")[0]
    m = re.search(r"HTTP(?: Error)? ?(\d{3})", msg)
    if m:
        code = int(m.group(1))
        return code >= 500 or code == 429 or (code == 403 and "rate limit" in msg.lower())
    return bool(re.search(r"reset by peer|unexpected eof|eof occurred|timed out|timeout|connection (?:refused|aborted|closed)"
                          r"|broken pipe|remote end closed|incomplete read|temporary failure|tls|ssl", msg, re.I))


class GitHub:
    def __init__(self) -> None:
        self.gh = shutil.which("gh")
        self.token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.mode = None
        self.retry_after = 0.0

    def _gh(self, path: str) -> list | dict:
        p = subprocess.run([self.gh, "api", path], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip()[:300])
        return json.loads(p.stdout)

    def _http(self, path: str) -> list | dict:
        req = urllib.request.Request("https://api.github.com/" + path,
                                     headers={"Accept": "application/vnd.github+json",
                                              "User-Agent": "progress-tracker",
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            ra = (e.headers or {}).get("Retry-After", "")
            self.retry_after = float(ra) if ra.isdigit() else 0.0
            raise

    def get(self, path: str) -> list | dict:
        """One API read, retried with backoff on transient failures (see `is_transient`); a real 401/404/422 fails at once."""
        for attempt, delay in enumerate(RETRY_DELAYS + (None,)):
            self.mode = None  # let gh and http both get a chance on every try
            self.retry_after = 0.0
            try:
                return self._get_once(path)
            except RuntimeError as e:
                if delay is None or not is_transient(str(e)):
                    raise
                wait = min(max(delay, self.retry_after), 120)
                log(f"retry {attempt + 1}/{len(RETRY_DELAYS)} in {wait:.0f}s: {path.split('?')[0]}: {str(e)[:120]}")
                time.sleep(wait)

    def _get_once(self, path: str) -> list | dict:
        errors = []
        if self.gh and self.mode in (None, "gh"):
            try:
                out = self._gh(path)
                self.mode = "gh"
                return out
            except RuntimeError as e:
                errors.append(f"gh: {e}")
        try:
            out = self._http(path)
            self.mode = "http"
            return out
        except (OSError, http.client.HTTPException) as e:  # URLError, HTTPError, timeouts, resets, truncated reads
            errors.append(f"http: {e}")
        raise RuntimeError("GitHub API unavailable: " + "; ".join(errors))

    def paginate(self, path: str, per_page: int = 100) -> list:
        items: list = []
        page = 1
        sep = "&" if "?" in path else "?"
        while True:
            chunk = self.get(f"{path}{sep}per_page={per_page}&page={page}")
            if not isinstance(chunk, list):
                raise RuntimeError(f"unexpected response for {path}: {str(chunk)[:200]}")
            items.extend(chunk)
            if len(chunk) < per_page:
                return items
            page += 1


# ----------------------------------------------------------------------------- incremental store
# What GitHub returned last time, per repository, so a run fetches only what changed since. `report --full` rebuilds
# it. ponytail: an issue deleted or transferred away on GitHub stays in the store until a --full run.
STORE_DIR = HOME / "cache"
STORE_VERSION = 2  # 2: a renamed label does not mark its issues as changed, so saved copies held the old name
OVERLAP = dt.timedelta(minutes=10)  # re-read a little before the last sync, in case a run and an edit crossed
# the commits API filters by commit date, and a merge can bring in commits dated days earlier
COMMIT_OVERLAP = dt.timedelta(days=14)
TS = "%Y-%m-%dT%H:%M:%SZ"


# the only fields the report reads; the rest of what GitHub sends is several times bigger
KEEP = ("number", "title", "body", "state", "state_reason", "labels", "html_url",
        "created_at", "updated_at", "closed_at", "merged_at")
WORKERS = 8  # parallel reads: well under GitHub's limit of 100 at once
MAX_PAGE = 100  # GitHub refuses to number pages past the first 10,000 items


def shared_dir() -> Path | None:
    """A folder several machines share, for the saved copy: PROGRESS_TRACKER_SHARED (empty turns it off), else the
    project files of a Claude project when this runs in one of its threads."""
    named = os.environ.get("PROGRESS_TRACKER_SHARED")
    if named is not None:
        return Path(named) if named else None
    files = Path("/mnt/project-files")
    return files / "progress-tracker" if files.is_dir() else None


def store_path(full: str, base: Path | None = None) -> Path:
    return (base or STORE_DIR) / (page.slug(full) + ".json.gz")


def read_store(path: Path) -> dict | None:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            store = json.load(fh)
    except (OSError, ValueError, EOFError):  # missing or damaged
        return None
    return store if isinstance(store, dict) and store.get("v") == STORE_VERSION else None


def load_store(full: str, fresh: bool = False) -> dict:
    """The newest finished copy, this machine's or the shared one; an empty store when there is none."""
    empty = {"v": STORE_VERSION, "synced": None, "issues": {}, "prs": {}, "commits": {}, "label_at": {}}
    if fresh:
        return empty
    mine, shared = read_store(store_path(full)), None
    if shared_dir():
        shared = read_store(store_path(full, shared_dir()))
    if shared and shared.get("synced") and (not mine or (mine.get("synced") or "") < shared["synced"]):
        log(f"{full}: starting from the shared copy of {shared['synced']}")
        return shared
    return mine or empty


def write_store(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # two machines may write the shared copy at once
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(store, fh)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_store(full: str, store: dict) -> None:
    write_store(store_path(full), store)
    if shared_dir() and store.get("synced"):  # never share a first read that did not finish
        try:
            write_store(store_path(full, shared_dir()), store)
        except OSError as e:
            log(f"{full}: could not update the shared copy ({e}); this machine's copy is saved")


def slim(item: dict) -> dict:
    out = {k: item[k] for k in KEEP if k in item}
    out["labels"] = [{"name": n} for n in label_names(item)]
    return out


def read_issues(gh: GitHub, full: str, since: str, until: str | None = None) -> dict[str, dict]:
    """Issues last changed from `since` on (up to `until`), oldest change first. Each request starts at the last
    change read instead of at a page number: GitHub refuses page numbers past 10,000 items, and an issue edited
    during the read cannot push another one across a page boundary."""
    found, page_no = {}, 1
    while True:
        chunk = gh.get(f"repos/{full}/issues?state=all&sort=updated&direction=asc&since={since}&per_page=100&page={page_no}")
        for it in chunk:
            if "pull_request" not in it:
                found[str(it["number"])] = slim(it)
        if len(chunk) < 100 or (until and chunk[-1]["updated_at"] > until):
            return found
        # a bulk edit can give more than a page of issues the same second; only then is the next page needed
        since, page_no = (chunk[-1]["updated_at"], 1) if chunk[-1]["updated_at"] > since else (since, page_no + 1)


def sync_issues(gh: GitHub, full: str, store: dict) -> int:
    """Issues changed since the last sync (all of them the first time). Returns how many were read."""
    if store.get("synced"):
        got = read_issues(gh, full, store["synced"])
    else:
        # the first read: slices of the repository's life side by side, then whatever changed while they were read
        now = dt.datetime.now(UTC).replace(microsecond=0)
        first = gh.get(f"repos/{full}/issues?state=all&sort=created&direction=asc&per_page=1")
        start = min(parse_ts(first[0]["created_at"]) if first else now, now)
        edges = [(start + (now - start) * k / (WORKERS * 3)).strftime(TS) for k in range(WORKERS * 3)] + [None]
        got = {}
        with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            for part in pool.map(lambda k: read_issues(gh, full, edges[k], edges[k + 1]), range(WORKERS * 3)):
                for n, it in part.items():
                    if n not in got or got[n]["updated_at"] <= it["updated_at"]:
                        got[n] = it
        got.update(read_issues(gh, full, (now - OVERLAP).strftime(TS)))
    store["issues"].update(got)
    return len(got)


def sync_prs(gh: GitHub, full: str, store: dict) -> int:
    """Pull requests changed since the last sync: newest change first, stopping at the first page that is all older."""
    def pull(query: str, page_no: int) -> list:
        return gh.get(f"repos/{full}/pulls?state=all&{query}&per_page=100&page={page_no}")

    since, got = store.get("synced"), {}
    if since:
        for page_no in range(1, MAX_PAGE + 1):
            chunk = pull("sort=updated&direction=desc", page_no)
            got.update((str(p["number"]), slim(p)) for p in chunk)
            if len(chunk) < 100 or (chunk[-1].get("updated_at") or "") < since:
                break
        else:
            raise RuntimeError(f"more than {MAX_PAGE * 100} pull requests changed since {since}; run with --full")
    else:
        # by creation, so a page never shifts while others are read; past the page limit, the rest from the newest end
        done = False
        with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            for direction in ("asc", "desc"):
                for at in range(1, MAX_PAGE + 1, WORKERS):
                    pages = range(at, min(at + WORKERS, MAX_PAGE + 1))
                    for chunk in pool.map(lambda n: pull(f"sort=created&direction={direction}", n), pages):
                        done = done or len(chunk) < 100 or (direction == "desc" and str(chunk[-1]["number"]) in got)
                        got.update((str(p["number"]), slim(p)) for p in chunk)
                    if done:
                        break
                if done:
                    break
        if not done:
            raise RuntimeError(f"{full} has more than {2 * MAX_PAGE * 100} pull requests, too many to read")
    store["prs"].update(got)
    return len(got)


def sync_commits(gh: GitHub, full: str, store: dict, branch: str, start: dt.datetime) -> list[dict]:
    """Commits on `branch` since `start`, reading from GitHub only the recent ones the store may lack."""
    synced, have_from = parse_ts(store.get("synced")), parse_ts(store.get("commit_from"))
    if synced and have_from and have_from <= start and store.get("commit_branch") == branch:
        since = max(start, synced - COMMIT_OVERLAP)
    else:
        since, store["commits"] = start, {}
        store["commit_from"], store["commit_branch"] = start.strftime(TS), branch
    for c in gh.paginate(f"repos/{full}/commits?sha={branch}&since={since.strftime(TS)}"):
        commit = c.get("commit") or {}
        store["commits"][c["sha"]] = {"commit": {"message": commit.get("message"),
                                                 "committer": {"date": (commit.get("committer") or {}).get("date")}}}
    floor = start.strftime(TS)
    store["commits"] = {k: v for k, v in store["commits"].items() if (v["commit"]["committer"]["date"] or "") >= floor}
    return list(store["commits"].values())


# ----------------------------------------------------------------------------- local checkout

def run_git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[:300])
    return p.stdout


def remote_matches(path: Path, full: str) -> bool:
    try:
        url = run_git(path, "remote", "get-url", "origin").strip()
    except RuntimeError:
        return False
    return url.lower().rstrip("/").removesuffix(".git").endswith(full.lower())


def locate_checkout(full: str, allow_clone: bool, local_path: str | None = None) -> Path | None:
    """`localPath` from the config when it is a clone of `full`, else the cwd (or a parent) when it is one,
    else a partial clone kept in the cache."""
    if local_path:
        lp = Path(os.path.expanduser(local_path))
        if (lp / ".git").exists() and remote_matches(lp, full):
            return lp
        log(f"{full}: localPath {lp} is not a clone of it; falling back")
    cur = Path.cwd()
    for cand in [cur, *cur.parents]:
        if (cand / ".git").exists() and remote_matches(cand, full):
            return cand
    cache = CACHE_DIR / full.replace("/", "__")
    if (cache / ".git").exists():
        try:
            run_git(cache, "fetch", "--quiet", "--filter=blob:none", "origin")
            run_git(cache, "reset", "--quiet", "--hard", "origin/HEAD")
        except RuntimeError as e:
            log(f"{full}: fetch failed ({e}); using the cached checkout as is")
        return cache
    if not allow_clone:
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{full}.git"
    try:
        subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", url, str(cache)],
                       check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        return cache
    except subprocess.CalledProcessError as e:
        log(f"{full}: clone failed: {e.stderr.strip()[:200]}")
        return None


def ensure_history(repo: Path) -> None:
    try:
        if run_git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
            log(f"{repo}: shallow clone; fetching full history (blobless)")
            run_git(repo, "fetch", "--quiet", "--unshallow", "--filter=blob:none", "origin")
    except RuntimeError as e:
        log(f"{repo}: could not deepen history ({e}); first-add dates may be too recent")


class Tree:
    """Read-only view of the default branch's tip (`origin/<branch>` after a fetch), whatever is checked out."""

    def __init__(self, repo: Path, branch: str = "main") -> None:
        self.repo = repo
        self.ref = f"origin/{branch}"
        try:
            run_git(repo, "fetch", "--quiet", "origin", branch)
        except RuntimeError as e:
            log(f"{repo}: fetch of {branch} failed ({e}); reading the last fetched tip")
        try:
            run_git(repo, "rev-parse", "--verify", "--quiet", self.ref)
        except RuntimeError:
            self.ref = "HEAD"
            log(f"{repo}: {branch} is not fetched; reading HEAD")
        self.files = run_git(repo, "ls-tree", "-r", "--name-only", self.ref).splitlines()
        self._first: dict[str, int] | None = None

    def exists(self, path: str) -> bool:
        return any(f == path or f.startswith(path.rstrip("/") + "/") for f in self.files)

    def glob_prefix(self, directory: str, prefix: str) -> list[str]:
        base = directory.rstrip("/") + "/"
        return [f for f in self.files if f.startswith(base + prefix)]

    def first_added(self, path: str) -> dt.datetime | None:
        """When the file, or the first file under the directory, was added. One pass over the history dates every
        path; a `git log` per path took minutes on a long history."""
        if self._first is None:
            self._first = {}
            try:
                out = run_git(self.repo, "-c", "core.quotePath=false", "log", "--no-renames", "--diff-filter=A",
                              "--name-only", "--format=@%ct", self.ref)
            except RuntimeError as e:
                log(f"{self.repo}: could not read when files were added ({e})")
                out = ""
            added = 0
            for ln in out.splitlines():
                if re.fullmatch(r"@\d+", ln):
                    added = int(ln[1:])
                    continue
                while ln and self._first.get(ln, added + 1) > added:
                    self._first[ln] = added
                    ln = ln.rpartition("/")[0]
        at = self._first.get(path.rstrip("/"))
        return dt.datetime.fromtimestamp(at, UTC) if at is not None else None

    def grep_files(self, pattern: str, pathspec: str) -> list[str]:
        p = subprocess.run(["git", "-C", str(self.repo), "grep", "-l", "-E", pattern, self.ref, "--", pathspec],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        return [ln.split(":", 1)[1] for ln in p.stdout.splitlines() if ":" in ln] if p.returncode == 0 else []

    def read(self, path: str) -> str:
        try:
            return run_git(self.repo, "show", f"{self.ref}:{path}")
        except RuntimeError:
            return ""


# ----------------------------------------------------------------------------- metrics

# Defect and CI tickets are never requirements, whatever the config says: a wrong behavior being repaired, or build and
# test machinery, adds nothing to what the product has to do. Matched case-insensitively against issue and PR labels.
NOT_REQUIREMENT_LABELS = {"bug", "defect", "kind:defect", "ci", "kind:ci", "flake", "main-red"}
# conventional-commit types that repair or maintain rather than build (`fix(m05): ...`, `ci: ...`, `test(x)!: ...`)
NOT_REQUIREMENT_PR_TITLE = re.compile(r"^\s*(fix|bugfix|hotfix|ci|test|tests|build|chore|revert)\s*(\([^)]*\))?!?:", re.I)


def not_requirement(item: dict) -> bool:
    """An issue or pull request labelled as a defect or CI ticket."""
    return any(l.lower() in NOT_REQUIREMENT_LABELS for l in label_names(item))


def is_requirement_pr(pr: dict, named: list[dict], is_requirement) -> bool:
    """Whether a pull request counts as build work. `named` are the issues it names. It does not when it carries a
    defect or CI label, is titled as a fix / ci / test / build / chore / revert, or names defect or CI tickets and
    no tracked requirement."""
    if not_requirement(pr) or NOT_REQUIREMENT_PR_TITLE.match(pr.get("title") or ""):
        return False
    return any(is_requirement(i) for i in named) or not any(not_requirement(i) for i in named)


# open work that waits on an outside partner nobody wants to switch on yet: left out until it is done, and the page says so
PARTNER_LABEL = "waiting-on-partner"


def waits_on_partner(issue: dict) -> bool:
    labels = label_names(issue)
    return PARTNER_LABEL in labels and issue.get("state") != "closed" and "done" not in labels


def label_names(item: dict) -> list[str]:
    return [l["name"] if isinstance(l, dict) else str(l) for l in item.get("labels", [])]


def module_label_name(mid: str, label: str, description: str) -> str:
    """A module's name from its label's description: "9.65 Account Closure" names 9.65 "Account Closure"."""
    name = html.unescape((description or "").strip())
    name = re.sub(rf"^{re.escape(mid)}(?!\w|\.\d)[\s.\-\u2013\u2014:\u00b7]*", "", name, flags=re.I).strip()
    return "" if name in ("", mid, label) else name


def names_from_labels(gh: "GitHub", full: str, resolver: "ModuleResolver", warnings: list[str]) -> dict[str, str]:
    """Module names from the descriptions of the module labels, for modules the probes file and epics leave unnamed."""
    try:
        labels = gh.paginate(f"repos/{full}/labels")
    except (RuntimeError, ValueError, OSError) as e:  # optional: never lose the run over names
        warnings.append(f"could not read module label descriptions ({e})")
        return {}
    names = {}
    for l in labels:
        m = resolver.label_pattern.match(l.get("name") or "")
        if m:
            mid = resolver.format_id(m.group(1))
            name = module_label_name(mid, l["name"], l.get("description") or "")
            if name:
                names[mid] = name
    return names


FOUNDATION = "M00"
# CI and ops tickets (a red main, steward and build-run trackers) are never requirements, whatever the config says
OPS_LABELS = {"main-red", "steward", "fast-builder"}


def sort_key(mid: str) -> tuple:
    """Fixed module order: foundation first, then numeric ids ascending (M01, 9.2, E07), then letters, then #n."""
    if mid == FOUNDATION:
        return (0, 0, "")
    if mid.startswith("#"):
        return (3, (int(mid[1:]),), "")
    nums = tuple(int(n) for n in re.findall(r"\d+", mid))
    if nums:
        return (1, nums, mid)
    letters = re.sub(r"[^A-Za-z]", "", mid)
    return (2, tuple(ord(c) for c in letters.upper()), mid)


class ModuleResolver:
    """Maps issues and pull requests to module ids for one repository.

    moduleSource "labels" (default): a label matching `moduleLabelPattern` (group 1 = number) names the module.
    moduleSource "epics": issues labelled `epicLabel` are the modules; an issue belongs to the epic whose body
    lists it (`#123`), or whose number its own body cites (`#15`, `owner/repo#15`). The epic's id comes from
    `epicIdPattern` over its title (group 1 = number or letter); an epic the pattern misses is `#<number>`.
    `moduleIdFormat` renders a numeric id (default `M{n:02d}`; `9.{n}`, `E{n:02d}` ...).
    """

    def __init__(self, entry: dict, issues: list[dict], full: str) -> None:
        self.source = entry.get("moduleSource") or "labels"
        self.label_pattern = re.compile(entry.get("moduleLabelPattern") or r"^m(\d{2})$", re.I)
        self.mention_pattern = re.compile(entry.get("moduleMentionPattern") or r"\bM(\d{2})\b")
        self.id_format = entry.get("moduleIdFormat") or "M{n:02d}"
        self.exclude = set(entry.get("excludeIssueLabels") or []) | OPS_LABELS
        self.tracked = entry.get("trackedIssueLabels") or []
        # `alwaysTrackedIssueLabels` widens the list from the plugin default. An install's saved `trackedIssueLabels` is
        # never overwritten, so a label added to the default list would not reach it and its totals would differ.
        # An empty list tracks every issue and needs no widening.
        if self.tracked:
            self.tracked = [*self.tracked, *(entry.get("alwaysTrackedIssueLabels") or [])]
        self.names: dict[str, str] = {}
        self.by_issue: dict[int, list[str]] = {}
        self.epic_numbers: set[int] = set()
        if self.source == "epics":
            self._index_epics(entry, issues, full)
        for it in issues:
            self.by_issue.setdefault(it["number"], self.from_labels(label_names(it)))

    def format_id(self, raw: str) -> str:
        try:
            return self.id_format.format(n=int(raw) if raw.isdigit() else raw)
        except (ValueError, TypeError):
            return raw

    def from_labels(self, labels: list[str]) -> list[str]:
        ids = []
        for l in labels:
            m = self.label_pattern.match(l)
            if m:
                ids.append(self.format_id(m.group(1)))
        return sorted(set(ids), key=sort_key)

    def from_text(self, text: str) -> list[str]:
        return sorted({self.format_id(m.group(1)) for m in self.mention_pattern.finditer(text)}, key=sort_key)

    def _index_epics(self, entry: dict, issues: list[dict], full: str) -> None:
        epic_label = entry.get("epicLabel") or "epic"
        id_pattern = re.compile(entry.get("epicIdPattern") or r"^\[?E(\d+)\]?")
        epics = [i for i in issues if epic_label in label_names(i)]
        epic_id: dict[int, str] = {}
        for e in epics:
            m = id_pattern.search(e["title"])
            mid = self.format_id(m.group(1)) if m else f"#{e['number']}"
            epic_id[e["number"]] = mid
            title = e["title"][m.end():] if m else e["title"]
            self.names[mid] = html.unescape(re.sub(r"^[\s\-–—:·]+", "", title).strip()) or mid
            for n in re.findall(r"#(\d+)", e.get("body") or ""):
                self.by_issue.setdefault(int(n), [])
                if mid not in self.by_issue[int(n)]:
                    self.by_issue[int(n)].append(mid)
        self.epic_numbers = set(epic_id)
        cite = re.compile(r"(?:" + re.escape(full) + r")?#(\d+)\b", re.I)
        for it in issues:
            if it["number"] in epic_id:
                continue
            for n in cite.findall(it.get("body") or ""):
                if int(n) in epic_id:
                    self.by_issue.setdefault(it["number"], [])
                    if epic_id[int(n)] not in self.by_issue[it["number"]]:
                        self.by_issue[it["number"]].append(epic_id[int(n)])

    def is_tracked(self, issue: dict) -> bool:
        """Whether the issue counts in the totals now."""
        return self.is_requirement(issue) and not waits_on_partner(issue)

    def is_requirement(self, issue: dict) -> bool:
        """Whether the issue is a requirement, counted now or waiting on a partner. Pull requests are judged by this,
        so work on a waiting requirement still counts as build work in its module."""
        labels = label_names(issue)
        if self.source == "epics" and issue["number"] in self.epic_numbers:
            return False
        if not_requirement(issue) or (self.exclude and any(l in self.exclude for l in labels)):
            return False
        return not self.tracked or any(t in labels for t in self.tracked)

    def of_issue(self, issue: dict) -> list[str]:
        return self.by_issue.get(issue["number"]) or []


def issue_counts(issues: list[dict], cutoff: dt.datetime, resolver: ModuleResolver,
                 merged_for: dict[int, dt.datetime] | None = None, strict: bool = False,
                 started_for: dict[int, dt.datetime] | None = None) -> dict[str, dict]:
    """Per module: total, closed and done issues as they stood at `cutoff`.

    Default: an issue is *done* when it is closed, or when `merged_for` has it. With `strict`, `merged_for` alone
    decides, and the caller puts in it only issues with merged work that are also closed or labelled done.
    """
    merged_for = merged_for or {}
    started_for = started_for or {}
    out: dict[str, dict] = {}
    for it in issues:
        created = parse_ts(it["created_at"])
        if created is None or created > cutoff or not resolver.is_tracked(it):
            continue
        mods = resolver.of_issue(it) or [FOUNDATION]
        closed_at = parse_ts(it.get("closed_at"))
        # an issue closed as not planned or as a duplicate was not done; it leaves the base instead
        if it.get("state") == "closed" and it.get("state_reason") in ("not_planned", "duplicate"):
            continue
        closed = it.get("state") == "closed" and closed_at is not None and closed_at <= cutoff
        merged_at = merged_for.get(it["number"])
        done = (merged_at is not None and merged_at <= cutoff) if strict else (closed or (merged_at is not None and merged_at <= cutoff))
        started_at = started_for.get(it["number"])
        started = done or (started_at is not None and started_at <= cutoff)
        for m in mods:
            row = out.setdefault(m, {"total": 0, "closed": 0, "done": 0, "started": 0})
            row["total"] += 1
            row["closed"] += int(closed)
            row["done"] += int(done)
            row["started"] += int(started)
    return out


def pct(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


REF_KEYWORDS = re.compile(
    r"\b(?:ref|refs|references|closes?|closed|closing|fix(?:es|ed)?|resolves?|resolved|implements?|builds?|issues?|stor(?:y|ies))\b"
    r"\s*:?\s*\(?\s*((?:#\d+\s*(?:[,;+/]|and|&)?\s*)+)", re.I)


def issue_refs(title: str, body: str, rule: str = "keyword") -> set[int]:
    """Issue numbers a pull request or commit claims to build.

    "keyword" (default): any `#N` in the title, plus `#N` lists in the body introduced by Ref / Closes / Fixes /
    Resolves / Implements / Issue(s) (`Ref #107`, `Closes #12, #13`, `Issues #346, #347 and #348`). A bare `#N`
    elsewhere in the body ("#110 was read for context") does not count.
    "any": every `#N` in title or body."""
    text_title = title or ""
    text_body = body or ""
    if rule == "any":
        return {int(n) for n in re.findall(r"#(\d+)", text_title + "\n" + text_body)}
    refs = {int(n) for n in re.findall(r"#(\d+)", text_title)}
    for m in REF_KEYWORDS.finditer(text_body):
        refs.update(int(n) for n in re.findall(r"#(\d+)", m.group(1)))
    return refs


def attribute_pr(pr: dict, resolver: ModuleResolver, domain_to_module: dict[str, str]) -> list[str]:
    """Module(s) of a pull request: its labels, a module mention in title/body, a referenced issue's module,
    or the conventional-commit scope mapped to a domain; else none (counted under M00)."""
    mods = resolver.from_labels(label_names(pr))
    text = (pr.get("title") or "") + "\n" + (pr.get("body") or "")
    if not mods:
        mods = resolver.from_text(text)
    if not mods:
        for n in issue_refs(pr.get("title") or "", pr.get("body") or "", "any"):
            mods.extend(resolver.by_issue.get(n, []))
        mods = sorted(set(mods), key=sort_key)
    if not mods:
        m = re.match(r"^\w+\(([^)]+)\)", pr.get("title") or "")
        if m:
            for scope in re.split(r"[,/ ]+", m.group(1)):
                if scope in domain_to_module:
                    mods.append(domain_to_module[scope])
            mods = sorted(set(mods), key=sort_key)
    return mods


def code_status(tree: Tree, probes: dict, module: dict, cutoff: dt.datetime | None,
                used_now: dict[str, bool] | None = None) -> dict:
    """frontend / backend / connection for one module, as of `cutoff` (None = now).

    Whether a hook is *used* from the apps is only observable on the current tree; a snapshot at `cutoff`
    takes `used_now` (the current answer per hook) for a hook file that already existed then, so a hook
    wired months ago never reads as "improved this week"."""
    paths = probes["paths"]
    used_now = used_now if used_now is not None else {}

    def present(path: str) -> bool:
        if not tree.exists(path):
            return False
        if cutoff is None:
            return True
        added = tree.first_added(path)
        return added is not None and added <= cutoff

    # backend: each domain scores 1 for the done file, 0.5 for the folder alone
    be_score, be_detail = 0.0, []
    for dom in module.get("backend", []):
        folder = f"{paths['backendDomains']}/{dom}"
        done = f"{folder}/{paths.get('backendDoneFile', 'routes.ts')}"
        if present(done):
            be_score += 1
            be_detail.append(f"{dom}: routes")
        elif present(folder):
            be_score += 0.5
            be_detail.append(f"{dom}: scaffold")
        else:
            be_detail.append(f"{dom}: missing")
    be_n = len(module.get("backend", []))

    # frontend: each [app, prefix] pair scores 1 when a route file exists under it
    fe_score, fe_detail = 0.0, []
    for app, prefix in module.get("frontend", []):
        directory = paths["frontendRoutes"].replace("{app}", app)
        files = [f for f in tree.glob_prefix(directory, prefix) if cutoff is None or present(f)]
        if files:
            fe_score += 1
            fe_detail.append(f"{app}/{prefix} ({len(files)})")
        else:
            fe_detail.append(f"{app}/{prefix}: missing")
    fe_n = len(module.get("frontend", []))

    # connection: hook file exists (0.5) and one of its exported useX hooks is used from the module's apps (1)
    cx_score, cx_detail = 0.0, []
    apps = sorted({app for app, _ in module.get("frontend", [])})
    for hook in module.get("hooks", []):
        hook_file = f"{paths['hooks']}/{hook}.ts"
        if not present(hook_file):
            cx_detail.append(f"{hook}: no hook")
            continue
        if cutoff is None:
            names = re.findall(r"export\s+(?:function|const)\s+(use\w+)", tree.read(hook_file))
            used = False
            if names:
                pattern = r"\b(" + "|".join(names) + r")\b"
                for app in apps:
                    if tree.grep_files(pattern, paths["frontendSrc"].replace("{app}", app)):
                        used = True
                        break
            used_now[hook] = used
        else:
            used = bool(used_now.get(hook, False))
        if used:
            cx_score += 1
            cx_detail.append(f"{hook}: wired")
        else:
            cx_score += 0.5
            cx_detail.append(f"{hook}: hook only")
    cx_n = len(module.get("hooks", []))

    def cell(score: float, n: int, detail: list[str]) -> dict:
        ratio = (score / n) if n else None
        state = "n/a" if n == 0 else "done" if ratio >= 0.999 else "partial" if ratio > 0 else "none"
        return {"ratio": None if ratio is None else round(ratio, 3), "state": state, "detail": detail}

    return {"frontend": cell(fe_score, fe_n, fe_detail), "backend": cell(be_score, be_n, be_detail),
            "connection": cell(cx_score, cx_n, cx_detail)}


def load_probes(name: str | None) -> dict | None:
    if not name:
        return None
    for d in MODULES_DIRS:
        p = d / f"{name}.json"
        if p.exists():
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    log(f"module probes '{name}' not found in {[str(d) for d in MODULES_DIRS]}")
    return None


def default_branch(entry: dict, gh: GitHub, full: str) -> str:
    if not entry.get("_default_branch"):
        entry["_default_branch"] = entry.get("defaultBranch") or gh.get(f"repos/{full}").get("default_branch") or "main"
    return entry["_default_branch"]


WRITE_LABELS = True  # --no-write turns the label pass into a read-only check
MARK_MERGED_DONE = False  # --mark-merged-done: one-off backfill (the repository key `markMergedDone` does it every run); never closes an issue

LABEL_DEFAULTS = {
    "qa-passed": ("0E8A16", "Passed QA and ready to merge"),
    "done": ("1D76DB", "Passed QA and merged to main"),
}


def ensure_labels(gh: GitHub, full: str, names: list[str], warnings: list[str]) -> None:
    """Create the status labels a repository's config relies on, so the report never reads a label that does not exist."""
    try:
        have = {l["name"] for l in gh.paginate(f"repos/{full}/labels")}
    except RuntimeError as e:
        warnings.append(f"could not list labels ({e})")
        return
    for name in names:
        if name in have:
            continue
        color, desc = LABEL_DEFAULTS.get(name, ("ededed", "Progress-tracker status label"))
        if not gh.gh:
            warnings.append(f"label '{name}' is missing and `gh` is not installed to create it")
            continue
        r = subprocess.run([gh.gh, "label", "create", name, "-R", full, "--color", color, "--description", desc],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0:
            log(f"{full}: created label '{name}'")
        else:
            warnings.append(f"label '{name}' is missing and could not be created: {r.stderr.strip()[:120]}")


def apply_label(gh: GitHub, full: str, issue: dict, name: str, warnings: list[str]) -> bool:
    """Put `name` on the issue (and on the in-memory copy, so this run's report already reflects it)."""
    if not WRITE_LABELS or not gh.gh:
        return False
    r = subprocess.run([gh.gh, "issue", "edit", str(issue["number"]), "-R", full, "--add-label", name],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    time.sleep(0.25)
    if r.returncode != 0:
        warnings.append(f"could not label #{issue['number']} '{name}': {r.stderr.strip()[:100]}")
        return False
    issue.setdefault("labels", []).append({"name": name})
    return True


def pr_file_names(gh: "GitHub", full: str, pr: dict, store: dict | None = None, read: bool = True) -> list[str] | None:
    """The files a PR changed; None when GitHub would not say. One call per PR, so with a store the list is kept
    until the PR next changes (a merged PR never does, so it is read once)."""
    key, seen = str(pr["number"]), pr.get("merged_at") or pr.get("updated_at")
    saved = store.setdefault("pr_files", {}) if store is not None else {}
    hit = saved.get(key)
    if hit and hit["seen"] == seen:
        return hit["files"]
    if not read:
        return None
    try:
        got = gh.get(f"repos/{full}/pulls/{pr['number']}/files?per_page=100")
    except RuntimeError:
        return None
    names = [f.get("filename", "") for f in got] if isinstance(got, list) else []
    saved[key] = {"seen": seen, "files": names}
    return names


def label_applied_at(gh: GitHub, full: str, issue: dict, names: set[str], store: dict | None = None) -> dt.datetime | None:
    """When one of `names` was last applied to the issue (falls back to the issue's updated_at).

    One GitHub call per issue, so with a store the answer is kept until the issue next changes."""
    key, seen = str(issue["number"]), [issue.get("updated_at"), sorted(names)]
    hit = (store or {}).get("label_at", {}).get(key)
    if hit and hit["seen"] == seen:
        return parse_ts(hit["at"])
    events = gh.paginate(f"repos/{full}/issues/{issue['number']}/events")
    stamps = [parse_ts(e.get("created_at")) for e in events
              if e.get("event") == "labeled" and (e.get("label") or {}).get("name") in names]
    at = max((x for x in stamps if x), default=None) or parse_ts(issue.get("updated_at"))
    if store is not None:
        store["label_at"][key] = {"seen": seen, "at": at.strftime(TS) if at else None}
    return at


_STOP = set("""the and for with that this from into over when then than are was were will not but has have had its our out
 all any can per via use used using new add adds added make makes made fix fixes fixed update updates build builds
 test tests testing issue issues story pull request merge merged branch commit round lane wave phase part epic
 page screen""".split())


def _tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z][a-z0-9]{2,}", (text or "").lower()):
        if w in _STOP:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def infer_pr_links(prs: list[dict], issues: list[dict], min_score: float = 0.35, margin: float = 1.4) -> dict[int, tuple[int, float, str]]:
    """Link pull requests that name no issue to the tracked issue they are about, by topic.

    Epics (label `epic`) are never a target.
    1. A requirement id that opens an issue's title (`TH-230 — ...`, `ESS-9.41.16 · ...`) and appears in the PR text is a certain
       match. An id merely mentioned inside a title (`... (D-013)`) is a reference, not the requirement, and is ignored.
    2. Otherwise cosine similarity over tf-idf of the PR's title/body against each issue's title/body; the best issue wins
       when it scores at least `min_score` and beats the runner-up by `margin`. One issue per PR.
    Returns {pr_number: (issue_number, score, "id" | "topic")}. Nothing here is written back to GitHub."""
    import math
    issues = [i for i in issues if "epic" not in {(l["name"] if isinstance(l, dict) else str(l)).lower() for l in i.get("labels", [])}
              and not re.search(r"\bEPIC\b", i.get("title") or "")]
    docs = {("i", i["number"]): _tokens((i.get("title") or "") + " " + (i.get("title") or "") + " " + (i.get("body") or "")[:1500]) for i in issues}
    pdocs = {("p", p["number"]): _tokens((p.get("title") or "") + " " + (p.get("title") or "") + " " + (p.get("body") or "")[:2000]) for p in prs}
    df: collections.Counter = collections.Counter()
    for toks in list(docs.values()) + list(pdocs.values()):
        df.update(set(toks))
    n_docs = max(1, len(docs) + len(pdocs))
    idf = {w: math.log((n_docs + 1) / (c + 1)) + 1 for w, c in df.items() if c <= 0.4 * n_docs}

    def vec(toks: list[str]) -> dict[str, float]:
        tf = collections.Counter(t for t in toks if t in idf)
        v = {w: (1 + math.log(c)) * idf[w] for w, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {w: x / norm for w, x in v.items()}

    ivec = {k: vec(t) for k, t in docs.items()}
    lead_re = re.compile(r"^\W*\[?([A-Z][A-Z0-9]{0,5}-\d+(?:\.\d+)*)")
    by_id: dict[str, list[int]] = {}
    for i in issues:
        m = lead_re.match(i.get("title") or "")
        if m:
            by_id.setdefault(m.group(1), []).append(i["number"])
    out: dict[int, tuple[int, float, str]] = {}
    for p in prs:
        text = (p.get("title") or "") + "\n" + (p.get("body") or "")
        hits = sorted({n for token, nums in by_id.items() if len(nums) == 1
                       and re.search(r"(?<![A-Za-z0-9.-])" + re.escape(token) + r"(?![A-Za-z0-9-]|\.\d)", text) for n in nums})
        if hits:
            out[p["number"]] = (hits[0], 1.0, "id")
            continue
        pv = vec(pdocs[("p", p["number"])])
        scored = sorted(((sum(w * iv.get(t, 0.0) for t, w in pv.items()), k[1]) for k, iv in ivec.items()), reverse=True)
        if scored and scored[0][0] >= min_score and (len(scored) < 2 or scored[0][0] >= margin * scored[1][0]):
            out[p["number"]] = (scored[0][1], round(scored[0][0], 3), "topic")
    return out


class PathRules:
    """Module placement from a probes file whose modules carry `match` globs (repo-relative paths) and `keywords`.

    A path belongs to the module whose matching glob has the longest literal part. Screen names under `/screens/`
    become keywords on their own, so an issue called "gift-redeem: ..." lands where the gift-redeem screen lives."""

    def __init__(self, probes: dict) -> None:
        self.rules: list[tuple[int, str, str]] = []
        self.keywords: dict[str, set[str]] = {}
        for m in probes.get("modules", []):
            kws = {k.lower() for k in m.get("keywords", [])}
            for g in m.get("match", []):
                self.rules.append((len(g.replace("*", "")), g, m["id"]))
                if "/screens/" in g:
                    token = g.rsplit("/screens/", 1)[1].rstrip("*").rstrip("/")
                    if len(token) >= 5:
                        kws.add(token.lower())
            self.keywords[m["id"]] = kws
        self.rules.sort(key=lambda r: -r[0])

    def __bool__(self) -> bool:
        return bool(self.rules)

    def for_path(self, path: str) -> str | None:
        for _, glob, mid in self.rules:
            if fnmatch.fnmatchcase(path, glob):
                return mid
        return None

    def for_files(self, paths: list[str]) -> str | None:
        return _plurality([m for m in (self.for_path(f) for f in paths) if m])

    def for_text(self, text: str) -> str | None:
        text = text.lower()
        scores = {mid: sum(1 for k in kws if k in text) for mid, kws in self.keywords.items()}
        return _plurality([mid for mid, n in scores.items() for _ in range(n)])


def _plurality(votes: list[str]) -> str | None:
    """The single most common value, or None on an empty list or a tie."""
    if not votes:
        return None
    top = collections.Counter(votes).most_common(2)
    return top[0][0] if len(top) == 1 or top[0][1] > top[1][1] else None


def label_pr_modules(entry: dict, gh: "GitHub", full: str, prs: list[dict], resolver: "ModuleResolver",
                     pr_mods: dict[int, list[str]], warnings: list[str], known: set[str] | None = None, limit: int = 300) -> int:
    """Write the module label (`moduleLabelFormat`) on pull requests whose single module the report already infers
    (module mention, referenced issue, commit scope, or file rules) but that carry no module label yet, so the
    placement is permanent on GitHub and not re-derived on every run. Label-sourced repositories only; at most
    `limit` pull requests per run so a first run on a big repository stays gentle."""
    fmt = entry.get("moduleLabelFormat")
    if not (fmt and resolver.source == "labels" and WRITE_LABELS and entry.get("manageLabels", True) and gh.gh):
        return 0
    done = 0
    for p in prs:
        if done >= limit:
            break
        if p.get("state") != "open" and not p.get("merged_at"):
            continue
        mods = pr_mods.get(p["number"]) or []
        if len(mods) != 1 or resolver.from_labels(label_names(p)) or (known and mods[0] not in known):
            continue
        digits = re.search(r"(\d+)$", mods[0])
        if not digits:
            continue
        name = fmt.format(n=int(digits.group(1)))
        r = subprocess.run([gh.gh, "pr", "edit", str(p["number"]), "-R", full, "--add-label", name],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        time.sleep(0.25)
        if r.returncode != 0:
            warnings.append(f"could not label PR #{p['number']} '{name}': {r.stderr.strip()[:100]}")
            continue
        p.setdefault("labels", []).append({"name": name})
        done += 1
    if done:
        log(f"{full}: labelled {done} pull request(s) with their module")
    return done


def label_foundation_prs(entry: dict, gh: "GitHub", full: str, prs: list[dict], targets: set[int],
                         resolver: "ModuleResolver", warnings: list[str], limit: int) -> int:
    """Write the M00 label (`moduleLabelFormat` at 0, e.g. `m00`) on merged pull requests that name no tracked issue and
    carry no module label, so their place under M00 is permanent on GitHub. A PR that already has a module label keeps it.
    Stops at the first failure (a missing `m00` label would otherwise warn once per pull request)."""
    fmt = entry.get("moduleLabelFormat")
    if not (fmt and resolver.source == "labels" and WRITE_LABELS and entry.get("manageLabels", True) and gh.gh):
        return 0
    name = fmt.format(n=0)
    done = 0
    for p in prs:
        if done >= limit:
            break
        if p["number"] not in targets or not p.get("merged_at") or resolver.from_labels(label_names(p)):
            continue
        r = subprocess.run([gh.gh, "pr", "edit", str(p["number"]), "-R", full, "--add-label", name],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        time.sleep(0.25)
        if r.returncode != 0:
            warnings.append(f"could not label PR #{p['number']} '{name}' (stopped labelling the rest): {r.stderr.strip()[:100]}")
            break
        p.setdefault("labels", []).append({"name": name})
        done += 1
    if done:
        log(f"{full}: labelled {done} unlinked pull request(s) '{name}'")
    return done


def assign_modules(entry: dict, gh: GitHub, full: str, issues: list[dict], resolver: "ModuleResolver",
                   prs_for: dict[int, list[dict]], domain_to_module: dict[str, str],
                   module_names: dict[str, str], warnings: list[str],
                   pr_mods: dict[int, list[str]] | None = None, rules: "PathRules | None" = None) -> None:
    """Give every tracked issue without a module one, inferred in this order: a module mention in its title or body;
    the module of the merged pull request(s) that name it; the module that owns the files those pull requests changed.
    A label-sourced repository with `moduleLabelFormat` (for example `m{n:02d}`) also gets the label written on the
    issue; an epic-sourced one keeps the inferred module for the report only. What cannot be inferred is listed."""
    module_ids = set(module_names) | {m for v in resolver.by_issue.values() for m in v}
    by_number = {i["number"]: i for i in issues}
    todo = sorted(n for n, it in by_number.items() if resolver.is_tracked(it) and not resolver.by_issue.get(n))
    fmt = entry.get("moduleLabelFormat")
    writing = bool(fmt) and resolver.source == "labels" and WRITE_LABELS and entry.get("manageLabels", True)
    assigned: dict[int, str] = {}
    for n in todo:
        it = by_number[n]
        text_mods = [m for m in resolver.from_text((it.get("title") or "") + "\n" + (it.get("body") or "")) if m in module_ids]
        mid = text_mods[0] if len(text_mods) == 1 else None
        if mid is None:
            mid = _plurality([m for p in prs_for.get(n, [])
                              for m in (pr_mods[p["number"]] if pr_mods is not None and p["number"] in pr_mods
                                        else attribute_pr(p, resolver, domain_to_module)) if m in module_ids])
        if mid is None and rules:
            mid = rules.for_text((it.get("title") or "") + "\n" + (it.get("body") or ""))
        if mid is None and domain_to_module:
            votes = []
            for p in prs_for.get(n, [])[:3]:
                try:
                    files = gh.get(f"repos/{full}/pulls/{p['number']}/files?per_page=100")
                except RuntimeError:
                    continue
                for f in files if isinstance(files, list) else []:
                    votes += [domain_to_module[seg] for seg in f.get("filename", "").split("/") if seg in domain_to_module]
            mid = _plurality(votes)
        if mid is None:
            continue
        resolver.by_issue[n] = [mid]
        assigned[n] = mid
        if writing:
            digits = re.search(r"(\d+)$", mid)
            if digits:
                apply_label(gh, full, it, fmt.format(n=int(digits.group(1))), warnings)
    if assigned:
        log(f"{full}: assigned a module to {len(assigned)} issue(s)" + (" and labelled them" if writing else " (report only)"))
    left = [n for n in todo if n not in assigned]
    if left and writing and entry.get("labelFoundation"):
        name, limit, done = fmt.format(n=0), int(entry.get("labelCap") or 300), 0
        for n in left:
            if done >= limit or not apply_label(gh, full, by_number[n], name, warnings):
                break
            done += 1
        log(f"{full}: labelled {done} of {len(left)} module-less issue(s) '{name}'")
    if left:
        note = (f"{len(left)} tracked issue(s) have no module and none could be inferred (counted under M00): "
                + ", ".join(f"#{n}" for n in left[:15]) + (" ..." if len(left) > 15 else ""))
        # unattributed work is expected (unattributedIsExpected, or foundationForUnlinkedPrs): nothing left to act on
        if entry.get("unattributedIsExpected") or entry.get("foundationForUnlinkedPrs") or entry.get("labelFoundation"):
            log(f"{full}: {note}")
        else:
            warnings.append(note)


PLANNED_LINE = re.compile(r"^\s*Planned:\s*(\d{4}-\d{2}-\d{2})\s*$", re.M)
BUILT_BY_LINE = re.compile(r"^\s*Built by:\s*((?:#\d+[\s,;]*(?:and\s*)?)+)", re.M)


def backdate_and_backlink(issues: list[dict], prs: list[dict]) -> None:
    """Two optional lines in an issue body, for requirements filed after their work began (a plan's items, a backfill).

    `Planned: 2026-09-22` counts the issue as filed on that date when it is earlier than `created_at`, so the 1-day and
    7-day bars include it. `Built by: #911, #914` counts those pull requests as naming the issue, as if each said
    `Ref #N`, so started and done take the pull requests' own dates rather than the day the issue was filed."""
    by_pr = {p["number"]: p for p in prs}
    for it in issues:
        body = it.get("body") or ""
        m = PLANNED_LINE.search(body)
        if m and m.group(1) + "T00:00:00Z" < (it.get("created_at") or "9999"):
            it["created_at"] = m.group(1) + "T00:00:00Z"
        m = BUILT_BY_LINE.search(body)
        for n in (re.findall(r"#(\d+)", m.group(1)) if m else []):
            p = by_pr.get(int(n))
            if p is not None:
                p["body"] = (p.get("body") or "") + f"\nRef #{it['number']}"


def analyze_repo(entry: dict, gh: GitHub, now: dt.datetime, allow_clone: bool, store: dict | None = None) -> dict:
    """`store` (see load_store) makes the run incremental; without one, everything is fetched."""
    full = entry["repo"]
    probes = load_probes(entry.get("modules"))
    warnings: list[str] = []

    if store is None:
        store = load_store(full, fresh=True)
    log(f"{full}: fetching issues and pull requests" + (f" changed since {store['synced']}" if store.get("synced") else " (first run: all of them)"))
    ni, np_ = sync_issues(gh, full, store), sync_prs(gh, full, store)
    log(f"{full}: read {ni} issue(s) and {np_} pull request(s) from GitHub")
    # copies: the passes below edit issues and pull requests in place, and the store must keep what GitHub said
    issues = copy.deepcopy(sorted(store["issues"].values(), key=lambda i: i["number"]))
    prs = copy.deepcopy(sorted(store["prs"].values(), key=lambda p: p["number"]))
    log(f"{full}: {len(issues)} issues, {len(prs)} pull requests")

    # every repository gets the same status labels unless it sets either list (an empty list opts out)
    qa_labels = set(entry["qaLabels"] if "qaLabels" in entry else ["qa-passed"])
    done_labels = set(entry["doneLabels"] if "doneLabels" in entry else ["done"])
    if (qa_labels or done_labels) and entry.get("manageLabels", True) and WRITE_LABELS:
        ensure_labels(gh, full, sorted(qa_labels | done_labels), warnings)

    backdate_and_backlink(issues, prs)
    resolver = ModuleResolver(entry, issues, full)
    domain_to_module: dict[str, str] = {}
    module_names: dict[str, str] = dict(resolver.names)
    has_probes = bool(probes and probes.get("code", True) and probes.get("paths"))
    if probes:
        for m in probes["modules"]:
            module_names.setdefault(m["id"], html.unescape(m["name"]))
            for d in m.get("backend", []) + m.get("hooks", []):
                domain_to_module.setdefault(d.split("/")[-1], m["id"])
    label_module_names = names_from_labels(gh, full, resolver, warnings)

    # pull requests
    merged = [p for p in prs if p.get("merged_at")]
    ref_rule = entry.get("issueRefRule") or "keyword"
    # `issueAliases` lets work name a requirement by a plan's own numbering: {"mention": "\\bAT-(\\d+)(?:\\s*(?:-|to)\\s*(?:AT-)?(\\d+))?",
    # "title": "^AT-(\\d+)\\b"} reads "AT-59" or "AT-51 to AT-54" as naming the issues titled "AT-59: ..." and so on
    aliases = entry.get("issueAliases") or {}
    alias_of: dict[int, int] = {}
    if aliases:
        title_re = re.compile(aliases["title"], re.I)
        for it in issues:
            m = title_re.match(it.get("title") or "")
            if m:
                alias_of[int(m.group(1))] = it["number"]
    mention_re = re.compile(aliases["mention"], re.I) if alias_of else None

    def refs_in(title: str, body: str) -> set[int]:
        out = issue_refs(title, body, ref_rule)
        if mention_re:
            for m in mention_re.finditer(title + "\n" + body):
                lo = int(m.group(1))
                hi = int(m.group(2)) if m.re.groups >= 2 and m.group(2) else lo
                out.update(alias_of[k] for k in range(lo, min(max(hi, lo), lo + 50) + 1) if k in alias_of)  # ponytail: a range spans at most 50
        return out

    # defect and CI pull requests are not build work: they appear in no PR count or list. One that names a tracked
    # requirement still shows that requirement was worked on, so the requirement bars do not move because of this.
    issue_by_number = {i["number"]: i for i in issues}
    build_pr = {p["number"] for p in prs if is_requirement_pr(
        p, [issue_by_number[n] for n in refs_in(p.get("title") or "", p.get("body") or "") if n in issue_by_number], resolver.is_requirement)}
    not_req_issues = sum(1 for i in issues if not_requirement(i))
    log(f"{full}: left out {len(prs) - len(build_pr)} defect / CI pull request(s) and {not_req_issues} defect / CI issue(s) (not requirements)")

    pr_merge: dict[int, dt.datetime] = {}
    unlinked = 0
    prs_for: dict[int, list[dict]] = {}
    for p in merged:
        t = parse_ts(p["merged_at"])
        refs = [n for n in refs_in(p.get("title") or "", p.get("body") or "") if n in resolver.by_issue]
        unlinked += not refs and p["number"] in build_pr
        for n in refs:
            prs_for.setdefault(n, []).append(p)
            if t is not None and (n not in pr_merge or t < pr_merge[n]):
                pr_merge[n] = t
    pr_start: dict[int, dt.datetime] = {}
    for p in prs:
        if p.get("state") == "open" or p.get("merged_at"):
            t0 = parse_ts(p.get("created_at"))
            for n in refs_in(p.get("title") or "", p.get("body") or ""):
                if n in resolver.by_issue and t0 is not None and (n not in pr_start or t0 < pr_start[n]):
                    pr_start[n] = t0
    inferred: list[dict] = []
    if entry.get("inferPrLinks"):
        tracked_issues = [i for i in issues if resolver.is_requirement(i)]
        tracked_nums = {i["number"] for i in tracked_issues}
        named = lambda p: [n for n in refs_in(p.get("title") or "", p.get("body") or "") if n in tracked_nums]  # noqa: E731
        unnamed = [p for p in prs if (p.get("merged_at") or p.get("state") == "open") and not named(p) and p["number"] in build_pr]
        for pn, (n, score, how) in infer_pr_links(unnamed, tracked_issues).items():
            p = next(q for q in unnamed if q["number"] == pn)
            inferred.append({"pr": pn, "pr_title": p.get("title"), "issue": n, "issue_title": next(i for i in issues if i["number"] == n).get("title"),
                             "score": score, "how": how, "merged": bool(p.get("merged_at"))})
            prs_for.setdefault(n, []).append(p)
            if p.get("merged_at"):
                t = parse_ts(p["merged_at"])
                if t is not None and (n not in pr_merge or t < pr_merge[n]):
                    pr_merge[n] = t
                unlinked -= 1
            t0 = parse_ts(p.get("created_at"))
            if t0 is not None and (n not in pr_start or t0 < pr_start[n]):
                pr_start[n] = t0
        if inferred:
            warnings.append(f"{len(inferred)} PR(s) were linked to an issue by topic, not by name (inferred; see inferred-links.csv): "
                            f"{sum(1 for x in inferred if x['how'] == 'id')} by requirement id, {sum(1 for x in inferred if x['how'] == 'topic')} by wording")
    merged_for: dict[int, dt.datetime] = {}
    closed_for: dict[int, dt.datetime] = {}  # the same issues, dated by when they were closed or labelled done
    merged_commit: dict[int, dt.datetime] = {}

    # optional third signal: a commit on the default branch that cites the issue (`Ref #68`)
    if entry.get("doneFromCommits", True):
        lookback = int(entry.get("commitLookbackDays") or 180)
        since = (now - dt.timedelta(days=lookback)).strftime("%Y-%m-%dT%H:%M:%SZ")
        branch = default_branch(entry, gh, full)
        log(f"{full}: scanning commits on {branch} since {since[:10]} for issue references")
        commits = sync_commits(gh, full, store, branch, now - dt.timedelta(days=lookback))
        for c in commits:
            t = parse_ts(((c.get("commit") or {}).get("committer") or {}).get("date"))
            message = (c.get("commit") or {}).get("message") or ""
            subject, _, rest = message.partition("\n")
            for n in refs_in(subject, rest):
                if n in resolver.by_issue and t is not None and (n not in merged_commit or t < merged_commit[n]):
                    merged_commit[n] = t

    # What "done" means: merged work AND marked done. Merged work is a merged PR that names the issue, or (with
    # doneFromCommits, the default) a commit on the default branch that cites it. Marked done is the issue being
    # closed or carrying a done label. `qaLabels` + merged work earns the done label, which the pass below applies.
    merged_work: dict[int, dt.datetime] = dict(pr_merge)
    for n, t in merged_commit.items():
        if n not in merged_work or t < merged_work[n]:
            merged_work[n] = t
    labelled: list[int] = []
    by_number = {i["number"]: i for i in issues}
    dated = [it for n, it in by_number.items()
             if n in resolver.by_issue and n in merged_work and done_labels & set(label_names(it))]
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:  # one call each: look the dates up side by side
        list(pool.map(lambda it: label_applied_at(gh, full, it, done_labels, store), dated))
    for n, it in by_number.items():
        if n not in resolver.by_issue or n not in merged_work:
            continue
        names = set(label_names(it))
        if (done_labels and not done_labels & names and entry.get("manageLabels", True)
                and (MARK_MERGED_DONE or entry.get("markMergedDone") or qa_labels & names)):
            if apply_label(gh, full, it, sorted(done_labels)[0], warnings):
                labelled.append(n)
                names = set(label_names(it))
        marked = []
        if it.get("state") == "closed" and it.get("state_reason") not in ("not_planned", "duplicate"):
            marked.append(parse_ts(it.get("closed_at")))
        if done_labels & names:
            marked.append(label_applied_at(gh, full, it, done_labels, store) if n not in labelled else now)
        marked = [x for x in marked if x]
        if marked:
            # dated by the earlier of the merge and the mark: a label added late (a backfill, a CI rollout) must not
            # make old work look like it finished today
            merged_for[n] = min(merged_work[n], min(marked))
            # done by close date: the day the issue was closed (or, when still open, labelled done), and not before
            # its work merged; this is what moves on a busy day of closing requirements whose PRs opened weeks ago
            closed_for[n] = max(merged_work[n], marked[0])
    # `closedCountsAsDone` (default on): a requirement closed as completed is done even when no PR or commit named it
    if entry.get("closedCountsAsDone", True):
        for n, it in by_number.items():
            if (n in merged_for or not resolver.is_tracked(it) or it.get("state") != "closed"
                    or it.get("state_reason") in ("not_planned", "duplicate")):
                continue
            t = parse_ts(it.get("closed_at"))
            if t is not None:
                merged_for[n] = closed_for[n] = t
    if labelled:
        log(f"{full}: labelled done: " + ", ".join(f"#{n}" for n in labelled))
    waiting = sorted(n for n, it in by_number.items() if waits_on_partner(it) and resolver.is_requirement(it))
    if waiting:
        warnings.append(f"{len(waiting)} open requirement(s) that rely on an outside partner are not counted: "
                        + ", ".join(f"#{n}" for n in waiting))
    stuck = sorted(n for n in merged_work if n in by_number and n not in merged_for and resolver.is_tracked(by_number[n])
                   and by_number[n].get("state_reason") not in ("not_planned", "duplicate"))
    if stuck:
        warnings.append(f"{len(stuck)} issue(s) have merged work but are not closed or labelled done: "
                        + ", ".join(f"#{n}" for n in stuck[:15]) + (" ..." if len(stuck) > 15 else ""))
    if unlinked and entry.get("foundationForUnlinkedPrs"):
        log(f"{full}: {unlinked} merged PR(s) name no tracked issue (counted under {FOUNDATION})")
    elif unlinked and entry.get("unattributedIsExpected"):
        log(f"{full}: {unlinked} merged PR(s) name no tracked issue (placed by the files they change)")
    elif unlinked:
        warnings.append(f"{unlinked} merged PR(s) name no tracked issue (start a body line with 'Ref #N', or write 'No requirement')")

    # started = a PR opened or merged that names the requirement; commits on the default branch count only when
    # `startedFromCommits` is set (work that lands without a PR)
    started_for: dict[int, dt.datetime] = dict(pr_start)
    if entry.get("startedFromCommits"):
        for n, t in merged_commit.items():
            if n not in started_for or t < started_for[n]:
                started_for[n] = t
    rules = PathRules(probes) if probes else None
    pr_file_mod: dict[int, str] = {}
    if rules:
        unread = 0
        # defect / CI PRs are left out of every count, so their files are never read
        for p in prs:
            if p["number"] in build_pr and (p.get("state") == "open" or p.get("merged_at")):
                names = pr_file_names(gh, full, p, store, read=not unread)  # after one failure, saved lists only
                if names is None:
                    unread += 1
                    continue
                mid = rules.for_files(names)
                if mid:
                    pr_file_mod[p["number"]] = mid
        if unread:
            warnings.append(f"GitHub did not return the changed files of {unread} pull request(s) (often its hourly limit); "
                            "they are placed in a module by title and labels only. Run again later to fill them in.")
    pr_mods = {p["number"]: attribute_pr(p, resolver, domain_to_module) or ([pr_file_mod[p["number"]]] if p["number"] in pr_file_mod else [])
               for p in prs}
    assign_modules(entry, gh, full, issues, resolver, prs_for, domain_to_module, module_names, warnings, pr_mods, rules)
    # with `foundationForUnlinkedPrs`, a PR that builds no tracked requirement (by name, or by inference when
    # inferPrLinks is on) is counted under M00 rather than placed in a module by its files or wording
    if entry.get("foundationForUnlinkedPrs"):
        linked_prs = {p["number"] for ps in prs_for.values() for p in ps}
        linked_prs |= {p["number"] for p in prs
                       if any(n in by_number and resolver.is_requirement(by_number[n])
                              for n in refs_in(p.get("title") or "", p.get("body") or ""))}
        moved = 0
        for p in prs:
            if p["number"] not in linked_prs and pr_mods.get(p["number"]):
                pr_mods[p["number"]] = []
                moved += 1
        if moved:
            log(f"{full}: counted {moved} PR(s) that name no tracked issue under {FOUNDATION}")
        unlinked_prs = {p["number"] for p in prs if p["number"] not in linked_prs}

    # one shared per-run cap (`labelCap`, default 300) for pull-request labels; a labelled PR is skipped next run
    cap = int(entry.get("labelCap") or 300)
    cap -= label_pr_modules(entry, gh, full, prs, resolver, pr_mods, warnings, set(module_names), cap)
    if entry.get("foundationForUnlinkedPrs"):
        label_foundation_prs(entry, gh, full, prs, unlinked_prs, resolver, warnings, max(cap, 0))

    tz = entry.get("timezone") or DEFAULT_TZ
    week_start = window_start(now, 7, tz)
    points = {"now": now, "day": now - DAY, "week": week_start, "two_weeks": window_start(week_start, 7, tz)}
    counts = {k: issue_counts(issues, t, resolver, merged_for, strict=True, started_for=started_for) for k, t in points.items()}
    closed_counts = {k: issue_counts(issues, points[k], resolver, closed_for, strict=True) for k in ("now", "day")}

    open_prs = [p for p in prs if p.get("state") == "open" and p["number"] in build_pr]

    def merged_between(a: dt.datetime, b: dt.datetime, module: str | None = None) -> int:
        n = 0
        for p in merged:
            t = parse_ts(p["merged_at"])
            if t is None or not (a < t <= b) or p["number"] not in build_pr:
                continue
            if module is None or module in pr_mods[p["number"]] or (module == FOUNDATION and not pr_mods[p["number"]]):
                n += 1
        return n

    # code columns
    tree = None
    if has_probes:
        checkout = locate_checkout(full, allow_clone, entry.get("localPath"))
        if checkout is None:
            warnings.append("no local checkout available; frontend/backend/connection columns skipped")
        else:
            ensure_history(checkout)
            tree = Tree(checkout, default_branch(entry, gh, full))

    all_ids = set(counts["now"]) | set(module_names)
    # merged pull requests no module claims are real work: give them a row rather than dropping them from the table
    if any(not pr_mods[p["number"]] for p in merged if p["number"] in build_pr):
        all_ids.add(FOUNDATION)
    # curated names (epics, then the probes file) win; a label description names only modules already in the table
    for mid in all_ids:
        if module_names.get(mid, mid) in ("", mid) and mid in label_module_names:
            module_names[mid] = label_module_names[mid]
    unnamed = sorted((m for m in all_ids if m != FOUNDATION and module_names.get(m, m) in ("", m)), key=sort_key)
    if unnamed:
        warnings.append(f"modules with no name: {', '.join(unnamed)} (give the module label a description, "
                        f"such as '{unnamed[0]} <name>', or add the name to the module probes file)")
    rows = []
    for mid in sorted(all_ids, key=sort_key):
        empty = {"total": 0, "closed": 0, "done": 0, "started": 0}
        c_now, c_day, c_week = (counts[k].get(mid, empty) for k in ("now", "day", "week"))
        # the meter is the share of requirements with a PR started; done (merged and marked) is its own figure
        p_now, p_day, p_week = (pct(c["started"], c["total"]) for c in (c_now, c_day, c_week))
        k_now, k_day = (closed_counts[k].get(mid, empty) for k in ("now", "day"))
        k_pnow, k_pday = pct(k_now["done"], k_now["total"]), pct(k_day["done"], k_day["total"])
        row = {
            "id": mid,
            "name": "Foundation / unattributed" if mid == FOUNDATION else module_names.get(mid, mid),
            "issues": {"total": c_now["total"], "closed": c_now["closed"], "done": c_now["done"],
                       "started": c_now["started"], "open": c_now["total"] - c_now["done"]},
            "week": {"started": c_week["started"], "done": c_week["done"], "total": c_week["total"]},
            "pct": p_now,
            "pct_week": p_week,
            "done_pct": pct(c_now["done"], c_now["total"]),
            "delta_day": None if p_now is None or p_day is None else round(p_now - p_day, 1),
            "delta_week": None if p_now is None or p_week is None else round(p_now - p_week, 1),
            "closed_day": c_now["started"] - c_day["started"],
            "closed_week": c_now["started"] - c_week["started"],
            "done_day": k_now["done"] - k_day["done"],
            "done_delta_day": None if k_pnow is None or k_pday is None else round(k_pnow - k_pday, 1),
            "prs_merged_day": merged_between(points["day"], now, mid),
            "prs_merged_week": merged_between(points["week"], now, mid),
            "prs_open": sum(1 for p in open_prs if mid in pr_mods[p["number"]] or (mid == FOUNDATION and not pr_mods[p["number"]])),
        }
        if tree and probes and mid != FOUNDATION:
            mod = next((m for m in probes["modules"] if m["id"] == mid), None)
            if mod:
                used_now: dict[str, bool] = {}
                row["code"] = code_status(tree, probes, mod, None, used_now)
                row["code_week"] = code_status(tree, probes, mod, points["week"], used_now)
        rows.append(row)

    def totals(c: dict[str, dict], key: str = "started") -> tuple[int, int]:
        return sum(v["total"] for v in c.values()), sum(v[key] for v in c.values())

    d_now = totals(counts["now"], "done")
    k_now, k_day = totals(closed_counts["now"], "done"), totals(closed_counts["day"], "done")
    k_pnow, k_pday = pct(k_now[1], k_now[0]), pct(k_day[1], k_day[0])
    t_now, t_day, t_week = totals(counts["now"]), totals(counts["day"]), totals(counts["week"])
    p_now, p_day, p_week = pct(t_now[1], t_now[0]), pct(t_day[1], t_day[0]), pct(t_week[1], t_week[0])
    m_day, m_week, m_prev_week = (merged_between(points["day"], now), merged_between(points["week"], now),
                                  merged_between(points["two_weeks"], points["week"]))
    closed_week = t_now[1] - t_week[1]
    closed_prev_week = t_week[1] - totals(counts["two_weeks"])[1]
    summary = {
        "issues_total": t_now[0], "issues_started": t_now[1], "issues_done": d_now[1],
        "done_pct": pct(d_now[1], d_now[0]), "issues_closed": t_now[1],
        "issues_closed_strict": sum(v["closed"] for v in counts["now"].values()), "pct": p_now,
        "delta_day": None if p_now is None or p_day is None else round(p_now - p_day, 1),
        "delta_week": None if p_now is None or p_week is None else round(p_now - p_week, 1),
        "closed_day": t_now[1] - t_day[1], "closed_week": closed_week, "closed_prev_week": closed_prev_week,  # started, not done
        "done_day": k_now[1] - k_day[1],
        "done_delta_day": None if k_pnow is None or k_pday is None else round(k_pnow - k_pday, 1),
        "prs_merged_day": m_day, "prs_merged_week": m_week, "prs_merged_prev_week": m_prev_week,
        "prs_open": len(open_prs),
        "prs_per_day_week": round(m_week / 7, 2),
        "pct_points_per_pr_week": None if not m_week or p_now is None or p_week is None else round((p_now - p_week) / m_week, 2),
        "issues_per_pr_week": None if not m_week else round(closed_week / m_week, 2),
    }
    return {"repo": full, "title": entry.get("title") or full, "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "closed_counts_as_done": bool(entry.get("closedCountsAsDone", True)), "has_code_columns": tree is not None, "warnings": warnings, "summary": summary, "modules": rows,
            "inferred_links": inferred,
            "window_start": points["week"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "merged_prs": [{"number": p["number"], "title": p.get("title"), "url": p.get("html_url"), "merged_at": p["merged_at"],
                            "modules": pr_mods[p["number"]] or [FOUNDATION]}
                           for p in sorted((q for q in merged if q["number"] in build_pr), key=lambda p: p["merged_at"])
                           if (parse_ts(p["merged_at"]) or now) > points["week"]]}


# ----------------------------------------------------------------------------- rendering

def fmt_pct(v: float | None) -> str:
    return "–" if v is None else f"{v:.1f}%"


def fmt_delta(v: float | None, unit: str = " pt") -> str:
    if v is None:
        return "–"
    if abs(v) < 0.05:
        return "0" + unit
    return f"{v:+.1f}{unit}"


def fmt_int_delta(v: int | None) -> str:
    return "–" if v is None else (f"+{v}" if v > 0 else str(v))


def fmt_done_day(m: dict) -> str:
    """Requirements done in the last 24h by close date, with the done-% points they moved."""
    n = m.get("done_day") or 0
    return "0" if not n else f"+{n} ({fmt_delta(m.get('done_delta_day'), '')})"


def render_markdown(report: dict, verbose: bool = False) -> str:
    """The chat summary: by default only each repository's module progress table; `verbose` adds the overall figures."""
    lines = [f"# Build progress — {report['date']}", ""]
    for r in report["repos"]:
        s = r["summary"]
        lines += [f"## {r['title']} (`{r['repo']}`)", ""]
        if verbose:
            lines += [
                f"- Overall: **{fmt_pct(s['pct'])} started** ({s['issues_started']}/{s['issues_total']} requirements have a PR started); "
                f"**{fmt_pct(s['done_pct'])} done** ({s['issues_done']}/{s['issues_total']} merged and marked done), "
                f"{fmt_delta(s['delta_day'])} vs yesterday, {fmt_delta(s['delta_week'])} vs last week",
                f"- Done in the last 24h by close date: {s.get('done_day', 0)} requirement(s), {fmt_delta(s.get('done_delta_day'))} done",
                f"- PRs merged: {s['prs_merged_day']} in the last 24h, {s['prs_merged_week']} in the last 7 days "
                f"(prev week {s['prs_merged_prev_week']}); {s['prs_open']} open",
                f"- Efficiency (7d): {s['prs_per_day_week']} PRs/day, "
                f"{s['pct_points_per_pr_week'] if s['pct_points_per_pr_week'] is not None else '–'} pt/PR, "
                f"{s['issues_per_pr_week'] if s['issues_per_pr_week'] is not None else '–'} issues/PR", ""]
        for w in r["warnings"]:
            lines.append(f"- Warning: {w}")
        hdr = "| Module | % started | Δ1d | Δ7d | Started/total | Done/total | Done 1d | PRs 7d | FE | BE | Wired |"
        lines += [hdr, "|---|---:|---:|---:|---:|---:|---:|---:|:--:|:--:|:--:|"]
        for m in r["modules"]:
            code = m.get("code") or {}
            cell = lambda k: {"done": "✓", "partial": "◐", "none": "✗", "n/a": "–"}.get(code.get(k, {}).get("state", "n/a"), "–")  # noqa: E731
            lines.append(f"| {m['id']} {m['name']} | {fmt_pct(m['pct'])} | {fmt_delta(m['delta_day'], '')} | "
                         f"{fmt_delta(m['delta_week'], '')} | {m['issues']['started']}/{m['issues']['total']} | "
                         f"{m['issues']['done']}/{m['issues']['total']} | {fmt_done_day(m)} | "
                         f"{m['prs_merged_week']} | {cell('frontend')} | {cell('backend')} | {cell('connection')} |")
        lines.append("")
    return "\n".join(lines)


def repo_slug(full: str) -> str:
    return page.slug(full)


def repo_page_title(r: dict) -> str:
    return f"{r['title']} build progress"


def load_notes(notes_dir: str | None) -> dict:
    """`<dir>/<repo slug>.json` per repository: the fact-checked week file (only `"checked": true` files render)."""
    out = {}
    for f in Path(notes_dir).glob("*.json") if notes_dir else []:
        try:
            out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            log(f"ignoring unreadable notes file {f}")
    return out


def write_pages(report: dict, out: Path, notes: dict, verbose: bool = False) -> list:
    """The overview page plus one standalone page per repository (20b9fd83: each can be shared on its own URL)."""
    (out / "report.html").write_text(page.render_html(report, "Build progress", notes, verbose), encoding="utf-8")
    pages = []
    for r in report["repos"]:
        d = out / "repos" / repo_slug(r["repo"])
        d.mkdir(parents=True, exist_ok=True)
        solo = {**report, "repos": [r], "failures": []}
        (d / "report.html").write_text(page.render_html(solo, repo_page_title(r), notes, verbose), encoding="utf-8")
        pages.append((repo_page_title(r), r["repo"], d / "report.html"))
    return pages


def cmd_render(args: argparse.Namespace) -> int:
    """Re-render the pages from an existing report.json, e.g. after the notes were drafted and fact-checked."""
    src = Path(args.json_file)
    report = json.loads(src.read_text(encoding="utf-8"))
    out = Path(args.out) if args.out else src.parent
    notes = load_notes(args.notes_dir)
    pages = write_pages(report, out, notes, args.verbose)
    if not args.out:  # the checked notes become what the next run's `notes-plan` carries forward
        PREV_NOTES.mkdir(parents=True, exist_ok=True)
        for slug, n in notes.items():
            if n.get("checked"):
                (PREV_NOTES / f"{slug}.json").write_text(json.dumps(n, indent=2), encoding="utf-8")
    print(f"html: {out / 'report.html'}")
    for t, repo, path in pages:
        print(f"repo-html: {repo} | {t} | {path}")
    return 0


PREV_NOTES = HOME / "out" / "latest" / "notes"


def plan_notes(merged_prs: list[dict], prev: dict | None) -> dict:
    """Split this window's pull requests into those the last checked notes already cover and those still to write up.

    A bullet is carried when every pull request it rests on is still in the window; one that lost any of them is
    dropped and its remaining pull requests go back on the to-do list. `recheck` names the modules that have both
    carried bullets and new pull requests: new work there can make an old sentence ("no screen yet") untrue."""
    merged = {f"PR #{p['number']}": p for p in merged_prs}
    prev = prev if prev and prev.get("checked") else {}
    carried: dict[str, list] = {}
    dropped = 0
    for mod, bullets in (prev.get("modules") or {}).items():
        for b in bullets:
            ev = b.get("evidence") or []
            if ev and all(x in merged for x in ev):
                carried.setdefault(mod, []).append({"text": b["text"], "evidence": ev})
            else:
                dropped += 1
    skipped = sorted(x for x in prev.get("skipped") or [] if x in merged)
    covered = {x for bs in carried.values() for b in bs for x in b["evidence"]} | set(skipped)
    todo = [p for k, p in merged.items() if k not in covered]
    touched = {m for p in todo for m in p.get("modules") or []}
    return {"carried": carried, "skipped": skipped, "dropped": dropped, "intro": prev.get("intro"), "coming": prev.get("coming") or [],
            "todo": [{"number": p["number"], "title": p.get("title"), "modules": p.get("modules") or []} for p in todo],
            "recheck": sorted(m for m in carried if m.split(" ")[0] in touched)}


def cmd_notes_plan(args: argparse.Namespace) -> int:
    """Write `<report dir>/notes/<slug>.plan.json` per repository: what to carry forward and what is new."""
    src = Path(args.json_file)
    report = json.loads(src.read_text(encoding="utf-8"))
    prev = load_notes(args.prev or str(PREV_NOTES))
    out = src.parent / "notes"
    out.mkdir(parents=True, exist_ok=True)
    for r in report["repos"]:
        slug = repo_slug(r["repo"])
        plan = plan_notes(r.get("merged_prs") or [], prev.get(slug))
        path = out / f"{slug}.plan.json"
        path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        kept = sum(len(b) for b in plan["carried"].values())
        if kept and not plan["todo"] and not plan["dropped"]:
            # nothing merged and nothing left the window since the notes were checked: they stand as they are
            (out / f"{slug}.json").write_text(json.dumps(
                {"intro": plan["intro"], "modules": plan["carried"], "coming": plan["coming"], "skipped": plan["skipped"],
                 "checked": True}, indent=2), encoding="utf-8")
            print(f"notes-plan: {r['repo']} | nothing new, {kept} checked bullet(s) carried as they are | {out / f'{slug}.json'}")
            continue
        print(f"notes-plan: {r['repo']} | {kept} bullet(s) carried, {plan['dropped']} dropped, "
              f"{len(plan['todo'])} pull request(s) to write up, {len(plan['recheck'])} module(s) to recheck | {path}")
    return 0


# ----------------------------------------------------------------------------- report command

def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config()
    former = former_names()
    only, skip = ({former.get(s.strip().lower(), s.strip()).lower() for s in (names or "").split(",") if s.strip()}
                  for names in (args.only, args.skip))
    repos = [r for r in cfg["repos"]
             if (r.get("enabled", True) or r["repo"].lower() in only)
             and (not only or r["repo"].lower() in only) and r["repo"].lower() not in skip]
    if not repos:
        log("no active repositories; use `repos add owner/repo` or `repos enable owner/repo`")
        return 1
    global WRITE_LABELS, MARK_MERGED_DONE
    WRITE_LABELS = not getattr(args, "no_write", False)
    MARK_MERGED_DONE = bool(getattr(args, "mark_merged_done", False))
    now = dt.datetime.now(UTC).replace(microsecond=0)
    gh = GitHub()
    results = []
    failures = []
    for entry in repos:
        store = load_store(entry["repo"], fresh=args.full)
        try:
            results.append(analyze_repo(entry, gh, now, allow_clone=not args.no_clone, store=store))
            store["synced"] = (now - OVERLAP).strftime(TS)  # only a run that finished moves the sync point
        except Exception as e:  # keep the other repos' report
            log(f"{entry['repo']}: FAILED: {e}")
            failures.append({"repo": entry["repo"], "error": str(e)})
        finally:
            save_store(entry["repo"], store)  # a failed run keeps what it did read, so the retry is shorter
    tz = cfg.get("timezone") or DEFAULT_TZ
    report = {"date": now.strftime("%Y-%m-%d"), "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "window": {"days": 7, "tz": tz, "start": window_start(now, 7, tz).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "end": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
              "repos": results, "failures": failures}
    out = Path(args.out) if args.out else HOME / "out" / report["date"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    links = [(r["repo"], x) for r in results for x in r.get("inferred_links", [])]
    if links:
        import csv
        with open(out / "inferred-links.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["repo", "pr", "pr_title", "issue", "issue_title", "how", "score", "merged"])
            for repo, x in links:
                w.writerow([repo, x["pr"], x["pr_title"], x["issue"], x["issue_title"], x["how"], x["score"], x["merged"]])
    pages = write_pages(report, out, load_notes(args.notes_dir), args.verbose)
    (out / "summary.md").write_text(render_markdown(report, args.verbose), encoding="utf-8")
    latest = HOME / "out" / "latest"
    if not args.out:
        latest.mkdir(parents=True, exist_ok=True)
        for name in ("report.json", "report.html", "summary.md"):
            shutil.copy(out / name, latest / name)
        if (out / "repos").is_dir():
            shutil.copytree(out / "repos", latest / "repos", dirs_exist_ok=True)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print((out / "summary.md").read_text(encoding="utf-8"))
        print(f"\nhtml: {out / 'report.html'}\njson: {out / 'report.json'}")
        for t, repo, path in pages:
            print(f"repo-html: {repo} | {t} | {path}")
        for f in failures:
            print(f"FAILED {f['repo']}: {f['error']}")
    return 1 if failures and not results else 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Offline checks: the retry classifier and loop, and the done pass (a done-labelled or closed issue is never `stuck`,
    markMergedDone labels the rest and nothing closes an issue). Run: progress.py selftest"""
    global WRITE_LABELS, apply_label
    for msg, want in [("gh: Not Found (HTTP 404)", False), ("gh: Bad credentials (HTTP 401)", False), ("gh: Unprocessable (HTTP 422)", False),
                      ("gh: Bad Gateway (HTTP 502)", True), ("gh: HTTP 429: slow down", True),
                      ("gh: HTTP 403: You have exceeded a secondary rate limit", True), ("gh: HTTP 403: Resource not accessible", False),
                      ("gh: read tcp: connection reset by peer", True), ("gh: unexpected EOF", True),
                      ("http: <urlopen error [Errno 60] Operation timed out>", True), ("http: HTTP Error 404: Not Found", False)]:
        assert is_transient(msg) is want, msg
    g, calls = GitHub(), []
    outcomes = [RuntimeError("gh: unexpected EOF"), RuntimeError("gh: connection reset by peer"), {"ok": 1}]

    def flaky(path):
        calls.append(path)
        r = outcomes.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    g._get_once = flaky
    real_sleep, real_apply = time.sleep, apply_label
    time.sleep = lambda s: None
    try:
        assert g.get("x") == {"ok": 1} and len(calls) == 3
        outcomes[:] = [RuntimeError("gh: Not Found (HTTP 404)")]
        try:
            g.get("x")
            raise AssertionError("404 must fail at once")
        except RuntimeError:
            assert not outcomes

        ts = lambda d: f"2026-01-{d:02d}T00:00:00Z"  # noqa: E731
        mk = lambda n, labels=(), state="open", reason=None: {  # noqa: E731
            "number": n, "title": f"req {n}", "body": "", "state": state, "state_reason": reason, "created_at": ts(1),
            "updated_at": ts(5), "closed_at": ts(6) if state == "closed" else None, "labels": [{"name": l} for l in labels]}
        pr = lambda n, ref: {"number": n, "title": f"work Ref #{ref}", "body": f"Ref #{ref}", "state": "closed",  # noqa: E731
                             "created_at": ts(2), "merged_at": ts(3), "labels": []}

        class Fake:
            gh = "gh"

            def paginate(self, path):
                if path.endswith("/events"):
                    return [{"event": "labeled", "created_at": ts(7), "label": {"name": "done"}}]
                if "issues?" in path:
                    return [mk(1, ["done"]), mk(2, state="closed", reason="completed"), mk(3, state="closed", reason="not_planned"), mk(4), mk(5)]
                return [pr(11, 1), pr(12, 2), pr(13, 3), pr(14, 4), pr(15, 5)]

            def get(self, path):  # one page holds everything, as the incremental sync reads it
                return [] if re.search(r"[?&]page=(?!1(?:&|$))", path) else self.paginate(path)
        entry = {"repo": "o/r", "doneFromCommits": False, "manageLabels": True, "moduleSource": "labels"}
        now = dt.datetime(2026, 2, 1, tzinfo=UTC)
        WRITE_LABELS = False
        r = analyze_repo(dict(entry), Fake(), now, allow_clone=False)
        stuck = [w for w in r["warnings"] if "merged work" in w]
        assert len(stuck) == 1 and stuck[0].endswith(": #4, #5"), stuck  # #1 done-labelled, #2 closed, #3 not planned
        marked = []
        apply_label = lambda gh, full, it, name, w: (marked.append((it["number"], name)), it["labels"].append({"name": name}), True)[2]  # noqa: E731
        r = analyze_repo({**entry, "markMergedDone": True}, Fake(), now, allow_clone=False)
        assert [m[0] for m in marked] == [2, 3, 4, 5] and {m[1] for m in marked} == {"done"}, marked  # labels only, no closing
        assert not [w for w in r["warnings"] if "merged work" in w]
    finally:
        time.sleep, apply_label, WRITE_LABELS = real_sleep, real_apply, True
    print("selftest: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="progress.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="build the report for every enabled repository")
    rp.add_argument("--only", help="comma-separated owner/repo list to include (overrides enabled flags)")
    rp.add_argument("--skip", help="comma-separated owner/repo list to exclude")
    rp.add_argument("--out", help="output directory (default ~/.claude/progress-tracker/out/<date>)")
    rp.add_argument("--no-clone", action="store_true", help="never clone; skip code columns when no checkout is at hand")
    rp.add_argument("--mark-merged-done", action="store_true",
                    help="one-off backfill: put the done label on every issue that has merged work, QA label or not")
    rp.add_argument("--no-write", action="store_true", help="read-only: never create labels or label issues")
    rp.add_argument("--full", action="store_true",
                    help="ignore what earlier runs saved and fetch everything again (after deleting issues, or if numbers look off)")
    rp.add_argument("--notes-dir", help="folder of fact-checked week files, <repo slug>.json each, shown as the plain-terms section")
    rp.add_argument("--json", action="store_true", help="print the JSON report instead of the markdown summary")
    rp.add_argument("--verbose", action="store_true",
                    help="full report: adds the summary, highlights, notes and How to read this (default: totals and module table)")
    rp.set_defaults(fn=cmd_report)
    rd = sub.add_parser("render", help="re-render the pages from a report.json (after the notes are drafted and checked)")
    rd.add_argument("json_file")
    rd.add_argument("--notes-dir")
    rd.add_argument("--out")
    rd.add_argument("--verbose", action="store_true", help="full page (default: totals and module table)")
    rd.set_defaults(fn=cmd_render)
    npl = sub.add_parser("notes-plan", help="split the window's pull requests into those the last checked notes cover and those still to write up")
    npl.add_argument("json_file")
    npl.add_argument("--prev", help="folder of the last checked notes (default ~/.claude/progress-tracker/out/latest/notes)")
    npl.set_defaults(fn=cmd_notes_plan)
    rr = sub.add_parser("repos", help="list or toggle tracked repositories")
    rr.add_argument("action", choices=["list", "enable", "disable", "add", "remove"])
    rr.add_argument("repo", nargs="?")
    rr.add_argument("--title")
    rr.add_argument("--modules", help="name of a module probes file in config/modules/ or ~/.claude/progress-tracker/modules/")
    rr.set_defaults(fn=cmd_repos)
    st = sub.add_parser("selftest", help="offline checks of the retry classifier and the done pass")
    st.set_defaults(fn=cmd_selftest)
    cp = sub.add_parser("config-path", help="print the config file path")
    cp.set_defaults(fn=lambda a: (print(CONFIG_PATH), 0)[1])
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    # the summary carries Δ, ✓ and ▲; a Windows console defaults to cp1252, which cannot print them
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
