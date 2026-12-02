"""Replay upstream dependencies with isolated Garnet recording."""

import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FORK = "garnet-labs/prefect"
SOURCE = "PrefectHQ/prefect"
BRANCH = "main"
LOOKBACK_DAYS = 35
WORKFLOW = "garnet-record.yml"
MARKER = re.compile(
    r"<!-- garnet-shadow-mirror upstream=(\d+) upstream_head=([a-f0-9]{40}) "
    r"upstream_base=([a-f0-9]{40}) -->"
)
DEPENDABOT = "dependabot[bot]"
DEPENDABOT_ID = 49699333
INPUT_TARGETS = {
    "pyproject.toml": "python",
    "uv.lock": "python",
    "ui/package.json": "ui",
    "ui/package-lock.json": "ui",
    "ui-v2/package.json": "ui-v2",
    "ui-v2/package-lock.json": "ui-v2",
}
CI_SKIP = re.compile(
    r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]", re.IGNORECASE
)


class APIError(RuntimeError):
    def __init__(self, method, path, status, detail):
        super().__init__(f"{method} {path}: HTTP {status}: {detail}")
        self.status = status


class API:
    def __init__(self, token, dry_run):
        self.token = token
        self.dry_run = dry_run

    def call(self, repo, path, method="GET", data=None):
        if method != "GET" and (self.dry_run or repo != FORK):
            raise ValueError("Only live writes to the mirror repository are allowed")
        return self._request(f"repos/{repo}/{path}", method, data)

    def _request(self, path, method, data):
        request = urllib.request.Request(
            f"https://api.github.com/{path}",
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raise APIError(method, path, error.code, error.read().decode()) from error

    def pages(self, repo, path):
        separator = "&" if "?" in path else "?"
        for page in range(1, 1000):
            items = self.call(repo, f"{path}{separator}per_page=100&page={page}")
            yield from items
            if len(items) < 100:
                return
        raise RuntimeError(f"Pagination limit reached: {path}")

    def write(self, path, data, method="POST"):
        return self.call(FORK, path, method, data)

    def dependency_candidates(self, cutoff):
        for scope in ("is:open", f"is:merged merged:>={cutoff:%Y-%m-%dT%H:%M:%SZ}"):
            query = urllib.parse.urlencode(
                {"q": f"repo:{SOURCE} is:pr base:{BRANCH} author:{DEPENDABOT} {scope}"}
            )
            for page in range(1, 11):
                result = self._request(
                    f"search/issues?{query}&per_page=100&page={page}", "GET", None
                )
                if result["incomplete_results"] or result["total_count"] > 1000:
                    raise ValueError(
                        "Incomplete upstream search; specify PRs or a shorter lookback"
                    )
                yield from (pr["number"] for pr in result["items"])
                if page * 100 >= result["total_count"]:
                    break


def dependency_bot(pr):
    author = pr.get("user") or {}
    return (
        author.get("login") == DEPENDABOT
        and author.get("id") == DEPENDABOT_ID
        and author.get("type") == "Bot"
        and ((pr.get("head") or {}).get("repo") or {}).get("full_name") == SOURCE
        and pr["base"]["ref"] == BRANCH
    )


def replay_target(files):
    targets = {
        INPUT_TARGETS.get(file[key])
        for file in files
        for key in ("filename", "previous_filename")
        if key in file
    }
    return targets.pop() if len(targets) == 1 else None


def is_recent(timestamp, cutoff):
    if not timestamp:
        return False
    return datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")) >= cutoff


def scrub_title(title):
    title = re.sub(r"https?://\S+|www\.\S+|#\d+", "", title)
    title = re.sub(re.escape(SOURCE), "", title, flags=re.IGNORECASE)
    title = re.sub(r"(?<![\w/])@[\w.-]+(?![\w./-])", "", title)
    title = " ".join(title.split())
    while CI_SKIP.search(title):
        title = " ".join(CI_SKIP.sub("", title).split())
    return title[:256].rstrip() or "Dependency update"


def mirror_revision(pr, number):
    head, base = pr.get("head") or {}, pr.get("base") or {}
    if any((side.get("repo") or {}).get("full_name") != FORK for side in (head, base)):
        return None
    match = re.fullmatch(
        rf"shadow/pr/(?:python|ui|ui-v2)/{number}(?:-r([2-9]|[1-9]\d+))?",
        head.get("ref", ""),
    )
    expected_base = head.get("ref", "").replace("shadow/pr/", "shadow/base/", 1)
    if match and base.get("ref") == expected_base:
        return int(match[1] or 1)
    return None


class Mirror:
    def __init__(self, api, lookback_days):
        self.api = api
        self.cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            days=lookback_days
        )
        self.mirrors = {}
        self.workflow = None
        if api.dry_run:
            return
        for pr in api.pages(FORK, "pulls?state=all"):
            marker = MARKER.search(pr.get("body") or "")
            if not marker:
                continue
            number = int(marker[1])
            revision = mirror_revision(pr, number)
            if revision is not None:
                self.mirrors.setdefault(number, {})[revision] = pr

    def sync(self, number):
        api = self.api
        history = self.mirrors.get(number, {})
        path = f"pulls/{number}"
        try:
            pr = api.call(SOURCE, path)
            live = (
                pr["state"] == "open"
                or is_recent(pr["merged_at"], self.cutoff)
                or (
                    pr["merged_at"] is not None
                    and any(
                        mirror["state"] == "open"
                        and is_recent(mirror["created_at"], self.cutoff)
                        for mirror in history.values()
                    )
                )
            )
            if live and dependency_bot(pr):
                files = list(api.pages(SOURCE, f"{path}/files"))
                current = api.call(SOURCE, path)
        except APIError as error:
            if error.status != 404:
                raise
            return {"status": "skipped", "reason": "upstream PR not found"}
        if not live:
            if pr["merged_at"] is not None:
                return {"status": "skipped", "reason": "outside merged replay lookback"}
            return self.close(history, "source closed")
        if not dependency_bot(pr):
            return self.close(history, "not a Prefect Dependabot PR targeting main")
        if any(current[key] != pr[key] for key in ("state", "changed_files")) or any(
            current[key]["sha"] != pr[key]["sha"] for key in ("base", "head")
        ):
            return {"status": "source changed during discovery"}
        if pr["changed_files"] != len(files):
            return {"status": "incomplete file list"}
        target = replay_target(files)
        if not target:
            return self.close(history, "not an eligible recorded dependency change")
        upstream_head = pr["head"]["sha"]
        upstream_base = api.call(
            SOURCE, f"compare/{pr['base']['sha']}...{upstream_head}?per_page=1"
        )["merge_base_commit"]["sha"]
        if api.dry_run:
            return {
                "status": "dry-run",
                "upstream_base": upstream_base,
                "upstream_head": upstream_head,
                "target": target,
                "files": [file["filename"] for file in files],
            }
        return self.replay(number, pr, files, upstream_base, history, target)

    def close(self, history, reason, keep=None):
        for pr in history.values():
            if pr["state"] == "open" and pr["number"] != keep and not self.api.dry_run:
                self.api.write(f"pulls/{pr['number']}", {"state": "closed"}, "PATCH")
        return {"status": "skipped", "reason": reason}

    def replay(self, number, pr, files, upstream_base, history, target):
        api = self.api
        upstream_head = pr["head"]["sha"]
        if self.workflow is None:
            data = api.call(FORK, f"contents/.github/workflows/{WORKFLOW}?ref={BRANCH}")
            self.workflow = base64.b64decode(data["content"]).decode()
        last = max(history, default=0)
        revision = max(1, last)
        fingerprint = hashlib.sha256(self.workflow.encode()).hexdigest()
        baseline_message = (
            f"chore: shadow baseline\n\nSource tree at {upstream_base}; "
            f"recorder {fingerprint}"
        )
        while True:
            suffix = f"-r{revision}" if revision > 1 else ""
            base_ref = f"shadow/base/{target}/{number}{suffix}"
            head_ref = f"shadow/pr/{target}/{number}{suffix}"
            existing = history.get(revision)
            baseline = self.get_ref(base_ref)
            if (
                existing
                and (
                    existing["state"] != "open"
                    or not baseline
                    or existing["head"]["ref"] != head_ref
                )
            ) or (
                baseline
                and api.call(FORK, f"git/commits/{baseline}")["message"]
                != baseline_message
            ):
                revision += 1
            else:
                break

        if existing and MARKER.search(existing["body"]).groups()[1:] == (
            upstream_head,
            upstream_base,
        ):
            self.close(history, "superseded", keep=existing["number"])
            return {
                "status": "unchanged",
                "url": existing["html_url"],
            }

        if not baseline:
            baseline = self.commit(self.tree(upstream_base), [], baseline_message)
            self.create_ref(base_ref, baseline)
        if not self.baseline_started(base_ref, baseline):
            return {"status": "baseline pending", "base_ref": base_ref}

        parent = self.get_ref(head_ref)
        tree = self.tree(upstream_head)
        title = scrub_title(pr["title"])
        if parent and api.call(FORK, f"git/commits/{parent}")["tree"]["sha"] == tree:
            head = parent
        else:
            head = self.commit(tree, [parent or baseline], title)
            if parent:
                api.write(
                    f"git/refs/heads/{head_ref}", {"sha": head, "force": False}, "PATCH"
                )
            else:
                self.create_ref(head_ref, head)

        names = (
            "    "
            + json.dumps(file["filename"], ensure_ascii=False).replace("<", r"\u003c")
            for file in files
        )
        body = "\n".join(
            [
                "Source files changed (only the Garnet recorder is retained "
                "under `.github/workflows`):",
                "",
                *names,
                "",
                f"Mirror base `{baseline}` → head `{head}`",
                "",
                (
                    f"<!-- garnet-shadow-mirror upstream={number} "
                    f"upstream_head={upstream_head} upstream_base={upstream_base} -->"
                ),
            ]
        )
        data = {"title": title, "body": body}
        if existing:
            result = api.write(f"pulls/{existing['number']}", data, "PATCH")
        else:
            result = api.write("pulls", {**data, "head": head_ref, "base": base_ref})
        self.close(history, "superseded", keep=result["number"])
        return {
            "status": "updated" if existing else "created",
            "url": result["html_url"],
        }

    def get_ref(self, name):
        try:
            return self.api.call(FORK, f"git/ref/heads/{name}")["object"]["sha"]
        except APIError as error:
            if error.status != 404:
                raise
            return None

    def create_ref(self, name, sha):
        self.api.write("git/refs", {"ref": f"refs/heads/{name}", "sha": sha})

    def baseline_started(self, branch, sha):
        query = urllib.parse.urlencode({"branch": branch, "head_sha": sha})
        path = f"actions/workflows/{WORKFLOW}/runs?{query}"
        for attempt in range(12):
            if attempt:
                time.sleep(5)
            if self.api.call(FORK, path)["workflow_runs"]:
                return True
            if attempt == 5:
                self.api.write(
                    f"actions/workflows/{WORKFLOW}/dispatches", {"ref": branch}
                )
        return False

    def tree(self, sha):
        api = self.api
        root = api.call(SOURCE, f"git/commits/{sha}")["tree"]["sha"]
        entries = api.call(SOURCE, f"git/trees/{root}")["tree"]
        github = next(
            (
                e["sha"]
                for e in entries
                if e["path"] == ".github" and e["type"] == "tree"
            ),
            None,
        )
        workflows = api.write(
            "git/trees",
            {
                "tree": [
                    {
                        "path": WORKFLOW,
                        "mode": "100644",
                        "type": "blob",
                        "content": self.workflow,
                    }
                ]
            },
        )["sha"]
        replacement = {
            "tree": [
                {
                    "path": "workflows",
                    "mode": "040000",
                    "type": "tree",
                    "sha": workflows,
                }
            ]
        }
        if github:
            replacement["base_tree"] = github
        github = api.write("git/trees", replacement)["sha"]
        return api.write(
            "git/trees",
            {
                "base_tree": root,
                "tree": [
                    {
                        "path": ".github",
                        "mode": "040000",
                        "type": "tree",
                        "sha": github,
                    },
                ],
            },
        )["sha"]

    def commit(self, tree, parents, message):
        return self.api.write(
            "git/commits", {"tree": tree, "parents": parents, "message": message}
        )["sha"]


