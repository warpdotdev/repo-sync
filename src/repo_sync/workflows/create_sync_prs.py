"""Sync PR creation loop.

Migrated from the shell logic in sync.yml's "Create sync PRs" step.
This module handles the full lifecycle of creating sync PRs for unsynced
commits: idempotency guard, snapshot diffing (private-to-public),
cherry-pick (public-to-private), push, and PR creation.

The outer retry loop handles transient failures (e.g., base branch deleted
mid-loop because a PR merged via auto-merge).  The idempotency guard makes
restarts safe.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from datetime import datetime, timezone

from repo_sync.stack.constants import SYNC_BRANCH_PREFIX
from repo_sync.stack.gh_ops import GhOps
from repo_sync.stack.git_ops import GitOps
from repo_sync.stack.lfs import LfsPointer, collect_lfs_pointers
from repo_sync.stack.trailers import (
    SyncOrigin,
    append_trailer,
    format_conflict_trailer,
)
from repo_sync.strip.lfs import validate_lfs_payload_file
from repo_sync.workflows.conflict import (
    add_conflict_label,
    assign_conflict_reviewer,
    run_agent_with_manifest,
)
from repo_sync.workflows.descriptions import parse_agent_output, private_to_public_fallback
from repo_sync.workflows.sync import (
    advance_watermark_for_skipped_commits,
    build_public_to_private_description,
    determine_sync_reviewer,
    enumerate_commits_since_watermark,
    find_existing_stack_top,
    read_watermark_from_peer,
)

logger = logging.getLogger(__name__)


class TransientSyncError(Exception):
    """Raised when a transient failure occurs that should trigger a loop restart."""

    pass


class PermanentSyncError(Exception):
    """Raised when a permanent failure occurs that should stop the workflow."""

    pass


@dataclass
class _PrDescriptionCache:
    """Mutable cache for the last generated PR description.

    Populated before creating the PR so that the description survives a
    TransientSyncError and can be reused on retry instead of re-running
    the expensive PR description agent.
    """

    source_sha: str | None = None
    title: str = ""
    body: str = ""


def _notify_slack(webhook_url: str, message: str) -> None:
    """Send a Slack notification.  Errors are silently ignored."""
    if not webhook_url:
        return
    try:
        subprocess.run(
            [
                "curl", "-s", "-X", "POST",
                "-H", "Content-type: application/json",
                "--data", f'{{"text":"{message}"}}',
                webhook_url,
            ],
            capture_output=True,
            timeout=10,
        )
    except Exception:
        pass


def _run_strip(snapshot_dir: str) -> bool:
    """Run the stripping tool on a snapshot directory.

    Returns True on success, False on failure.
    """
    try:
        # The strip CLI is designed to be called as `python -m repo_sync.strip.cli <dir>`.
        # We call it via subprocess to match the workflow behavior exactly.
        result = subprocess.run(
            ["python", "-m", "repo_sync.strip.cli", snapshot_dir],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            logger.error(
                "Stripping tool failed (exit %d).\nstdout: %s\nstderr: %s",
                result.returncode,
                result.stdout[:2000], result.stderr[:2000],
            )
        return result.returncode == 0
    except Exception:
        logger.error("Stripping tool raised an exception.", exc_info=True)
        return False


def _run_fixup_script(script_path: str, working_dir: str) -> bool:
    """Run an optional fixup script on a directory.

    The script receives the working directory as its sole argument.
    Returns True on success, False on failure.
    """
    try:
        result = subprocess.run(
            [script_path, working_dir],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            logger.error(
                "Fixup script %s failed (exit %d).\nstdout: %s\nstderr: %s",
                script_path, result.returncode,
                result.stdout[:1000], result.stderr[:1000],
            )
        return result.returncode == 0
    except Exception:
        logger.error("Fixup script %s raised an exception.", script_path, exc_info=True)
        return False


def _mirror_lfs_objects(
    source_git: GitOps,
    peer_git: GitOps,
    source_ref: str,
    snapshot_dir: str,
    changed_paths: list[str],
    attributes_git: GitOps,
    attributes_ref: str,
    validate_payload_markers: bool = False,
) -> None:
    """Mirror LFS objects referenced by changed pointer files in a snapshot."""
    scan_paths = None if _lfs_attributes_changed(changed_paths) else changed_paths
    pointers = collect_lfs_pointers(
        snapshot_dir,
        scan_paths,
        fail_on_read_error=True,
    )
    if not pointers:
        return
    lfs_tracked_paths = attributes_git.lfs_tracked_paths(
        sorted({pointer.path for pointer in pointers}),
        source_ref=attributes_ref,
    )
    pointers = [
        pointer
        for pointer in pointers
        if pointer.path in lfs_tracked_paths
    ]
    if not pointers:
        return

    paths_by_oid: dict[str, list[str]] = {}
    for pointer in pointers:
        paths_by_oid.setdefault(pointer.oid, []).append(pointer.path)

    oids = sorted(paths_by_oid)
    logger.info(
        "Mirroring %d Git LFS object(s) referenced by %d changed pointer file(s).",
        len(oids), len(pointers),
    )
    for oid in oids:
        logger.info(
            "Mirroring Git LFS object %s for path(s): %s.",
            oid,
            ", ".join(sorted(paths_by_oid[oid])),
        )

    fetch_paths = sorted({pointer.path for pointer in pointers})
    expected_oids = {pointer.path: pointer.oid for pointer in pointers}
    source_git.lfs_fetch_paths(source_ref, fetch_paths, expected_oids=expected_oids)
    missing_oids = source_git.lfs_missing_oids(oids)
    if missing_oids:
        raise PermanentSyncError(
            "Missing Git LFS object(s) after fetch: "
            + ", ".join(sorted(missing_oids))
        )
    if validate_payload_markers:
        _validate_lfs_payload_markers(source_git, source_ref, pointers)

    target_remote = f"repo_sync_lfs_target_{os.getpid()}"
    peer_url = peer_git.remote_url("origin")
    source_git.remote_add_or_update(target_remote, peer_url)
    try:
        source_git.lfs_push_oids(target_remote, oids)
    finally:
        source_git.remote_remove(target_remote)


def _lfs_attributes_changed(changed_paths: list[str]) -> bool:
    """Return True when changed paths may affect LFS tracking rules."""
    return any(
        path == ".gitattributes" or path.endswith("/.gitattributes")
        for path in changed_paths
    )


def _validate_lfs_payload_markers(
    source_git: GitOps,
    source_ref: str,
    pointers: list[LfsPointer],
) -> None:
    """Reject text LFS payloads that rely on repo-sync stripping markers."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="repo-sync-lfs-payload-") as temp_dir:
        for index, pointer in enumerate(pointers):
            payload_path = os.path.join(temp_dir, f"payload-{index}")
            source_git.lfs_write_path(
                source_ref,
                pointer.path,
                payload_path,
                expected_oid=pointer.oid,
            )
            errors.extend(
                validate_lfs_payload_file(payload_path, filepath=pointer.path)
            )
    if errors:
        raise PermanentSyncError(
            "Git LFS payloads cannot contain repo-sync private markers:\n"
            + "\n".join(errors)
        )


