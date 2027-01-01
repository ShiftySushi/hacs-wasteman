#!/usr/bin/env python3
"""Decide which CI work a run needs, so a tree is validated once.

Copy into the target repository's CI scripts; it has no runtime dependency on
the skills checkout. Run it in the first job, after a full-history checkout
(`fetch-depth: 0`), and pass its outputs to the other jobs.

    python3 scripts/ci-plan.py --non-shipping '/*.md' --non-shipping 'docs/**'

Each `--non-shipping` pattern names files that no build, test or image reads.
Take them from the repository's Dockerfile COPY lines, .dockerignore and test
inputs; never list a path the product ships. A pattern without `/` matches a
file name at any depth, a leading `/` anchors it to the repository root, `*`
stays inside one directory and `**` spans directories.

The workflow supplies:

  FORGEJO_EVENT_NAME   forgejo.event_name
  FORGEJO_REF          forgejo.ref
  FORGEJO_SHA          forgejo.sha
  PR_BASE_SHA          forgejo.event.pull_request.base.sha (pull requests)
  PR_HEAD_SHA          forgejo.event.pull_request.head.sha (pull requests)
  PUSH_BEFORE_SHA      forgejo.event.before (pushes)
  FORGEJO_REPOSITORY   owner/repository (default-branch pushes)
  FORGEJO_READ_TOKEN   forgejo.token (default-branch pushes)
  FORGEJO_URL          forgejo.server_url (default-branch pushes); no default
  DEFAULT_BRANCH       defaults to main
  VALIDATED_CONTEXT    defaults to "CI / validated"

Proof that a commit's source checks ran and passed is a successful status from
the workflow's `validated` job, which needs every source-check job and runs only
when `validate` is true. The PR gate is no proof: it is also green for a
docs-only PR, whose checks were skipped.

It writes four outputs to $FORGEJO_OUTPUT (or $GITHUB_OUTPUT):

  code       "true" when anything outside the non-shipping paths changed
  validated  "true" on a default-branch push that changed code and whose exact
             tree is proven: on the pushed commit itself, or on a PR head it
             merged with an identical tree
  validate   "true" when the source checks must run: code changed and the tree
             is not proven, or a docs-only default-branch push lands on code
             that is not proven
  image      "true" when the run builds its image candidate: a pull request
             that changed code, and every default-branch push, so each main
             commit publishes its own image and `latest` always follows the
             branch head even when a docs-only commit lands mid-publication

Anything it cannot establish (no base, an unknown commit, a failed diff, an
unreachable status API, a docs-only push onto unproven code, another event
or branch) counts as changed code that has not been validated, so the run does
the full work. Exit status is non-zero only for a usage or output error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would forward the Authorization header to any target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPEN = urllib.request.build_opener(RejectRedirect).open

FULL_RUN = {"code": True, "validated": False, "validate": True, "image": True}
HISTORY_LIMIT = 50
PAGE_LIMIT = 20
ZERO_SHA = re.compile(r"^0+$")
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def log(message: str) -> None:
    print(f"ci-plan: {message}", flush=True)


def git(*args: str) -> str | None:
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return result.stdout.rstrip("\n") if result.returncode == 0 else None


def known_commit(sha: str) -> bool:
    return bool(SHA.match(sha or "")) and not ZERO_SHA.match(sha) and git("cat-file", "-e", f"{sha}^{{commit}}") is not None


def pattern_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.startswith("/")
    body = pattern.lstrip("/")
    parts, i = [], 0
    while i < len(body):
        if body.startswith("**/", i):
            parts.append("(?:[^/]+/)*")
            i += 3
        elif body.startswith("**", i):
            parts.append(".*")
            i += 2
        elif body[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif body[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(body[i]))
            i += 1
    expression = "".join(parts)
    if not anchored and "/" not in body:
        expression = "(?:.*/)?" + expression
    return re.compile(expression + r"\Z")


def ships(path: str, patterns: list[re.Pattern[str]]) -> bool:
    return not any(pattern.match(path) for pattern in patterns)


def changed_files(base: str, head: str) -> list[str] | None:
    if not (known_commit(base) and known_commit(head)):
        return None
    output = git("diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", base, head)
    if output is None:
        return None
    return [path for path in output.split("\0") if path]


def code_changed(base: str, head: str, patterns: list[re.Pattern[str]]) -> bool | None:
    """Whether base..head reaches a shipping path; None when that cannot be established."""
    files = changed_files(base, head)
    if files is None:
        log(f"cannot diff {base or '<none>'}..{head or '<none>'}; treating it as an unproven code change")
        return None
    shipping = [path for path in files if ships(path, patterns)]
    log(f"{len(files)} changed file(s), {len(shipping)} outside the non-shipping paths")
    for path in shipping[:20]:
        log(f"  {path}")
    return bool(shipping) or not files


class Unproven(Exception):
    """The status API gave no usable answer, or it says the checks failed."""


def checks_passed(sha: str) -> bool:
    """Whether the `validated` job succeeded on this commit, for a PR or a push."""
    repository = os.environ.get("FORGEJO_REPOSITORY", "")
    token = os.environ.get("FORGEJO_READ_TOKEN", "")
    context = os.environ.get("VALIDATED_CONTEXT", "CI / validated")
    server = os.environ.get("FORGEJO_URL", "").rstrip("/")
    if not repository or not token or not server:
        raise Unproven("no server URL, repository or read token")
    url = "{}/api/v1/repos/{}/commits/{}/status".format(
        server,
        urllib.parse.quote(repository, safe="/"),
        sha,
    )
    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    statuses: list[dict] = []
    try:
        # The response's own total counts one page, so read until a page is empty.
        for page in range(1, PAGE_LIMIT + 1):
            with OPEN(urllib.request.Request(f"{url}?limit=50&page={page}", headers=headers), timeout=20) as response:
                body = json.load(response)
            found = body["statuses"] or []
            if not isinstance(found, list) or not all(isinstance(status, dict) for status in found):
                raise ValueError("unexpected status response")
            if not found:
                break
            statuses += found
        else:
            raise ValueError("too many statuses")
    except Exception as error:  # network, HTTP, redirect or response failure
        raise Unproven(f"status lookup for {sha} failed ({type(error).__name__})") from error
    proven = False
    for event in ("pull_request", "push"):
        # Forgejo Actions statuses have no creator; one with a creator was posted through the API.
        states = [None if status.get("creator") else status.get("status") or status.get("state")
                  for status in statuses if status.get("context") == f"{context} ({event})"]
        if not states:
            continue
        log(f"{context} ({event}) on {sha}: {', '.join(map(str, states))}")
        # A skipped job is no proof, and this push's own job is still pending. Anything else is a
        # failure, which outweighs a success elsewhere.
        if any(state not in ("success", "skipped", "pending") for state in states):
            raise Unproven(f"{context} ({event}) did not pass on {sha}")
        proven = proven or all(state == "success" for state in states)
    return proven


def tree_validated(commit: str) -> bool:
    """Whether this commit's exact tree is proven, on it or on a PR head it merged."""
    tree = git("rev-parse", f"{commit}^{{tree}}")
    if not tree:
        return False
    merged_heads = (git("rev-list", "--parents", "-n", "1", commit) or "").split()[2:]
    proven = False
    for candidate in [*merged_heads, commit]:  # all of them, so that a failure on any one is seen
        if git("rev-parse", f"{candidate}^{{tree}}") != tree:
            log(f"{candidate} has a different tree; its checks do not cover {commit}")
        elif checks_passed(candidate):
            log(f"the checks passed on {candidate}, which has the tree of {commit}")
            proven = True
    return proven


