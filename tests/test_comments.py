import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httplib2
import pytest
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

from tests.conftest import MOCK_CHANNEL, MOCK_COMMENT
from ytstudio import config
from ytstudio.main import app
from ytstudio.ui import time_ago

runner = CliRunner()

OWNER_ID = MOCK_CHANNEL["id"]


def _thread(cid, text="hello there", author="Someone", channel="UC_x", video="vid1", **extra):
    snippet = {
        "authorDisplayName": author,
        "authorChannelId": {"value": channel},
        "textOriginal": text,
        "likeCount": 0,
        "publishedAt": extra.pop("published_at", "2026-01-20T15:00:00Z"),
        "videoId": video,
    }
    item = {
        "id": cid,
        "snippet": {
            "topLevelComment": {"id": cid, "snippet": snippet},
            "totalReplyCount": extra.pop("total_replies", 0),
        },
    }
    if "replies" in extra:
        item["replies"] = {"comments": extra.pop("replies")}
    return item


def _reply(channel):
    return {"snippet": {"authorChannelId": {"value": channel}}}


def _request(response):
    req = MagicMock()
    if isinstance(response, Exception):
        req.execute.side_effect = response
    else:
        req.execute.return_value = response
    return req


def _route(mock_method, fn):
    """Answer each list(**kwargs) call with fn(kwargs)."""
    mock_method.side_effect = lambda **kw: _request(fn(kw))


def _http_error(status=500, reason="backendError"):
    resp = MagicMock()
    resp.status = status
    body = json.dumps({"error": {"errors": [{"reason": reason}], "message": reason}})
    return HttpError(resp, body.encode())


@pytest.fixture
def profile(temp_config):
    config.save_credentials({"token": "x"}, name="default")
    return temp_config


class TestTimeAgo:
    def test_formats_correctly(self):
        now = datetime.now(UTC).isoformat()
        assert time_ago(now) == "recently"

        hours_ago = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        assert "5h ago" in time_ago(hours_ago)


class TestCommentsList:
    def test_list_channel_wide(self, mock_auth):
        result = runner.invoke(app, ["comments", "list"])
        assert result.exit_code == 0
        assert "Test User" in result.stdout
        assert "Published Comments" in result.stdout
        assert "channel" in result.stdout

    def test_list_with_video_filter(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "--video", "test_video_123"])
        assert result.exit_code == 0
        assert "Test User" in result.stdout
        assert "video test_video_123" in result.stdout

    def test_list_held_comments(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "--status", "held"])
        assert result.exit_code == 0
        assert "Held for Review" in result.stdout

    def test_list_spam_comments(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "--status", "spam"])
        assert result.exit_code == 0
        assert "Likely Spam" in result.stdout

    def test_list_json_output(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "-o", "json"])
        assert result.exit_code == 0
        assert '"id": "UgwComment123"' in result.stdout
        assert '"author": "Test User"' in result.stdout

    def test_status_applies_with_video_filter(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "-v", "vid1", "--status", "held"])
        assert result.exit_code == 0
        kwargs = mock_auth.commentThreads.return_value.list.call_args.kwargs
        assert kwargs["videoId"] == "vid1"
        assert kwargs["moderationStatus"] == "heldForReview"

    def test_paginates_past_100(self, mock_auth):
        pages = {
            None: {"items": [_thread(f"a{i}") for i in range(100)], "nextPageToken": "p2"},
            "p2": {"items": [_thread(f"b{i}") for i in range(100)], "nextPageToken": "p3"},
            "p3": {"items": [_thread(f"c{i}") for i in range(100)]},
        }
        method = mock_auth.commentThreads.return_value.list
        _route(method, lambda kw: pages[kw.get("pageToken")])

        result = runner.invoke(app, ["comments", "list", "-n", "150", "-o", "json"])

        assert result.exit_code == 0
        assert len(json.loads(result.stdout)) == 150
        assert method.call_count == 2  # stops once the limit is reached

    def test_paginates_until_last_page(self, mock_auth):
        pages = {
            None: {"items": [_thread(f"a{i}") for i in range(100)], "nextPageToken": "p2"},
            "p2": {"items": [_thread(f"b{i}") for i in range(30)]},
        }
        _route(mock_auth.commentThreads.return_value.list, lambda kw: pages[kw.get("pageToken")])
        result = runner.invoke(app, ["comments", "list", "-n", "500", "-o", "json"])
        assert len(json.loads(result.stdout)) == 130

    def test_json_signals(self, mock_auth):
        items = [
            _thread("s1", "Win a prize at https://scam.example.com/x now", channel="UC_a"),
            _thread("s2", "WIN a prize at https://scam.example.com/x now!!", "B", "UC_b", "vid2"),
            _thread("imp", "message me on telegram", "@TestChannel", "UC_fake"),
            _thread("own", "pinned note", "@testchannel", OWNER_ID),
            _thread("yt", "see https://youtu.be/abc", channel="UC_c"),
        ]
        items[1]["snippet"]["topLevelComment"]["snippet"]["publishedAt"] = "2026-01-21T00:00:00Z"
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": items})

        result = runner.invoke(app, ["comments", "list", "-o", "json"])

        rows = {r["id"]: r for r in json.loads(result.stdout)}
        assert rows["s1"]["has_link"] and rows["s1"]["off_youtube_link"]
        assert rows["s1"]["link_hosts"] == ["scam.example.com"]
        assert rows["s1"]["duplicate_of"] is None
        assert rows["s2"]["duplicate_of"] == "s1"
        assert rows["s1"]["author_channel_id"] == "UC_a"
        assert rows["imp"]["impersonation_suspect"] is True
        assert rows["own"]["impersonation_suspect"] is False
        assert rows["yt"]["has_link"] and not rows["yt"]["off_youtube_link"]

    def test_comments_disabled(self, mock_auth):
        mock_auth.commentThreads.return_value.list.return_value.execute.side_effect = Exception(
            "Comments disabled"
        )
        result = runner.invoke(app, ["comments", "list", "--video", "test_video_123"])
        assert result.exit_code == 1


