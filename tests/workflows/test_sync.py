"""Tests for repo_sync.workflows.sync."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

from repo_sync.stack.branches import IdempotencyResult
from repo_sync.stack.gh_ops import GhOps, PullRequest
from repo_sync.stack.git_ops import CommandResult, GitOps
from repo_sync.stack.trailers import SyncOrigin, format_origin_trailer
from repo_sync.stack.watermark import read_watermark
from repo_sync.workflows.create_sync_prs import create_sync_prs, run_sync
from tests.conftest import make_commit
from repo_sync.workflows.sync import (
    CommitEnumeration,
    advance_watermark_for_skipped_commits,
    build_public_to_private_description,
    check_commit_idempotency,
    determine_direction,
    determine_sync_reviewer,
    enumerate_unsynced_commits,
    find_existing_stack_top,
    get_commit_author,
    read_watermark_from_peer,
)


def _make_pr(
    number: int = 1,
    head: str = "repo-sync/private-to-public/abc1234",
    base: str = "main",
    title: str = "test",
    body: str = "",
    url: str = "https://github.com/test/repo/pull/1",
) -> PullRequest:
    """Helper to create a PullRequest for testing."""
    return PullRequest(
        number=number,
        head_branch=head,
        base_branch=base,
        title=title,
        body=body,
        url=url,
        state="OPEN",
    )


class TestDetermineDirection:
    """Tests for the sync direction helper."""

    def test_private_source(self) -> None:
        assert determine_direction(True) == "private-to-public"

    def test_public_source(self) -> None:
        assert determine_direction(False) == "public-to-private"


class TestEnumerateUnsyncedCommits:
    """Tests for enumerate_unsynced_commits."""

    def test_no_commits(self) -> None:
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)
        git.log_oneline.return_value = []

        result = enumerate_unsynced_commits(
            git, gh, "private-to-public", "main",
            SyncOrigin(repo="test/repo", sha="abc123"),
        )
        assert result == []

    @patch("repo_sync.workflows.sync.is_sync_originated")
    def test_filters_sync_originated(self, mock_is_sync: MagicMock) -> None:
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)
        git.log_oneline.return_value = ["sha1", "sha2", "sha3"]
        # sha2 is sync-originated; sha1 and sha3 are not.
        mock_is_sync.side_effect = [False, True, False]

        result = enumerate_unsynced_commits(
            git, gh, "private-to-public", "main",
            SyncOrigin(repo="test/repo", sha="abc123"),
        )
        assert result == ["sha1", "sha3"]

    @patch("repo_sync.workflows.sync.is_sync_originated")
    def test_all_sync_originated(self, mock_is_sync: MagicMock) -> None:
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)
        git.log_oneline.return_value = ["sha1", "sha2"]
        mock_is_sync.return_value = True

        result = enumerate_unsynced_commits(
            git, gh, "private-to-public", "main",
            SyncOrigin(repo="test/repo", sha="abc123"),
        )
        assert result == []

    @patch("repo_sync.workflows.sync.is_sync_originated")
    def test_preserves_order(self, mock_is_sync: MagicMock) -> None:
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)
        git.log_oneline.return_value = ["oldest", "middle", "newest"]
        mock_is_sync.return_value = False

        result = enumerate_unsynced_commits(
            git, gh, "private-to-public", "main",
            SyncOrigin(repo="test/repo", sha="abc123"),
        )
        assert result == ["oldest", "middle", "newest"]

    def test_uses_correct_range_spec(self) -> None:
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)
        git.log_oneline.return_value = []

        enumerate_unsynced_commits(
            git, gh, "private-to-public", "main",
            SyncOrigin(repo="test/repo", sha="watermark_sha"),
        )
        git.log_oneline.assert_called_once_with("watermark_sha..main")


class TestFindExistingStackTop:
    """Tests for find_existing_stack_top."""

    def test_no_open_prs(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.list_open_sync_prs.return_value = []

        result = find_existing_stack_top(gh, "private-to-public")
        assert result is None

    def test_returns_highest_pr_number(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.list_open_sync_prs.return_value = [
            _make_pr(number=10, head="repo-sync/private-to-public/aaa1111"),
            _make_pr(number=12, head="repo-sync/private-to-public/ccc3333"),
            _make_pr(number=11, head="repo-sync/private-to-public/bbb2222"),
        ]

        result = find_existing_stack_top(gh, "private-to-public")
        assert result == "repo-sync/private-to-public/ccc3333"

    def test_filters_by_direction(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.list_open_sync_prs.return_value = [
            _make_pr(number=10, head="repo-sync/private-to-public/aaa1111"),
            _make_pr(number=20, head="repo-sync/public-to-private/bbb2222"),
        ]

        result = find_existing_stack_top(gh, "private-to-public")
        assert result == "repo-sync/private-to-public/aaa1111"

    def test_no_matching_direction(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.list_open_sync_prs.return_value = [
            _make_pr(number=10, head="repo-sync/public-to-private/aaa1111"),
        ]

        result = find_existing_stack_top(gh, "private-to-public")
        assert result is None


class TestCheckCommitIdempotency:
    """Tests for check_commit_idempotency."""

    @patch("repo_sync.workflows.sync.check_idempotency")
    def test_already_exists(self, mock_check: MagicMock) -> None:
        mock_check.return_value = IdempotencyResult(already_exists=True)
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)

        result = check_commit_idempotency(git, gh, "repo-sync/p2p/abc")
        assert result is True

    @patch("repo_sync.workflows.sync.check_idempotency")
    def test_does_not_exist(self, mock_check: MagicMock) -> None:
        mock_check.return_value = IdempotencyResult(already_exists=False)
        git = MagicMock(spec=GitOps)
        gh = MagicMock(spec=GhOps)

        result = check_commit_idempotency(git, gh, "repo-sync/p2p/abc")
        assert result is False


class TestBuildPublicToPrivateDescription:
    """Tests for build_public_to_private_description."""

    def test_with_source_pr(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = _make_pr(
            title="Fix bug",
            body="This fixes a bug.",
            url="https://github.com/org/public/pull/42",
        )

        desc = build_public_to_private_description(
            source_gh=gh,
            source_repo="org/public",
            source_sha="abc123",
            commit_subject="unused",
            commit_body="unused",
        )
        assert desc.title == "Fix bug"
        assert "Synced from public:" in desc.body
        assert "https://github.com/org/public/pull/42" in desc.body
        assert "This fixes a bug." in desc.body

    def test_without_source_pr_falls_back_to_commit(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = None

        desc = build_public_to_private_description(
            source_gh=gh,
            source_repo="org/public",
            source_sha="abc123",
            commit_subject="Update README",
            commit_body="Added docs.",
        )
        assert desc.title == "Update README"
        assert "Synced from public:" in desc.body
        assert "https://github.com/org/public/commit/abc123" in desc.body
        assert "Added docs." in desc.body

    def test_repo_name_extracted_correctly(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = None

        desc = build_public_to_private_description(
            source_gh=gh,
            source_repo="warpdotdev/warp-public",
            source_sha="abc123",
            commit_subject="test",
            commit_body="",
        )
        assert "Synced from warp-public:" in desc.body


class TestReadWatermarkFromPeer:
    """Tests for read_watermark_from_peer."""

    def test_returns_none_when_tag_missing(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = None

        result = read_watermark_from_peer(gh, "private-to-public")
        assert result is None

    def test_returns_none_when_commit_message_missing(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = ("commit", "abc123")
        gh.get_commit_message.return_value = None

        result = read_watermark_from_peer(gh, "private-to-public")
        assert result is None

    def test_returns_none_when_no_trailer_in_message(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = ("commit", "abc123")
        gh.get_commit_message.return_value = "Just a regular commit message."

        result = read_watermark_from_peer(gh, "private-to-public")
        assert result is None

    def test_parses_trailer_correctly_from_lightweight_tag(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = ("commit", "watermark_sha")
        gh.get_commit_message.return_value = (
            "repo-sync: sync from private\n\n"
            "Repo-Sync-Origin: warpdotdev/warp-internal@deadbeef1234"
        )

        result = read_watermark_from_peer(gh, "private-to-public")
        assert result is not None
        assert result.repo == "warpdotdev/warp-internal"
        assert result.sha == "deadbeef1234"

    def test_parses_trailer_correctly_from_annotated_tag(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = ("tag", "tag_obj_sha")
        gh.get_tag_object.return_value = (
            "anchor_commit_sha",
            "Advance private-to-public watermark past skipped commits.\n\n"
            "Repo-Sync-Origin: warpdotdev/warp-internal@cafebabe5678\n",
        )

        result = read_watermark_from_peer(gh, "private-to-public")
        assert result is not None
        assert result.repo == "warpdotdev/warp-internal"
        assert result.sha == "cafebabe5678"
        gh.get_commit_message.assert_not_called()

    def test_uses_correct_tag_name(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_tag_ref.return_value = None

        read_watermark_from_peer(gh, "public-to-private")
        gh.get_tag_ref.assert_called_once_with(
            "repo-sync/watermark/public-to-private"
        )


class TestAdvanceWatermarkForSkippedCommits:
    """Tests for advance_watermark_for_skipped_commits."""

    def test_advances_from_lightweight_tag(self) -> None:
        source_git = MagicMock(spec=GitOps)
        source_git.is_ancestor.return_value = True
        peer_git = MagicMock(spec=GitOps)
        peer_git.branch_exists.return_value = True
        peer_git.push_tag_with_lease.return_value = CommandResult(0, "", "")
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("commit", "peer_merge_sha")
        peer_gh.get_commit_message.return_value = (
            "sync\n\nRepo-Sync-Origin: warpdotdev/warp-internal@old_sha"
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="new_sha",
        )

        assert updated is True
        peer_git.annotated_tag.assert_called_once()
        tag_name, anchor_sha, message = peer_git.annotated_tag.call_args.args
        assert tag_name == "repo-sync/watermark/private-to-public"
        assert anchor_sha == "peer_merge_sha"
        assert "Repo-Sync-Origin: warpdotdev/warp-internal@new_sha" in message
        peer_git.push_tag_with_lease.assert_called_once_with(
            "origin", "repo-sync/watermark/private-to-public", "peer_merge_sha"
        )

    def test_advances_from_existing_annotated_tag(self) -> None:
        source_git = MagicMock(spec=GitOps)
        source_git.is_ancestor.return_value = True
        peer_git = MagicMock(spec=GitOps)
        peer_git.branch_exists.return_value = True
        peer_git.push_tag_with_lease.return_value = CommandResult(0, "", "")
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("tag", "old_tag_obj")
        peer_gh.get_tag_object.return_value = (
            "peer_merge_sha",
            "Advance\n\nRepo-Sync-Origin: warpdotdev/warp-internal@old_sha\n",
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="newer_sha",
        )

        assert updated is True
        _, anchor_sha, message = peer_git.annotated_tag.call_args.args
        assert anchor_sha == "peer_merge_sha"
        assert "Repo-Sync-Origin: warpdotdev/warp-internal@newer_sha" in message
        peer_git.push_tag_with_lease.assert_called_once_with(
            "origin", "repo-sync/watermark/private-to-public", "old_tag_obj"
        )

    def test_skips_when_already_at_target_sha(self) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("tag", "tag_obj")
        peer_gh.get_tag_object.return_value = (
            "peer_merge_sha",
            "Repo-Sync-Origin: warpdotdev/warp-internal@same_sha\n",
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="same_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_skips_when_watermark_already_ahead(self) -> None:
        source_git = MagicMock(spec=GitOps)
        source_git.is_ancestor.return_value = False
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("commit", "newer_peer_merge")
        peer_gh.get_commit_message.return_value = (
            "Repo-Sync-Origin: warpdotdev/warp-internal@concurrent_sha"
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="older_skipped_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_fails_closed_when_tag_ref_read_errors(self) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.side_effect = subprocess.CalledProcessError(
            1, ["gh", "api"]
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="new_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_fails_closed_when_tag_missing(self) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = None

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="new_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_fails_closed_when_existing_tag_object_unreadable(self) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("tag", "tag_obj_sha")
        peer_gh.get_tag_object.side_effect = subprocess.CalledProcessError(
            1, ["gh", "api"]
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="new_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_fails_closed_when_existing_tag_has_no_valid_origin(self) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.return_value = ("commit", "peer_merge_sha")
        peer_gh.get_commit_message.return_value = "commit without trailer"

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="new_sha",
        )

        assert updated is False
        peer_git.annotated_tag.assert_not_called()
        peer_git.push_tag_with_lease.assert_not_called()

    def test_rereads_and_aborts_when_intervening_restack_advances_watermark(
        self,
    ) -> None:
        source_git = MagicMock(spec=GitOps)
        # First check: old_sha is ancestor of skipped_sha.
        # Second check after lease rejection: restack_sha is NOT ancestor of skipped_sha.
        source_git.is_ancestor.side_effect = [True, False]
        peer_git = MagicMock(spec=GitOps)
        peer_git.branch_exists.return_value = True
        peer_git.push_tag_with_lease.return_value = CommandResult(
            1, "", "! [rejected] refs/tags/repo-sync/watermark/private-to-public (stale info)"
        )
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        peer_gh.get_tag_ref.side_effect = [
            ("commit", "old_peer_merge"),
            ("commit", "newer_restack_merge"),
        ]
        peer_gh.get_commit_message.side_effect = [
            "Repo-Sync-Origin: warpdotdev/warp-internal@old_sha",
            "Repo-Sync-Origin: warpdotdev/warp-internal@restack_sha",
        ]

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="skipped_sha",
        )

        assert updated is False
        assert peer_git.push_tag_with_lease.call_count == 1
        assert peer_gh.get_tag_ref.call_count == 2

    def test_real_git_intervening_restack_write_is_not_overwritten(
        self, tmp_git_repo_pair: tuple[GitOps, GitOps]
    ) -> None:
        """End-to-end git test: --force-with-lease blocks overwriting a concurrent restack update."""
        peer_git, remote_git = tmp_git_repo_pair
        tag_name = "repo-sync/watermark/private-to-public"

        # Initial lightweight watermark on remote.
        old_trailer = format_origin_trailer("warpdotdev/warp-internal", "old_src")
        old_merge = make_commit(peer_git, "a.txt", "a", f"merge 1\n\n{old_trailer}")
        peer_git.tag(tag_name, old_merge, force=True)
        peer_git.push("origin", f"refs/tags/{tag_name}", force=True)

        # Create a second merge commit representing an intervening restack update
        # and push it to the remote branch so the object exists on the remote.
        restack_trailer = format_origin_trailer("warpdotdev/warp-internal", "restack_src")
        restack_merge = make_commit(
            peer_git, "b.txt", "b", f"merge 2\n\n{restack_trailer}"
        )
        peer_git.push("origin", "HEAD")

        source_git = MagicMock(spec=GitOps)
        source_git.is_ancestor.side_effect = [True, False]

        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"
        call_index = {"n": 0}

        def fake_get_tag_ref(_name: str, raise_on_error: bool = False) -> tuple[str, str]:
            call_index["n"] += 1
            if call_index["n"] == 1:
                # Simulate restack updating the remote tag right after sync reads it.
                remote_git._run(["update-ref", f"refs/tags/{tag_name}", restack_merge])
                return ("commit", old_merge)
            return ("commit", restack_merge)

        peer_gh.get_tag_ref.side_effect = fake_get_tag_ref
        peer_gh.get_commit_message.side_effect = lambda sha, raise_on_error=False: (
            peer_git.commit_message(sha)
        )

        updated = advance_watermark_for_skipped_commits(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            source_repo="warpdotdev/warp-internal",
            direction="private-to-public",
            new_source_sha="skipped_src",
        )

        assert updated is False
        # Remote watermark MUST still point to restack's newer commit!
        assert remote_git.tag_target(tag_name) == restack_merge
        remote_origin = read_watermark(remote_git, "private-to-public")
        assert remote_origin is not None
        assert remote_origin.sha == "restack_src"

    def test_real_git_lease_advances_lightweight_and_annotated_tags(
        self, tmp_git_repo_pair: tuple[GitOps, GitOps]
    ) -> None:
        """End-to-end git test: --force-with-lease advances lightweight->annotated and annotated->annotated."""
        peer_git, remote_git = tmp_git_repo_pair
        tag_name = "repo-sync/watermark/private-to-public"

        old_trailer = format_origin_trailer("warpdotdev/warp-internal", "src1")
        merge_sha = make_commit(peer_git, "a.txt", "a", f"merge 1\n\n{old_trailer}")
        peer_git.tag(tag_name, merge_sha, force=True)
        peer_git.push("origin", f"refs/tags/{tag_name}", force=True)

        source_git = MagicMock(spec=GitOps)
        source_git.is_ancestor.return_value = True

        peer_gh = MagicMock(spec=GhOps)
        peer_gh.repo = "warpdotdev/warp"

        # 1. Lightweight -> annotated.
        peer_gh.get_tag_ref.return_value = ("commit", merge_sha)
        peer_gh.get_commit_message.return_value = peer_git.commit_message(merge_sha)
        assert (
            advance_watermark_for_skipped_commits(
                source_git=source_git,
                peer_git=peer_git,
                peer_gh=peer_gh,
                source_repo="warpdotdev/warp-internal",
                direction="private-to-public",
                new_source_sha="src2",
            )
            is True
        )
        first_tag_obj = remote_git.tag_target(tag_name)
        assert first_tag_obj is not None
        assert read_watermark(remote_git, "private-to-public") == SyncOrigin(
            repo="warpdotdev/warp-internal", sha="src2"
        )

        # 2. Annotated -> annotated.
        peer_gh.get_tag_ref.return_value = ("tag", first_tag_obj)
        peer_gh.get_tag_object.return_value = (
            merge_sha,
            remote_git.tag_message(tag_name) or "",
        )
        assert (
            advance_watermark_for_skipped_commits(
                source_git=source_git,
                peer_git=peer_git,
                peer_gh=peer_gh,
                source_repo="warpdotdev/warp-internal",
                direction="private-to-public",
                new_source_sha="src3",
            )
            is True
        )
        assert read_watermark(remote_git, "private-to-public") == SyncOrigin(
            repo="warpdotdev/warp-internal", sha="src3"
        )


class TestRunSyncWatermarkAdvancement:
    """Tests for run_sync advancing the watermark past contiguous skipped commits."""

    @patch("repo_sync.workflows.create_sync_prs.create_sync_prs")
    @patch("repo_sync.workflows.create_sync_prs.advance_watermark_for_skipped_commits")
    @patch("repo_sync.workflows.create_sync_prs.enumerate_commits_since_watermark")
    @patch("repo_sync.workflows.create_sync_prs.read_watermark_from_peer")
    @patch("repo_sync.workflows.create_sync_prs.GhOps")
    @patch("repo_sync.workflows.create_sync_prs.GitOps")
    def test_advances_watermark_when_all_commits_sync_originated(
        self,
        mock_git: MagicMock,
        mock_gh: MagicMock,
        mock_read_wm: MagicMock,
        mock_enum: MagicMock,
        mock_advance: MagicMock,
        mock_create_prs: MagicMock,
    ) -> None:
        mock_read_wm.return_value = SyncOrigin(
            repo="warpdotdev/warp-internal", sha="wm0"
        )
        mock_enum.return_value = CommitEnumeration(
            all_commits=["c1", "c2", "c3"],
            unsynced_commits=[],
        )

        run_sync(
            source_repo_dir=".",
            peer_repo_dir="peer",
            source_repo="warpdotdev/warp-internal",
            public_repo="warpdotdev/warp",
            private_repo="warpdotdev/warp-internal",
            source_default_branch="master",
            peer_default_branch="master",
        )

        mock_advance.assert_called_once()
        assert mock_advance.call_args.kwargs["new_source_sha"] == "c3"
        mock_create_prs.assert_not_called()

    @patch("repo_sync.workflows.create_sync_prs.find_existing_stack_top", return_value=None)
    @patch("repo_sync.workflows.create_sync_prs.create_sync_prs")
    @patch("repo_sync.workflows.create_sync_prs.advance_watermark_for_skipped_commits")
    @patch("repo_sync.workflows.create_sync_prs.enumerate_commits_since_watermark")
    @patch("repo_sync.workflows.create_sync_prs.read_watermark_from_peer")
    @patch("repo_sync.workflows.create_sync_prs.GhOps")
    @patch("repo_sync.workflows.create_sync_prs.GitOps")
    def test_advances_past_leading_sync_originated_and_empty_diff_commits(
        self,
        mock_git: MagicMock,
        mock_gh: MagicMock,
        mock_read_wm: MagicMock,
        mock_enum: MagicMock,
        mock_advance: MagicMock,
        mock_create_prs: MagicMock,
        _mock_stack: MagicMock,
    ) -> None:
        mock_read_wm.return_value = SyncOrigin(
            repo="warpdotdev/warp-internal", sha="wm0"
        )
        # c1: sync-originated, c2: internal-only (skipped by create_sync_prs),
        # c3: creates PR, c4: sync-originated (cannot advance past c3).
        mock_enum.return_value = CommitEnumeration(
            all_commits=["c1", "c2", "c3", "c4"],
            unsynced_commits=["c2", "c3"],
        )
        mock_create_prs.return_value = {"c3"}

        run_sync(
            source_repo_dir=".",
            peer_repo_dir="peer",
            source_repo="warpdotdev/warp-internal",
            public_repo="warpdotdev/warp",
            private_repo="warpdotdev/warp-internal",
            source_default_branch="master",
            peer_default_branch="master",
        )

        advanced_shas = [
            c.kwargs["new_source_sha"] for c in mock_advance.call_args_list
        ]
        assert advanced_shas == ["c1", "c2"]

    @patch("repo_sync.workflows.create_sync_prs.find_existing_stack_top", return_value=None)
    @patch("repo_sync.workflows.create_sync_prs.create_sync_prs")
    @patch("repo_sync.workflows.create_sync_prs.advance_watermark_for_skipped_commits")
    @patch("repo_sync.workflows.create_sync_prs.enumerate_commits_since_watermark")
    @patch("repo_sync.workflows.create_sync_prs.read_watermark_from_peer")
    @patch("repo_sync.workflows.create_sync_prs.GhOps")
    @patch("repo_sync.workflows.create_sync_prs.GitOps")
    def test_does_not_advance_when_first_commit_is_actionable(
        self,
        mock_git: MagicMock,
        mock_gh: MagicMock,
        mock_read_wm: MagicMock,
        mock_enum: MagicMock,
        mock_advance: MagicMock,
        mock_create_prs: MagicMock,
        _mock_stack: MagicMock,
    ) -> None:
        mock_read_wm.return_value = SyncOrigin(
            repo="warpdotdev/warp-internal", sha="wm0"
        )
        mock_enum.return_value = CommitEnumeration(
            all_commits=["c1", "c2"],
            unsynced_commits=["c1"],
        )
        mock_create_prs.return_value = {"c1"}

        run_sync(
            source_repo_dir=".",
            peer_repo_dir="peer",
            source_repo="warpdotdev/warp-internal",
            public_repo="warpdotdev/warp",
            private_repo="warpdotdev/warp-internal",
            source_default_branch="master",
            peer_default_branch="master",
        )

        mock_advance.assert_not_called()

    def test_create_sync_prs_marks_merged_pr_as_actionable_to_avoid_restack_race(
        self,
    ) -> None:
        source_git = MagicMock(spec=GitOps)
        peer_git = MagicMock(spec=GitOps)
        peer_gh = MagicMock(spec=GhOps)
        peer_gh.get_pr_state_for_branch.return_value = "MERGED"

        actionable = create_sync_prs(
            source_git=source_git,
            peer_git=peer_git,
            peer_gh=peer_gh,
            unsynced_commits=["merged_sha_12345"],
            source_repo="warpdotdev/warp-internal",
            peer_repo="warpdotdev/warp",
            direction="private-to-public",
            branch_prefix="repo-sync/private-to-public",
            source_is_private=True,
            peer_default_branch="master",
            stack_top=None,
        )

        assert "merged_sha_12345" in actionable


class TestGetCommitAuthor:
    """Tests for get_commit_author."""

    def test_returns_author_login(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_commit_author_login.return_value = "octocat"

        result = get_commit_author(gh, "abc123")
        assert result == "octocat"

    def test_returns_none_when_not_found(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_commit_author_login.return_value = None

        result = get_commit_author(gh, "abc123")
        assert result is None


class TestDetermineSyncReviewer:
    """Tests for determine_sync_reviewer."""

    def test_uses_pr_merger_when_available(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = _make_pr(number=42)
        gh.get_pr_merger.return_value = "merger-user"

        result = determine_sync_reviewer(gh, "abc123", "fallback-team")
        assert result == "merger-user"

    def test_uses_commit_author_for_direct_push(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = None
        gh.get_commit_author_login.return_value = "author-user"
        # determine_reviewer is called with commit_author="author-user".
        gh.get_pr_merger.return_value = None

        result = determine_sync_reviewer(gh, "abc123", "fallback-team")
        assert result == "author-user"

    def test_falls_back_to_team(self) -> None:
        gh = MagicMock(spec=GhOps)
        gh.get_pr_for_commit.return_value = None
        gh.get_commit_author_login.return_value = None
        gh.get_pr_merger.return_value = None

        result = determine_sync_reviewer(gh, "abc123", "fallback-team")
        assert result == "fallback-team"