def code_validated(commit: str, patterns: list[re.Pattern[str]]) -> bool:
    """Whether the code in this commit is proven, on it or under docs-only commits."""
    for _ in range(HISTORY_LIMIT):
        if tree_validated(commit):
            return True
        parent = git("rev-parse", "--verify", "--quiet", f"{commit}^1") or ""
        if code_changed(parent, commit, patterns) is not False:
            return False
        commit = parent
    log(f"no proof in the last {HISTORY_LIMIT} commits")
    return False


def plan(patterns: list[re.Pattern[str]]) -> dict[str, bool]:
    event = os.environ.get("FORGEJO_EVENT_NAME", "")
    ref = os.environ.get("FORGEJO_REF", "")
    default_ref = "refs/heads/" + os.environ.get("DEFAULT_BRANCH", "main")
    if event == "pull_request":
        head = os.environ.get("PR_HEAD_SHA", "")
        base = os.environ.get("PR_BASE_SHA", "")
        merge_base = git("merge-base", base, head) if known_commit(base) and known_commit(head) else None
        code = code_changed(merge_base or "", head, patterns) is not False
        return {"code": code, "validated": False, "validate": code, "image": code}
    if event == "push" and ref == default_ref:
        head = os.environ.get("FORGEJO_SHA", "")
        before = os.environ.get("PUSH_BEFORE_SHA", "")
        changed = code_changed(before, head, patterns)
        if changed is None:
            return FULL_RUN
        try:
            proven = tree_validated(head) if changed else code_validated(before, patterns)
        except Unproven as error:
            log(f"{error}; treating the code as unproven")
            return FULL_RUN
        if not proven:
            log(f"nothing proves the code in {head}; running everything")
            return FULL_RUN
        return {"code": changed, "validated": changed, "validate": False, "image": True}
    log(f"{event or '<no event>'} on {ref or '<no ref>'} gets the full run")
    return FULL_RUN


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--non-shipping", action="append", default=[], metavar="PATTERN")
    args = parser.parse_args(argv)
    result = plan([pattern_regex(pattern) for pattern in args.non_shipping])
    lines = [f"{name}={'true' if value else 'false'}" for name, value in result.items()]
    for line in lines:
        log(line)
    target = os.environ.get("FORGEJO_OUTPUT") or os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