class TestUnanswered:
    def test_filters_threads_the_owner_answered(self, mock_auth):
        items = [
            _thread("open", "how do I do this?"),
            _thread("answered", "q", total_replies=1, replies=[_reply(OWNER_ID)]),
            _thread("others", "q", total_replies=1, replies=[_reply("UC_other")]),
            _thread("mine", "my own comment", channel=OWNER_ID),
            _thread("deep", "q", total_replies=7, replies=[_reply("UC_other")] * 5),
        ]
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": items})
        # Full reply list for "deep" holds the owner's reply beyond the inline five.
        _route(
            mock_auth.comments.return_value.list,
            lambda kw: {"items": [_reply("UC_other"), _reply(OWNER_ID)]},
        )

        result = runner.invoke(app, ["comments", "list", "--unanswered", "-o", "json"])

        assert result.exit_code == 0
        assert [r["id"] for r in json.loads(result.stdout)] == ["open", "others"]
        thread_kwargs = mock_auth.commentThreads.return_value.list.call_args.kwargs
        assert thread_kwargs["part"] == "snippet,replies"
        reply_kwargs = mock_auth.comments.return_value.list.call_args.kwargs
        assert reply_kwargs["parentId"] == "deep"

    def test_requires_published(self, mock_auth):
        result = runner.invoke(app, ["comments", "list", "--unanswered", "--status", "held"])
        assert result.exit_code == 1
        assert "published" in result.stdout