# Docker image for the PR description agent.  Built locally by the sync
# workflow from docker/pr-description/Dockerfile (not pushed to a registry).
# Can be overridden via environment variable for testing.
PR_DESCRIPTION_IMAGE = os.environ.get(
    "REPO_SYNC_PR_DESCRIPTION_IMAGE",
    "repo-sync-pr-description",
)


def _run_pr_description_agent(
    snapshot_dir: str,
    patch_file: str,
    short_sha: str,
) -> tuple[str | None, str | None]:
    """Run the PR description agent via Docker.

    The agent runs inside an isolated container with:
      - the clean codebase snapshot mounted at /mnt/snapshot (read-only)
      - the public diff mounted at /mnt/diff/public.diff (read-only)
      - the pr-description skill baked into the image

    The agent writes its output to stdout as JSON lines.  This function
    extracts text from ``{"type": "agent"}`` messages and parses the
    structured TITLE/DESCRIPTION format.

    Returns (title, body) if the agent succeeds, (None, None) otherwise.
    """
    try:
        print(f"::group::Generating PR description for {short_sha}", flush=True)

        proc = subprocess.Popen(
            [
                "docker", "run", "--rm",
                "-e", "WARP_API_KEY",
                "-v", f"{os.path.abspath(snapshot_dir)}:/mnt/snapshot:ro",
                "-v", f"{os.path.abspath(patch_file)}:/mnt/diff/public.diff:ro",
                PR_DESCRIPTION_IMAGE,
                "agent", "run",
                "--skill", "pr-description",
                "--cwd", "/mnt/snapshot",
                "--output-format", "json",
                "--model", "claude-4-5-haiku",
                "--share",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Use a timer to enforce a timeout, since we read stdout line by
        # line and cannot use Popen.wait(timeout=) concurrently.
        timed_out = False

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            proc.kill()

        timer = threading.Timer(300, _kill_on_timeout)
        timer.start()

        stdout_lines: list[str] = []
        try:
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                stdout_lines.append(line)
            proc.wait()
        finally:
            timer.cancel()
            print("::endgroup::", flush=True)

        if timed_out:
            logger.warning("PR description agent timed out.")
            return None, None

        if proc.returncode != 0:
            stderr_output = proc.stderr.read() if proc.stderr else ""
            logger.warning(
                "PR description agent exited with code %d: %s",
                proc.returncode,
                (stderr_output or "")[:500],
            )
            return None, None

        # Parse agent text from JSON-lines stdout.
        agent_text_parts: list[str] = []
        for line in stdout_lines:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("type") == "agent":
                agent_text_parts.append(msg.get("text", ""))

        agent_text = "".join(agent_text_parts)
        desc = parse_agent_output(agent_text)
        if desc:
            return desc.title, desc.body

        logger.warning("PR description agent produced no parseable output.")
        return None, None

    except Exception:
        logger.warning("PR description agent failed.", exc_info=True)
        return None, None


def _create_diff_repo(
    source_git: GitOps,
    source_sha: str,
    short_sha: str,
    slack_webhook_url: str,
    source_repo: str,
    fixup_script: str = "",
) -> tuple[str, str, str, str, str] | None:
    """Create a temp git repo with consecutive clean snapshots.

    Returns (snapshot_dir, prev_snapshot_dir, diff_repo, patch_file, diff_commit)
    or None if the diff is empty (all changes were internal-only).
    Raises PermanentSyncError on stripping failures.
    """
    snapshot_dir = f"/tmp/snapshot-{short_sha}"
    os.makedirs(snapshot_dir, exist_ok=True)
    source_git.archive_to_dir(source_sha, snapshot_dir)
    if not _run_strip(snapshot_dir):
        _notify_slack(
            slack_webhook_url,
            f"repo-sync: stripping failed for {short_sha} in {source_repo}.",
        )
        raise PermanentSyncError(
            f"Stripping failed for {short_sha}."
        )
    if fixup_script and not _run_fixup_script(fixup_script, snapshot_dir):
        _notify_slack(
            slack_webhook_url,
            f"repo-sync: fixup script failed for {short_sha} in {source_repo}.",
        )
        raise PermanentSyncError(
            f"Fixup script failed for {short_sha}."
        )

    # Generate clean snapshot at the parent commit.
    prev_sha = source_git.rev_parse(f"{source_sha}^")
    prev_snapshot_dir = f"/tmp/snapshot-prev-{short_sha}"
    os.makedirs(prev_snapshot_dir, exist_ok=True)
    source_git.archive_to_dir(prev_sha, prev_snapshot_dir)
    if not _run_strip(prev_snapshot_dir):
        _notify_slack(
            slack_webhook_url,
            f"repo-sync: stripping failed for parent of {short_sha} in {source_repo}.",
        )
        raise PermanentSyncError(
            f"Stripping failed for parent of {short_sha}."
        )
    if fixup_script and not _run_fixup_script(fixup_script, prev_snapshot_dir):
        _notify_slack(
            slack_webhook_url,
            f"repo-sync: fixup script failed for parent of {short_sha} in {source_repo}.",
        )
        raise PermanentSyncError(
            f"Fixup script failed for parent of {short_sha}."
        )

    # Compute diff between the two clean snapshots using a temp git repo.
    diff_repo = f"/tmp/diff-repo-{short_sha}"
    os.makedirs(diff_repo, exist_ok=True)
    diff_git = GitOps(diff_repo)
    subprocess.run(["git", "init", "-q", diff_repo], check=True, capture_output=True)
    diff_git._run(["config", "user.name", "warp-repo-sync[bot]"])
    diff_git._run(["config", "user.email", "270220925+warp-repo-sync[bot]@users.noreply.github.com"])

    # Commit the previous snapshot.
    shutil.copytree(prev_snapshot_dir, diff_repo, dirs_exist_ok=True, symlinks=True)
    diff_git.add_all()
    diff_git.commit("prev", allow_empty=True)

    # Replace with the current snapshot.
    diff_git.rm_tracked_files()
    shutil.copytree(snapshot_dir, diff_repo, dirs_exist_ok=True, symlinks=True)
    diff_git.add_all()
    diff_git.commit("curr", allow_empty=True)

    # Check if the diff is empty (all changes were internal-only).
    if diff_git.diff_is_empty("HEAD~1", "HEAD"):
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        shutil.rmtree(prev_snapshot_dir, ignore_errors=True)
        shutil.rmtree(diff_repo, ignore_errors=True)
        return None

    # Generate the patch for the PR description agent.
    patch_file = f"/tmp/patch-{short_sha}.patch"
    patch_content = diff_git.diff_patch("HEAD~1", "HEAD")
    with open(patch_file, "w") as f:
        f.write(patch_content)

    diff_commit = diff_git.rev_parse("HEAD")
    return snapshot_dir, prev_snapshot_dir, diff_repo, patch_file, diff_commit


def _pr_number_from_url(url: str) -> int | None:
    """Extract a PR number from a GitHub PR URL.

    Expected format: https://github.com/<owner>/<repo>/pull/<number>
    Returns None if the URL does not match.
    """
    try:
        parts = url.rstrip("/").split("/")
        if len(parts) >= 2 and parts[-2] == "pull":
            return int(parts[-1])
    except (ValueError, IndexError):
        pass
    return None


def _push_branch(
    peer_gh: GhOps,
    peer_git: GitOps,
    sync_branch: str,
) -> None:
    """Push the sync branch.  Force-pushes if it already exists on the remote."""
    if peer_gh.branch_exists_on_remote(sync_branch):
        logger.warning(
            "Branch %s already exists on remote. Force-pushing.", sync_branch
        )
        peer_git.push("origin", sync_branch, force=True)
    else:
        peer_git.push("origin", sync_branch)


def _create_pr(
    peer_gh: GhOps,
    sync_branch: str,
    stack_base_branch: str,
    pr_title: str,
    pr_body: str,
) -> str:
    """Create a PR and return its URL.

    Raises TransientSyncError if the sync parent merged or the base was deleted.
    """
    if stack_base_branch.startswith(SYNC_BRANCH_PREFIX):
        parent = peer_gh.pr_exists(stack_base_branch, any_state=True)
        if parent is not None and parent.state == "MERGED":
            raise TransientSyncError(
                f"Base PR for {stack_base_branch} has merged."
            )
    try:
        return peer_gh.create_pr_simple(
            head=sync_branch,
            base=stack_base_branch,
            title=pr_title,
            body=pr_body,
        )
    except subprocess.CalledProcessError as e:
        error_output = (e.stdout or "") + (e.stderr or "")
        if "Base ref must be a branch" in error_output:
            raise TransientSyncError(
                f"Base branch {stack_base_branch} no longer exists."
            ) from e
        raise


def _handle_conflict_post_creation(
    peer_gh: GhOps,
    pr_number: int,
    short_sha: str,
    source_sha: str,
    source_repo: str,
    slack_webhook_url: str,
    escalate_to: str,
) -> None:
    """Perform post-creation steps for a conflict PR.

    Adds the conflict label, determines and assigns a reviewer, posts a
    comment, appends the Repo-Sync-Assigned trailer, and sends a Slack
    notification.
    """
    add_conflict_label(peer_gh, pr_number)

    reviewer = assign_conflict_reviewer(
        peer_gh, pr_number, source_repo, source_sha, escalate_to,
    )

    peer_gh.add_pr_comment(
        pr_number,
        f"Assigning to @{reviewer} to review/resolve sync conflict.",
    )

    logger.info(
        "Conflict PR #%d created for %s. Reviewer: %s.",
        pr_number, short_sha, reviewer,
    )

    # Slack notification.
    msg = (
        f"repo-sync: cherry-pick conflict for {source_sha[:7]} in "
        f"{peer_gh.repo}. Conflict PR #{pr_number} created."
    )
    _notify_slack(slack_webhook_url, msg)


def _sync_private_to_public(
    source_git: GitOps,
    peer_git: GitOps,
    peer_gh: GhOps,
    source_sha: str,
    short_sha: str,
    sync_branch: str,
    stack_base_branch: str,
    source_repo: str,
    slack_webhook_url: str,
    pr_desc_cache: _PrDescriptionCache,
    fixup_script: str = "",
    escalate_to: str = "@oncall-client-primary",
) -> bool:
    """Handle private-to-public sync for a single commit.

    Returns True if a PR was created, False if the commit was skipped
    (empty diff or empty cherry-pick).
    Raises PermanentSyncError on stripping failures.
    Raises TransientSyncError on base-branch-deleted failures.
    """
    # Create the diff repo with consecutive clean snapshots.
    logger.info("Creating clean diff for %s...", short_sha)
    diff_result = _create_diff_repo(
        source_git, source_sha, short_sha, slack_webhook_url, source_repo,
        fixup_script=fixup_script,
    )
    if diff_result is None:
        return False  # Empty diff — all changes were internal-only.

    snapshot_dir, prev_snapshot_dir, diff_repo, patch_file, diff_commit = diff_result
    changed_paths = GitOps(diff_repo).diff_name_only("HEAD~1", "HEAD")

    try:
        # Apply the delta to the peer repo by cherry-picking from the temp repo.
        try:
            peer_git.checkout_force_branch(
                "_sync_work", f"origin/{stack_base_branch}"
            )
        except subprocess.CalledProcessError:
            peer_git.checkout_force_branch("_sync_work", stack_base_branch)
        peer_git.checkout_force_branch(sync_branch)
        peer_git.remote_add_or_update("diff_source", diff_repo)
        peer_git.fetch("diff_source")

        # Cherry-pick and determine if there is a conflict.
        cp_result = peer_git.cherry_pick(diff_commit, allow_empty=True)
        is_conflict = False
        if not cp_result.success:
            conflicting = peer_git.conflicting_files()
            if not conflicting:
                # No conflicts — the delta produces no net change.  Skip.
                logger.info(
                    "Cherry-pick produced no changes (delta already applied). "
                    "Skipping %s.", short_sha,
                )
                peer_git.cherry_pick_abort()
                return False

            # Real conflict.
            is_conflict = True
            logger.error(
                "Cherry-pick failed for %s. returncode=%d\n"
                "stdout: %s\nstderr: %s\nconflicting files: %s",
                short_sha, cp_result.returncode,
                cp_result.stdout, cp_result.stderr, conflicting,
            )
            diff_stat = peer_git._run(
                ["diff", "--stat", "--cached"], check=False,
            )
            logger.error(
                "Staged diff stat at time of conflict:\n%s",
                diff_stat.stdout,
            )

        # Commit.  On conflict we commit the raw conflict state and run the
        # conflict-resolution agent; on success we amend the cherry-pick
        # commit with a generic message.
        origin_trailer = f"Repo-Sync-Origin: {source_repo}@{source_sha}"
        if is_conflict:
            # Detect modify/delete conflicts before staging resolves them.
            md_conflicts = peer_git.get_modify_delete_conflicts()

            peer_git.add_all()
            peer_git.commit(
                "repo-sync: sync from private (conflict)",
                trailers=[origin_trailer],
            )

            run_agent_with_manifest(
                git=peer_git,
                md_conflicts=md_conflicts,
                manifest_context=(
                    "Cherry-pick conflict. "
                    "'ours' = current branch (target), "
                    "'theirs' = cherry-picked commit (source)."
                ),
                agent_context=f"Cherry-pick conflict on branch {sync_branch}.",
            )
        else:
            peer_git.commit_amend_message("repo-sync: sync from private", origin_trailer)
        _mirror_lfs_objects(
            source_git=source_git,
            peer_git=peer_git,
            source_ref=source_sha,
            snapshot_dir=snapshot_dir,
            changed_paths=changed_paths,
            attributes_git=GitOps(diff_repo),
            attributes_ref="HEAD",
            validate_payload_markers=True,
        )

        # Build the PR description (identical for conflict and non-conflict).
        if pr_desc_cache.source_sha == source_sha:
            logger.info(
                "Reusing cached PR description for %s.", short_sha,
            )
            pr_title = pr_desc_cache.title
            pr_body = pr_desc_cache.body
        else:
            fallback = private_to_public_fallback(short_sha)
            pr_title = fallback.title
            pr_body = fallback.body

            agent_title, agent_body = _run_pr_description_agent(
                snapshot_dir, patch_file, short_sha,
            )
            if agent_title:
                pr_title = agent_title
            if agent_body:
                pr_body = agent_body

        # Cache the description before the PR creation step, which may
        # raise TransientSyncError.
        pr_desc_cache.source_sha = source_sha
        pr_desc_cache.title = pr_title
        pr_desc_cache.body = pr_body

        # Append trailers to the PR body.
        pr_body = append_trailer(pr_body, origin_trailer)
        if is_conflict:
            pr_body = append_trailer(pr_body, format_conflict_trailer())

        # Push and create the PR.
        _push_branch(peer_gh, peer_git, sync_branch)
        pr_url = _create_pr(
            peer_gh, sync_branch, stack_base_branch, pr_title, pr_body,
        )

        # Post-creation conflict steps (label, reviewer, comment, slack).
        if is_conflict:
            pr_number = _pr_number_from_url(pr_url)
            if pr_number is None:
                logger.error(
                    "Could not extract PR number from URL: %s. "
                    "Skipping label and reviewer assignment.", pr_url,
                )
            else:
                _handle_conflict_post_creation(
                    peer_gh=peer_gh,
                    pr_number=pr_number,
                    short_sha=short_sha,
                    source_sha=source_sha,
                    source_repo=source_repo,
                    slack_webhook_url=slack_webhook_url,
                    escalate_to=escalate_to,
                )

        return True

    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        shutil.rmtree(prev_snapshot_dir, ignore_errors=True)
        shutil.rmtree(diff_repo, ignore_errors=True)
        if os.path.exists(patch_file):
            os.remove(patch_file)


def _sync_public_to_private(
    source_git: GitOps,
    peer_git: GitOps,
    peer_gh: GhOps,
    source_sha: str,
    short_sha: str,
    sync_branch: str,
    stack_base_branch: str,
    source_repo: str,
    slack_webhook_url: str,
    escalate_to: str = "@oncall-client-primary",
) -> bool:
    """Handle public-to-private sync for a single commit.

    Returns True if a PR was created.
    Raises TransientSyncError on base-branch-deleted failures.
    """
    changed_paths = source_git.diff_name_only(f"{source_sha}^", source_sha)
    # Add the source repo as a remote.  Use the absolute path because
    # peer_git runs with cwd=peer_repo_dir, so a relative path would
    # resolve to the wrong location.
    peer_git.remote_add_or_update("source", os.path.abspath(source_git.repo_dir))
    peer_git.fetch("source")

    try:
        peer_git.checkout_force_branch(
            "_sync_work", f"origin/{stack_base_branch}"
        )
    except subprocess.CalledProcessError:
        peer_git.checkout_force_branch("_sync_work", stack_base_branch)
    peer_git.checkout_force_branch(sync_branch)

    # Cherry-pick the public commit and determine if there is a conflict.
    cp_result = peer_git.cherry_pick(source_sha, allow_empty=True, x=True)
    is_conflict = not cp_result.success
    if is_conflict:
        conflicting = peer_git.conflicting_files()
        logger.error(
            "Cherry-pick failed for %s. returncode=%d\n"
            "stdout: %s\nstderr: %s\nconflicting files: %s",
            short_sha, cp_result.returncode,
            cp_result.stdout, cp_result.stderr, conflicting,
        )

    # Commit.  On conflict we commit the raw conflict state and run the
    # conflict-resolution agent; on success we amend the cherry-pick
    # commit with the origin trailer.
    origin_trailer = f"Repo-Sync-Origin: {source_repo}@{source_sha}"
    commit_subject = peer_git._run(
        ["log", "-1", "--format=%s", source_sha], check=False,
    ).stdout or "sync"

    if is_conflict:
        # Detect modify/delete conflicts before staging resolves them.
        md_conflicts = peer_git.get_modify_delete_conflicts()

        peer_git.add_all()
        peer_git.commit(commit_subject, trailers=[origin_trailer])

        run_agent_with_manifest(
            git=peer_git,
            md_conflicts=md_conflicts,
            manifest_context=(
                "Cherry-pick conflict. "
                "'ours' = current branch (target), "
                "'theirs' = cherry-picked commit (source)."
            ),
            agent_context=f"Cherry-pick conflict on branch {sync_branch}.",
        )
    else:
        current_msg = peer_git.commit_message("HEAD")
        # The cherry-pick may produce an empty commit (if the changes are
        # already present in the target repo).  Pass allow_empty so that
        # the amend does not fail in that case.
        peer_git.commit_amend_message(
            current_msg, origin_trailer, allow_empty=True
        )
    lfs_snapshot_dir = tempfile.mkdtemp(prefix=f"repo-sync-lfs-{short_sha}-")
    try:
        source_git.archive_to_dir(source_sha, lfs_snapshot_dir)
        _mirror_lfs_objects(
            source_git=source_git,
            peer_git=peer_git,
            source_ref=source_sha,
            snapshot_dir=lfs_snapshot_dir,
            changed_paths=changed_paths,
            attributes_git=source_git,
            attributes_ref=source_sha,
        )
    finally:
        shutil.rmtree(lfs_snapshot_dir, ignore_errors=True)

    # Build the PR description (identical for conflict and non-conflict).
    source_gh = GhOps(source_repo, token=os.environ.get("GH_TOKEN"))
    commit_body = peer_git._run(
        ["log", "-1", "--format=%b", source_sha], check=False,
    ).stdout or ""

    desc = build_public_to_private_description(
        source_gh=source_gh,
        source_repo=source_repo,
        source_sha=source_sha,
        commit_subject=commit_subject,
        commit_body=commit_body,
    )
    pr_title = desc.title

    # Append trailers to the PR body.
    pr_body = append_trailer(desc.body, origin_trailer)
    if is_conflict:
        pr_body = append_trailer(pr_body, format_conflict_trailer())

    # Push and create the PR.
    _push_branch(peer_gh, peer_git, sync_branch)
    pr_url = _create_pr(
        peer_gh, sync_branch, stack_base_branch, pr_title, pr_body,
    )

    # Post-creation conflict steps (label, reviewer, comment, slack).
    if is_conflict:
        pr_number = _pr_number_from_url(pr_url)
        if pr_number is None:
            logger.error(
                "Could not extract PR number from URL: %s. "
                "Skipping label and reviewer assignment.", pr_url,
            )
        else:
            _handle_conflict_post_creation(
                peer_gh=peer_gh,
                pr_number=pr_number,
                short_sha=short_sha,
                source_sha=source_sha,
                source_repo=source_repo,
                slack_webhook_url=slack_webhook_url,
                escalate_to=escalate_to,
            )

    return True


def create_sync_prs(
    source_git: GitOps,
    peer_git: GitOps,
    peer_gh: GhOps,
    unsynced_commits: list[str],
    source_repo: str,
    peer_repo: str,
    direction: str,
    branch_prefix: str,
    source_is_private: bool,
    peer_default_branch: str,
    stack_top: str | None,
    slack_webhook_url: str = "",
    fixup_script: str = "",
    escalate_to: str = "@oncall-client-primary",
) -> set[str]:
    """Create sync PRs for all unsynced commits.

    Implements the outer retry loop with progress-based termination and
    the per-commit idempotency guard.

    ``peer_default_branch`` is the default branch of the peer (target) repo;
    it is used as the PR base when there is no existing sync PR stack to
    extend.

    Returns the set of source commit SHAs that still require action (either
    an existing OPEN sync PR or a newly created sync PR). Commits not in
    this set were skipped as empty/no-op or already merged.
    """
    last_failure_sha = ""
    pr_desc_cache = _PrDescriptionCache()

    while True:
        stack_base_branch = stack_top or peer_default_branch
        transient_failure = False
        failure_sha = ""
        actionable_shas: set[str] = set()

        for source_sha in unsynced_commits:
            if not source_sha:
                continue
            short_sha = source_sha[:7]
            sync_branch = f"{branch_prefix}/{short_sha}"

            # Idempotency guard: check if a PR was previously created.
            existing_state = peer_gh.get_pr_state_for_branch(sync_branch)
            if existing_state:
                if existing_state == "OPEN":
                    # PR is open — use its branch as the stack base.
                    stack_base_branch = sync_branch
                # Stop watermark advancement at both OPEN and MERGED PRs:
                # OPEN PRs have not merged yet, and MERGED PRs still ahead of
                # the watermark have their watermark update owned by restack.
                actionable_shas.add(source_sha)
                continue

            # No PR found — proceed with the full sync flow.
            try:
                if source_is_private:
                    created = _sync_private_to_public(
                        source_git=source_git,
                        peer_git=peer_git,
                        peer_gh=peer_gh,
                        source_sha=source_sha,
                        short_sha=short_sha,
                        sync_branch=sync_branch,
                        stack_base_branch=stack_base_branch,
                        source_repo=source_repo,
                        slack_webhook_url=slack_webhook_url,
                        pr_desc_cache=pr_desc_cache,
                        fixup_script=fixup_script,
                        escalate_to=escalate_to,
                    )
                else:
                    created = _sync_public_to_private(
                        source_git=source_git,
                        peer_git=peer_git,
                        peer_gh=peer_gh,
                        source_sha=source_sha,
                        short_sha=short_sha,
                        sync_branch=sync_branch,
                        stack_base_branch=stack_base_branch,
                        source_repo=source_repo,
                        slack_webhook_url=slack_webhook_url,
                        escalate_to=escalate_to,
                    )

                if created:
                    stack_base_branch = sync_branch
                    actionable_shas.add(source_sha)

            except TransientSyncError as e:
                logger.warning("Transient failure: %s", e)
                transient_failure = True
                failure_sha = source_sha
                break

        # Outer retry loop: check if we should restart.
        if not transient_failure:
            return actionable_shas

        if failure_sha == last_failure_sha:
            raise PermanentSyncError(
                f"Stuck on commit {failure_sha[:7]} after retry. Giving up."
            )

        last_failure_sha = failure_sha
        logger.info("Sleeping 5s before retry...")
        time.sleep(5)
        # Fetch latest state in the peer repo before retrying.
        peer_git.fetch("origin")
        stack_top = find_existing_stack_top(peer_gh, direction)


def _last_contiguous_skipped_sha(
    all_commits: list[str], actionable_shas: set[str]
) -> str | None:
    """Return the last commit in the leading prefix with no actionable commits."""
    last_skipped: str | None = None
    for sha in all_commits:
        if sha in actionable_shas:
            break
        last_skipped = sha
    return last_skipped


def run_sync(
    source_repo_dir: str,
    peer_repo_dir: str,
    source_repo: str,
    public_repo: str,
    private_repo: str,
    source_default_branch: str,
    peer_default_branch: str,
    slack_webhook_url: str = "",
    private_to_public_fixup_script: str = "",
    public_to_private_fixup_script: str = "",
    escalate_to: str = "@oncall-client-primary",
) -> None:
    """Run the full sync workflow: watermark, commit enumeration, PR creation.

    Derives direction, peer repo, and source_is_private from the repo names.

    ``source_default_branch`` is the default branch of the source repo (used
    when enumerating unsynced commits via ``git log``).  ``peer_default_branch``
    is the default branch of the peer repo (used as the PR base for the first
    PR in a new sync stack).  These may differ when the two repos use
    different default branch names (e.g. ``master`` vs ``main``).
    """
    source_is_private = source_repo == private_repo
    peer_repo = public_repo if source_is_private else private_repo
    direction = "private-to-public" if source_is_private else "public-to-private"
    branch_prefix = f"repo-sync/{direction}"

    # Select the fixup script for this direction.
    if source_is_private:
        fixup_script = os.path.abspath(private_to_public_fixup_script) if private_to_public_fixup_script else ""
    else:
        if public_to_private_fixup_script:
            logger.warning(
                "public-to-private fixup script is not yet implemented; ignoring '%s'.",
                public_to_private_fixup_script,
            )
        fixup_script = ""

    source_git = GitOps(source_repo_dir)
    source_gh = GhOps(source_repo, token=os.environ.get("GH_TOKEN"))
    peer_git = GitOps(peer_repo_dir)
    peer_gh = GhOps(peer_repo, token=os.environ.get("GH_TOKEN"))

    # Read watermark.
    watermark = read_watermark_from_peer(peer_gh, direction)
    if watermark is None:
        raise PermanentSyncError(
            f"No watermark for direction '{direction}' in {peer_repo}."
        )
    logger.info("Watermark: %s@%s", watermark.repo, watermark.sha)

    # Enumerate unsynced commits.
    enum_result = enumerate_commits_since_watermark(
        source_git, source_gh, direction, source_default_branch,
        SyncOrigin(repo=watermark.repo, sha=watermark.sha),
    )
    if not enum_result.all_commits:
        logger.info("No unsynced commits to process.")
        return

    # Advance the watermark across any leading commits already verified as
    # sync-originated so future runs do not re-scan them.
    leading_sync_originated = _last_contiguous_skipped_sha(
        enum_result.all_commits, set(enum_result.unsynced_commits)
    )
    if leading_sync_originated is not None:
        advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo=source_repo,
            direction=direction,
            new_source_sha=leading_sync_originated,
        )

    unsynced = enum_result.unsynced_commits
    if not unsynced:
        logger.info("No unsynced commits to process.")
        return
    logger.info("%d unsynced commit(s) to process.", len(unsynced))

    # Find existing stack top.
    stack_top = find_existing_stack_top(peer_gh, direction)

    # Create sync PRs.
    actionable_shas = create_sync_prs(
        source_git=source_git,
        peer_git=peer_git,
        peer_gh=peer_gh,
        unsynced_commits=unsynced,
        source_repo=source_repo,
        peer_repo=peer_repo,
        direction=direction,
        branch_prefix=branch_prefix,
        source_is_private=source_is_private,
        peer_default_branch=peer_default_branch,
        stack_top=stack_top,
        slack_webhook_url=slack_webhook_url,
        fixup_script=fixup_script,
        escalate_to=escalate_to,
    )

    # Advance the watermark further if additional leading commits were skipped
    # during PR creation (e.g. internal-only empty diffs or already-merged PRs).
    last_skipped = _last_contiguous_skipped_sha(
        enum_result.all_commits, actionable_shas
    )
    if last_skipped is not None and last_skipped != leading_sync_originated:
        advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo=source_repo,
            direction=direction,
            new_source_sha=last_skipped,
        )