def main():
    parser = argparse.ArgumentParser()
    sync = parser.add_subparsers(dest="command", required=True).add_parser("sync")
    sync.add_argument("--pr", type=int, action="append")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--lookback-days", type=int, default=LOOKBACK_DAYS)
    args = parser.parse_args()
    if args.lookback_days < 0 or any(pr < 1 for pr in (args.pr or [])):
        parser.error("Use a non-negative lookback and positive PR numbers")
    token = os.environ.get("SHADOW_MIRROR_TOKEN")
    if args.dry_run:
        token = os.environ.get("GH_TOKEN") or token
    if not token:
        parser.error("Set SHADOW_MIRROR_TOKEN (or GH_TOKEN for a dry run)")

    api = API(token, args.dry_run)
    try:
        mirror = Mirror(api, args.lookback_days)
        numbers = args.pr
        if not numbers:
            numbers = list(api.dependency_candidates(mirror.cutoff))
            numbers.extend(
                number
                for number, history in mirror.mirrors.items()
                if any(pr["state"] == "open" for pr in history.values())
            )
    except (APIError, OSError, ValueError) as error:
        print(f"Discovery failed: {error}", file=sys.stderr)
        return 1
    for number in dict.fromkeys(numbers):
        try:
            result = mirror.sync(number)
        except (APIError, OSError, ValueError) as error:
            print(json.dumps({"pr": number, "status": "error", "error": str(error)}))
            return 1
        print(json.dumps({"pr": number, **result}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