class TestModerationPreview:
    def test_reject_is_dry_run_by_default(self, mock_auth, profile):
        result = runner.invoke(app, ["comments", "reject", "UgwComment123"])
        assert result.exit_code == 0
        assert "Would reject 1 comment(s)" in result.stdout
        assert "Test User" in result.stdout
        assert "Great video" in result.stdout
        assert "--execute" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_not_called()
        assert not config.moderation_log_path().exists()

    def test_publish_is_dry_run_by_default(self, mock_auth, profile):
        result = runner.invoke(app, ["comments", "publish", "UgwComment123"])
        assert result.exit_code == 0
        assert "Would publish" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_not_called()

    def test_ban_still_needs_execute(self, mock_auth, profile):
        result = runner.invoke(app, ["comments", "reject", "UgwComment123", "--ban"])
        assert result.exit_code == 0
        assert "ban" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_not_called()

    def test_unresolved_id_blocks_execute(self, mock_auth, profile):
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": []})
        _route(mock_auth.comments.return_value.list, lambda kw: {"items": []})
        result = runner.invoke(app, ["comments", "reject", "ghost", "--execute"])
        assert result.exit_code == 1
        assert "ghost" in result.stdout
        assert "changed nothing" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_not_called()

    def test_resolves_from_held_queue(self, mock_auth, profile):
        held = _thread("held1", "buy followers cheap", "Spammer")

        def threads(kw):
            if kw.get("moderationStatus") == "heldForReview":
                return {"items": [held]}
            return {"items": []}

        _route(mock_auth.commentThreads.return_value.list, threads)
        _route(mock_auth.comments.return_value.list, lambda kw: {"items": []})

        result = runner.invoke(app, ["comments", "reject", "held1"])

        assert result.exit_code == 0
        assert "Spammer" in result.stdout
        assert "buy followers" in result.stdout

    def test_resolves_reply_ids_by_comment_id(self, mock_auth, profile):
        reply = {
            "id": "reply1",
            "snippet": {
                "authorDisplayName": "Replier",
                "authorChannelId": {"value": "UC_r"},
                "textOriginal": "a reply text",
                "videoId": "vid1",
            },
        }
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": []})
        _route(
            mock_auth.comments.return_value.list,
            lambda kw: {"items": [reply] if "reply1" in kw["id"].split(",") else []},
        )

        result = runner.invoke(app, ["comments", "reject", "reply1"])

        assert result.exit_code == 0
        assert "Replier" in result.stdout
        kwargs = mock_auth.comments.return_value.list.call_args.kwargs
        assert kwargs["id"] == "reply1"
        # The held and spam queues are not read when id lookups find everything.
        statuses = [
            c.kwargs.get("moderationStatus")
            for c in mock_auth.commentThreads.return_value.list.call_args_list
        ]
        assert statuses == [None]

    def test_held_queue_fallback_paginates(self, mock_auth, profile):
        pages = {
            None: {"items": [_thread(f"h{i}") for i in range(100)], "nextPageToken": "p2"},
            "p2": {"items": [_thread("target", "found on page two", "Late")]},
        }

        def threads(kw):
            if kw.get("moderationStatus") == "heldForReview":
                return pages[kw.get("pageToken")]
            return {"items": []}

        _route(mock_auth.commentThreads.return_value.list, threads)
        _route(mock_auth.comments.return_value.list, lambda kw: {"items": []})

        result = runner.invoke(app, ["comments", "reject", "target"])

        assert result.exit_code == 0
        assert "found on page two" in result.stdout
        tokens = [
            c.kwargs.get("pageToken")
            for c in mock_auth.commentThreads.return_value.list.call_args_list
            if c.kwargs.get("moderationStatus") == "heldForReview"
        ]
        assert tokens == [None, "p2"]

    def test_preview_flags_impersonation(self, mock_auth, profile):
        fake = _thread("fake1", "dm me on telegram", "@TestChannel", "UC_fake")
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": [fake]})

        result = runner.invoke(app, ["comments", "reject", "fake1"])

        assert result.exit_code == 0
        assert "impersonation?" in result.stdout

    def test_lookups_ask_for_plain_text(self, mock_auth, profile):
        runner.invoke(app, ["comments", "reject", "UgwComment123"])
        kwargs = mock_auth.commentThreads.return_value.list.call_args.kwargs
        assert kwargs["textFormat"] == "plainText"

    def test_resolves_from_log_for_undo(self, mock_auth, profile):
        config.append_moderation_log(
            [{"phase": "intent", "id": "gone1", "author": "Was Rejected", "text": "oops"}]
        )
        _route(mock_auth.commentThreads.return_value.list, lambda kw: {"items": []})
        _route(mock_auth.comments.return_value.list, lambda kw: {"items": []})

        result = runner.invoke(app, ["comments", "publish", "gone1", "--execute"])

        assert result.exit_code == 0
        assert "from log" in result.stdout
        assert "1 comment(s) published" in result.stdout


