"""Wrapper around gh (GitHub CLI) operations for testability."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

from repo_sync.stack.constants import SYNC_BRANCH_PREFIX
from repo_sync.errors import VerboseCalledProcessError

logger = logging.getLogger(__name__)

_DEFAULT_MAX_ATTEMPTS = 4
_INITIAL_RETRY_DELAY_SECONDS = 1.0

_TRANSIENT_ERROR_PATTERNS = (
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "http 429",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "server error",
    "unexpected end of json input",
    "unexpected eof",
    "connection reset by peer",
    "tls handshake timeout",
    "i/o timeout",
    "context deadline exceeded",
    "connection refused",
    "temporary failure in name resolution",
    "secondary rate limit",
)


def _is_transient_gh_error(stderr: str, stdout: str) -> bool:
    """Return True if gh CLI output indicates a transient API or network error."""
    combined = f"{stderr}\n{stdout}".lower()
    return any(pattern in combined for pattern in _TRANSIENT_ERROR_PATTERNS)


@dataclass
class PullRequest:
    """Represents a GitHub pull request."""

    number: int
    head_branch: str
    base_branch: str
    title: str
    body: str
    url: str
    state: str
    merged: bool = False
    auto_merge_enabled: bool = False


class GhOps:
    """Encapsulates gh CLI operations so they can be replaced in tests."""

    def __init__(self, repo: str, token: str | None = None) -> None:
        # Repo in owner/name format, e.g. "warpdotdev/warp-internal".
        self.repo = repo
        self.token = token

    def _run(
        self,
        args: list[str],
        check: bool = True,
        retry: bool = False,
        input_text: str | None = None,
    ) -> str:
        """Run a gh command and return stdout.

        When ``retry=True``, transient GitHub API and network errors (such as
        HTTP 5xx responses or truncated JSON) are retried with exponential
        backoff before failing closed.
        """
        env_additions: dict[str, str] = {}
        if self.token:
            env_additions["GH_TOKEN"] = self.token
        env = {**os.environ, **env_additions}
        max_attempts = _DEFAULT_MAX_ATTEMPTS if retry else 1
        result: subprocess.CompletedProcess[str] | None = None
        for attempt in range(1, max_attempts + 1):
            result = subprocess.run(
                ["gh", *args],
                capture_output=True,
                text=True,
                env=env,
                input=input_text,
            )
            if result.returncode == 0:
                return result.stdout.strip()
            if attempt < max_attempts and _is_transient_gh_error(
                result.stderr, result.stdout
            ):
                delay = _INITIAL_RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "Transient gh error on attempt %d/%d for `gh %s`, retrying in %.1fs: %s",
                    attempt,
                    max_attempts,
                    " ".join(args),
                    delay,
                    result.stderr.strip() or result.stdout.strip(),
                )
                time.sleep(delay)
                continue
            break

        assert result is not None
        if check:
            raise VerboseCalledProcessError(
                result.returncode,
                ["gh", *args],
                result.stdout,
                result.stderr,
            )
        # Log failures that are silently ignored so they show up in CI.
        logger.warning(
            "gh %s failed (rc=%d): %s",
            " ".join(args),
            result.returncode,
            result.stderr.strip(),
        )
        return result.stdout.strip()

    def pr_exists(
        self, head_branch: str, any_state: bool = False
    ) -> PullRequest | None:
        """Check if a PR exists for the given head branch.  Returns it or None.

        By default, only checks open PRs.  Pass any_state=True to also find
        merged PRs (used by the idempotency guard to detect PRs that were
        previously created per TECH-DESIGN.md line 37).  PRs that were closed
        without merging are intentionally excluded so that a user can close a
        sync PR and have the workflow recreate it on the next run.
        """
        args = [
            "pr",
            "list",
            "--repo",
            self.repo,
            "--head",
            head_branch,
            "--state",
            "all" if any_state else "open",
            "--json",
            "number,headRefName,baseRefName,title,body,url,state,autoMergeRequest",
            "--limit",
            "100",
        ]
        output = self._run(args, retry=True)
        prs = json.loads(output)
        if not prs:
            return None
        # When searching all states, ignore PRs that were closed without
        # merging.  Only open or merged PRs count as "existing" for
        # idempotency purposes.
        if any_state:
            prs = [
                p for p in prs
                if p["state"].upper() in ("OPEN", "MERGED")
            ]
            if not prs:
                return None
        pr = prs[0]
        state = pr["state"].upper()
        return PullRequest(
            number=pr["number"],
            head_branch=pr["headRefName"],
            base_branch=pr["baseRefName"],
            title=pr["title"],
            body=pr.get("body") or "",
            url=pr["url"],
            state=state,
            merged=state == "MERGED",
            auto_merge_enabled=pr.get("autoMergeRequest") is not None,
        )

    def create_pr(
        self,
        head: str,
        base: str,
        title: str,
        body: str,
    ) -> PullRequest:
        """Create a pull request and return its metadata.

        gh pr create does not support --json, so we capture the PR URL from
        stdout and then fetch structured data via gh pr view.
        """
        # Use --body-file to avoid ARG_MAX limits for large PR descriptions
        # (public-to-private sync copies the source PR body verbatim).
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", delete=False
        ) as f:
            f.write(body)
            body_file = f.name
        try:
            pr_url = self._run(
                [
                    "pr",
                    "create",
                    "--repo",
                    self.repo,
                    "--head",
                    head,
                    "--base",
                    base,
                    "--title",
                    title,
                    "--body-file",
                    body_file,
                ]
            )
        finally:
            os.unlink(body_file)
        # gh pr create prints the new PR's URL to stdout.
        output = self._run(
            [
                "pr",
                "view",
                pr_url,
                "--repo",
                self.repo,
                "--json",
                "number,headRefName,baseRefName,title,body,url,state",
            ]
        )
        pr = json.loads(output)
        return PullRequest(
            number=pr["number"],
            head_branch=pr["headRefName"],
            base_branch=pr["baseRefName"],
            title=pr["title"],
            body=pr.get("body") or "",
            url=pr["url"],
            state=pr["state"],
        )

    def enable_auto_merge(self, pr_number: int) -> None:
        """Enable auto-merge (squash) on a PR."""
        self._run(
            [
                "pr",
                "merge",
                str(pr_number),
                "--repo",
                self.repo,
                "--auto",
                "--squash",
            ]
        )

    def disable_auto_merge(self, pr_number: int) -> None:
        """Disable auto-merge on a PR."""
        self._run(
            [
                "pr",
                "merge",
                str(pr_number),
                "--repo",
                self.repo,
                "--disable-auto",
            ]
        )

    def update_pr_base(self, pr_number: int, new_base: str) -> None:
        """Update a PR's base branch."""
        self._run(
            [
                "pr",
                "edit",
                str(pr_number),
                "--repo",
                self.repo,
                "--base",
                new_base,
            ]
        )

    def update_pr_body(self, pr_number: int, body: str) -> None:
        """Update a PR's description body.

        Uses --body-file to avoid ARG_MAX limits for large descriptions.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", delete=False
        ) as f:
            f.write(body)
            body_file = f.name
        try:
            self._run(
                [
                    "pr",
                    "edit",
                    str(pr_number),
                    "--repo",
                    self.repo,
                    "--body-file",
                    body_file,
                ]
            )
        finally:
            os.unlink(body_file)

    def add_pr_comment(self, pr_number: int, body: str) -> None:
        """Add a comment to a PR."""
        self._run(
            [
                "pr",
                "comment",
                str(pr_number),
                "--repo",
                self.repo,
                "--body",
                body,
            ]
        )

    def request_reviewer(
        self, pr_number: int, reviewer: str
    ) -> None:
        """Request a review from a user or team on a PR."""
        self._run(
            [
                "pr",
                "edit",
                str(pr_number),
                "--repo",
                self.repo,
                "--add-reviewer",
                reviewer,
            ]
        )

    def get_pr_for_commit(self, sha: str) -> PullRequest | None:
        """Find the merged PR that introduced a commit into the default branch.

        Uses the GitHub commits/{sha}/pulls API for an exact commit-level
        lookup, avoiding false-positive text matches from gh pr list --search.
        Filters for merged PRs to avoid picking up open/closed PRs that happen
        to include the same commit.

        Raises subprocess.CalledProcessError if the GitHub API call fails.
        Callers in non-critical paths should catch this and degrade gracefully;
        callers in safety-critical paths (e.g. loop detection) must let it
        propagate to abort the workflow.
        """
        output = self._run(
            [
                "api",
                f"repos/{self.repo}/commits/{sha}/pulls",
                "--jq",
                '[.[] | select(.merged_at != null)] | .[0]',
            ],
            retry=True,
        )
        if not output or output == "null":
            return None
        pr = json.loads(output)
        return PullRequest(
            number=pr["number"],
            head_branch=pr["head"]["ref"],
            base_branch=pr["base"]["ref"],
            title=pr["title"],
            body=pr.get("body") or "",
            url=pr["html_url"],
            state=pr["state"].upper(),
            merged=True,
        )

    def get_pr_merger(self, pr_number: int) -> str | None:
        """Get the login of the user who merged a PR."""
        output = self._run(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                self.repo,
                "--json",
                "mergedBy",
            ],
            check=False,
            retry=True,
        )
        if not output:
            return None
        data = json.loads(output)
        merged_by = data.get("mergedBy")
        if merged_by:
            return merged_by.get("login")
        return None

    def list_open_sync_prs(self) -> list[PullRequest]:
        """List all open PRs with repo-sync/ head branches.

        Paginates through all open PRs to avoid missing sync PRs in repos
        with many open PRs.
        """
        page_size = 100
        all_sync_prs: list[PullRequest] = []
        page = 1

        while True:
            output = self._run(
                [
                    "api",
                    f"repos/{self.repo}/pulls",
                    "-X", "GET",
                    "-f", "state=open",
                    "-f", f"per_page={page_size}",
                    "-f", f"page={page}",
                ],
                retry=True,
            )
            prs = json.loads(output)
            if not prs:
                break
            for pr in prs:
                head_branch = pr["head"]["ref"]
                if head_branch.startswith(SYNC_BRANCH_PREFIX):
                    all_sync_prs.append(
                        PullRequest(
                            number=pr["number"],
                            head_branch=head_branch,
                            base_branch=pr["base"]["ref"],
                            title=pr["title"],
                            body=pr.get("body") or "",
                            url=pr["html_url"],
                            state=pr["state"].upper(),
                            auto_merge_enabled=pr.get("auto_merge") is not None,
                        )
                    )
            if len(prs) < page_size:
                break
            page += 1

        return all_sync_prs

    def branch_exists_on_remote(self, branch: str) -> bool:
        """Check if a branch exists on the remote via the GitHub API."""
        # URL-encode the branch name to handle slashes in sync branch names
        # (e.g. repo-sync/private-to-public/abc123).
        encoded_branch = quote(branch, safe="")
        try:
            self._run(
                ["api", f"repos/{self.repo}/branches/{encoded_branch}"],
                check=True,
                retry=True,
            )
            return True
        except subprocess.CalledProcessError:
            return False

    def get_tag_ref(self, tag_name: str) -> tuple[str, str] | None:
        """Get ``(object_type, object_sha)`` for a tag, or None if it doesn't exist.

        ``object_type`` is ``"commit"`` for lightweight tags and ``"tag"`` for
        annotated tags.
        """
        try:
            output = self._run(
                ["api", f"repos/{self.repo}/git/ref/tags/{tag_name}"],
                check=True,
                retry=True,
            )
            if not output:
                return None
            data = json.loads(output)
            obj = data.get("object") or {}
            obj_type = obj.get("type")
            obj_sha = obj.get("sha")
            if obj_type and obj_sha:
                return obj_type, obj_sha
            return None
        except subprocess.CalledProcessError:
            return None

    def get_tag_sha(self, tag_name: str) -> str | None:
        """Get the object SHA that a tag points to, or None if the tag doesn't exist."""
        ref = self.get_tag_ref(tag_name)
        return ref[1] if ref else None

    def get_tag_object(self, tag_sha: str) -> tuple[str, str] | None:
        """Get ``(target_commit_sha, message)`` for an annotated tag object."""
        try:
            output = self._run(
                ["api", f"repos/{self.repo}/git/tags/{tag_sha}"],
                check=True,
                retry=True,
            )
            if not output:
                return None
            data = json.loads(output)
            target_sha = (data.get("object") or {}).get("sha")
            message = data.get("message")
            if target_sha and message is not None:
                return target_sha, message
            return None
        except subprocess.CalledProcessError:
            return None

    def update_annotated_tag(
        self, tag_name: str, target_commit_sha: str, message: str
    ) -> None:
        """Create an annotated tag object and force-update the tag ref to it."""
        payload = json.dumps(
            {
                "tag": tag_name,
                "message": message,
                "object": target_commit_sha,
                "type": "commit",
                "tagger": {
                    "name": "warp-repo-sync[bot]",
                    "email": "270220925+warp-repo-sync[bot]@users.noreply.github.com",
                    "date": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                },
            }
        )
        tag_sha = self._run(
            [
                "api",
                "-X",
                "POST",
                f"repos/{self.repo}/git/tags",
                "--input",
                "-",
                "--jq",
                ".sha",
            ],
            retry=True,
            input_text=payload,
        )
        try:
            self._run(
                [
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{self.repo}/git/refs/tags/{tag_name}",
                    "-f",
                    f"sha={tag_sha}",
                    "-F",
                    "force=true",
                ],
                retry=True,
            )
        except subprocess.CalledProcessError:
            self._run(
                [
                    "api",
                    "-X",
                    "POST",
                    f"repos/{self.repo}/git/refs",
                    "-f",
                    f"ref=refs/tags/{tag_name}",
                    "-f",
                    f"sha={tag_sha}",
                ],
                retry=True,
            )

    def get_commit_message(self, sha: str) -> str | None:
        """Get a commit's message by SHA via the GitHub API."""
        try:
            output = self._run(
                ["api", f"repos/{self.repo}/git/commits/{sha}",
                 "--jq", ".message"],
                check=True,
                retry=True,
            )
            return output if output else None
        except subprocess.CalledProcessError:
            return None

    def get_branch_ref_sha(self, branch: str) -> str | None:
        """Get the commit SHA a remote branch points to, or None."""
        try:
            output = self._run(
                ["api", f"repos/{self.repo}/git/ref/heads/{branch}",
                 "--jq", ".object.sha // empty"],
                check=False,
                retry=True,
            )
            return output if output else None
        except subprocess.CalledProcessError:
            return None

    def get_pr_state_for_branch(self, head_branch: str) -> str | None:
        """Check if an OPEN or MERGED PR exists for a head branch.

        Returns 'OPEN', 'MERGED', or None.
        """
        output = self._run(
            [
                "pr", "list", "--repo", self.repo,
                "--head", head_branch, "--state", "all",
                "--json", "state",
                "--jq",
                '[.[] | select(.state == "OPEN" or .state == "MERGED")] | .[0].state // empty',
            ],
            check=False,
            retry=True,
        )
        return output if output else None

    def create_pr_simple(
        self, head: str, base: str, title: str, body: str
    ) -> str:
        """Create a PR and return its URL.  Raises on failure."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", delete=False
        ) as f:
            f.write(body)
            body_file = f.name
        try:
            return self._run(
                [
                    "pr", "create",
                    "--repo", self.repo,
                    "--head", head,
                    "--base", base,
                    "--title", title,
                    "--body-file", body_file,
                ]
            )
        finally:
            os.unlink(body_file)

    def add_label(self, pr_number: int, label: str) -> None:
        """Add a label to a PR.  Creates the label if it doesn't exist."""
        self._run(
            ["label", "create", label, "--color", "0E8A16",
             "--description", "Sync PR needs rebasing before approval",
             "--repo", self.repo],
            check=False,
        )
        self._run(
            ["pr", "edit", str(pr_number), "--repo", self.repo,
             "--add-label", label],
        )

    def remove_label(self, pr_number: int, label: str) -> None:
        """Remove a label from a PR.  Ignores errors if the label isn't present."""
        self._run(
            ["pr", "edit", str(pr_number), "--repo", self.repo,
             "--remove-label", label],
            check=False,
        )

    def get_commit_author_login(self, sha: str) -> str | None:
        """Get the GitHub login of a commit's author."""
        try:
            output = self._run(
                ["api", f"repos/{self.repo}/commits/{sha}",
                 "--jq", ".author.login"],
                check=True,
                retry=True,
            )
            return output if output else None
        except subprocess.CalledProcessError:
            return None

    def get_pr_head_sha(self, pr_number: int) -> str | None:
        """Get the head commit SHA for a PR."""
        output = self._run(
            ["pr", "view", str(pr_number), "--repo", self.repo,
             "--json", "headRefOid", "--jq", ".headRefOid"],
            check=False,
            retry=True,
        )
        return output if output else None

    def get_check_failures(self, sha: str) -> int:
        """Count the number of failing check runs on a commit."""
        output = self._run(
            ["api", f"repos/{self.repo}/commits/{sha}/check-runs",
             "--jq", '[.check_runs[] | select(.conclusion == "failure" or .conclusion == "timed_out")] | length'],
            check=False,
            retry=True,
        )
        try:
            return int(output)
        except (ValueError, TypeError):
            return 0