class TestModerationExecute:
    def test_publish(self, mock_auth, profile):
        result = runner.invoke(
            app, ["comments", "publish", "UgwComment123", "UgwComment456", "--execute"]
        )
        assert result.exit_code == 0
        assert "2 comment(s) published" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_called_once_with(
            id="UgwComment123,UgwComment456",
            moderationStatus="published",
        )

    def test_reject_with_ban(self, mock_auth, profile):
        result = runner.invoke(app, ["comments", "reject", "UgwComment123", "--ban", "--execute"])
        assert result.exit_code == 0
        assert "1 comment(s) rejected" in result.stdout
        mock_auth.comments.return_value.setModerationStatus.assert_called_once_with(
            id="UgwComment123",
            moderationStatus="rejected",
            banAuthor=True,
        )

    def test_log_is_written_before_the_call(self, mock_auth, profile):
        seen = []

        def capture(**kwargs):
            seen.extend(config.read_moderation_log())
            return _request({})

        mock_auth.comments.return_value.setModerationStatus.side_effect = capture
        result = runner.invoke(app, ["comments", "reject", "UgwComment123", "--execute"])

        assert result.exit_code == 0
        assert len(seen) == 1
        entry = seen[0]
        assert entry["phase"] == "intent"
        assert entry["action"] == "reject"
        assert entry["id"] == MOCK_COMMENT["id"]
        assert entry["author"] == "Test User"
        assert entry["text"] == "Great video! Love it!"
        assert entry["video_id"] == "test_video_123"
        assert entry["ts"]
        phases = [r["phase"] for r in config.read_moderation_log()]
        assert phases == ["intent", "applied"]

    def _run_with_failure(self, mock_auth, error, n_ids=120):
        ids = [f"c{i}" for i in range(n_ids)]
        _route(
            mock_auth.commentThreads.return_value.list,
            lambda kw: {"items": [_thread(i) for i in kw["id"].split(",")]},
        )
        calls = []

        def set_status(**kwargs):
            calls.append(kwargs["id"].split(","))
            return _request(error if len(calls) == 2 else {})

        mock_auth.comments.return_value.setModerationStatus.side_effect = set_status
        result = runner.invoke(app, ["comments", "reject", *ids, "--execute"])
        return result, calls

    @staticmethod
    def _section(stdout, header):
        # The ids after a report header. Rich can wrap them over several lines.
        lines = stdout.splitlines()
        i = next(n for n, line in enumerate(lines) if header in line)
        ids = []
        for line in lines[i + 1 :]:
            if "comment(s)" in line or line.startswith("Log:"):
                break
            ids += line.split()
        return ids

    def test_5xx_batch_is_status_unknown(self, mock_auth, profile):
        result, calls = self._run_with_failure(mock_auth, _http_error(500))

        assert result.exit_code == 1
        assert [len(c) for c in calls] == [50, 50]  # third batch never sent
        assert "50 comment(s) rejected" in result.stdout
        assert "HTTP 500 backendError" in result.stdout
        unknown = self._section(result.stdout, "50 comment(s) have status unknown, check")
        assert unknown == [f"c{i}" for i in range(50, 100)]
        unapplied = self._section(result.stdout, "20 comment(s) are not rejected")
        assert unapplied == [f"c{i}" for i in range(100, 120)]
        log = config.read_moderation_log()
        assert sum(r["phase"] == "applied" for r in log) == 50
        assert sum(r["phase"] == "unknown" for r in log) == 50

    def test_4xx_batch_is_not_applied(self, mock_auth, profile):
        result, _ = self._run_with_failure(mock_auth, _http_error(400, "invalidParameter"))

        assert result.exit_code == 1
        assert "status unknown" not in result.stdout
        unapplied = self._section(result.stdout, "70 comment(s) are not rejected")
        assert unapplied == [f"c{i}" for i in range(50, 120)]
        assert sum(r["phase"] == "failed" for r in config.read_moderation_log()) == 50

    @pytest.mark.parametrize(
        "error", [TimeoutError("timed out"), ConnectionResetError("reset"), OSError("down")]
    )
    def test_network_error_mid_batch_still_reports(self, mock_auth, profile, error):
        result, calls = self._run_with_failure(mock_auth, error)

        assert result.exit_code == 1
        assert len(calls) == 2
        assert "50 comment(s) rejected" in result.stdout
        assert "50 comment(s) have status unknown, check" in result.stdout
        assert "20 comment(s) are not rejected" in result.stdout

    def test_httplib2_error_mid_batch_still_reports(self, mock_auth, profile):
        result, _ = self._run_with_failure(mock_auth, httplib2.ServerNotFoundError("no host"))
        assert result.exit_code == 1
        assert "50 comment(s) have status unknown, check" in result.stdout

    def test_duplicate_ids_sent_once(self, mock_auth, profile):
        runner.invoke(app, ["comments", "publish", "UgwComment123", "UgwComment123", "--execute"])
        kwargs = mock_auth.comments.return_value.setModerationStatus.call_args.kwargs
        assert kwargs["id"] == "UgwComment123"


class TestReply:
    def test_dry_run_by_default(self, mock_auth):
        result = runner.invoke(app, ["comments", "reply", "UgwComment123", "-t", "Thanks!"])
        assert result.exit_code == 0
        assert "Would reply" in result.stdout
        assert "Great video" in result.stdout
        mock_auth.comments.return_value.insert.assert_not_called()

    def test_execute(self, mock_auth):
        result = runner.invoke(
            app,
            ["comments", "reply", "UgwComment123", "--text", "Thanks for watching!", "--execute"],
        )
        assert result.exit_code == 0
        assert "UgwReply789" in result.stdout
        body = mock_auth.comments.return_value.insert.call_args.kwargs["body"]
        assert body["snippet"]["parentId"] == "UgwComment123"
        assert body["snippet"]["textOriginal"] == "Thanks for watching!"

    def test_requires_text(self, mock_auth):
        result = runner.invoke(app, ["comments", "reply", "UgwComment123"])
        assert result.exit_code != 0

    def test_invalid_parent(self, mock_auth):
        mock_auth.comments.return_value.insert.return_value.execute.side_effect = _http_error(400)
        result = runner.invoke(
            app, ["comments", "reply", "not_a_top_level_id", "--text", "hi", "--execute"]
        )
        assert result.exit_code == 1
        assert "top-level comment id" in result.stdout
