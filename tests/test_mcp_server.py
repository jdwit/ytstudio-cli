import sys
from unittest.mock import MagicMock, patch

import anyio
import pytest
import typer
from googleapiclient.errors import HttpError
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from typer.testing import CliRunner

from ytstudio import mcp_server
from ytstudio.main import app

EXPECTED_TOOLS = {
    "list_videos",
    "get_video",
    "get_transcript",
    "list_comments",
    "channel_analytics",
    "video_analytics",
    "query_analytics",
    "list_analytics_metrics",
    "list_analytics_dimensions",
    "update_video",
    "reply_to_comment",
}
WRITE_TOOLS = {"update_video", "reply_to_comment"}


def _call(name: str, arguments: dict):
    async def go():
        async with Client(mcp_server.server) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(go)


def _list_tools():
    async def go():
        async with Client(mcp_server.server) as client:
            return (await client.list_tools()).tools

    return anyio.run(go)


class TestToolList:
    def test_exposes_expected_tools(self):
        assert {t.name for t in _list_tools()} == EXPECTED_TOOLS

    def test_every_tool_has_a_description(self):
        for tool in _list_tools():
            assert tool.description, tool.name

    def test_read_only_hints(self):
        for tool in _list_tools():
            assert tool.annotations.read_only_hint is (tool.name not in WRITE_TOOLS), tool.name

    def test_write_tools_default_to_preview(self):
        for tool in _list_tools():
            if tool.name in WRITE_TOOLS:
                assert tool.input_schema["properties"]["execute"]["default"] is False


class TestReadTools:
    def test_list_videos(self, mock_auth):
        result = mcp_server.list_videos(limit=5)
        assert result["videos"][0]["id"] == "test_video_123"
        assert result["total_results"] == 1

    def test_get_video(self, mock_auth):
        result = mcp_server.get_video("test_video_123")
        assert result["title"] == "Test Video Title"
        assert result["tags"] == ["test", "video", "youtube", "cli"]

    def test_get_transcript_prefers_manual_track(self, mock_auth):
        result = mcp_server.get_transcript("test_video_123")
        assert result["language"] == "nl"
        assert result["transcript"] == "Hello world\nThis is the video"

    def test_list_comments(self, mock_auth):
        result = mcp_server.list_comments(status="held")
        assert [c["id"] for c in result] == ["UgwComment123", "UgwComment456"]
        params = mock_auth.commentThreads.return_value.list.call_args.kwargs
        assert params["moderationStatus"] == "heldForReview"

    def test_list_comments_relevance_needs_video(self, mock_auth):
        with pytest.raises(ToolError, match="relevance requires"):
            mcp_server.list_comments(sort="relevance")

    def test_query_analytics(self, mock_auth):
        mock_auth.reports.return_value.query.return_value.execute.return_value = {
            "columnHeaders": [{"name": "day"}, {"name": "views"}],
            "rows": [["2026-01-01", 10], ["2026-01-02", 12]],
        }
        result = mcp_server.query_analytics(
            metrics=["views"], dimensions=["day"], filters=["country==NL"], days=7
        )
        assert result == [{"day": "2026-01-01", "views": 10}, {"day": "2026-01-02", "views": 12}]
        params = mock_auth.reports.return_value.query.call_args.kwargs
        assert params["metrics"] == "views"
        assert params["dimensions"] == "day"
        assert params["filters"] == "country==NL"

    def test_query_analytics_unknown_metric(self, mock_auth):
        with pytest.raises(ToolError, match="Did you mean 'views'"):
            mcp_server.query_analytics(metrics=["viewz"])

    def test_channel_analytics_without_data(self, mock_auth):
        mock_auth.reports.return_value.query.return_value.execute.return_value = {"rows": []}
        with pytest.raises(ToolError, match="No analytics data available"):
            mcp_server.channel_analytics()

    def test_list_analytics_metrics_by_group(self):
        result = mcp_server.list_analytics_metrics(group="engagement")
        assert result
        assert {m["group"] for m in result} == {"engagement"}

    def test_list_analytics_dimensions(self):
        names = {d["name"] for d in mcp_server.list_analytics_dimensions()}
        assert {"day", "country", "video"} <= names


class TestWriteTools:
    def test_update_video_previews_by_default(self, mock_auth):
        result = mcp_server.update_video("test_video_123", title="New title")
        assert "Preview changes" in result
        assert "New title" in result
        mock_auth.videos.return_value.update.assert_not_called()

    def test_update_video_execute(self, mock_auth):
        result = mcp_server.update_video("test_video_123", tags=["a", "b"], execute=True)
        assert "Updated" in result
        body = mock_auth.videos.return_value.update.call_args.kwargs["body"]
        assert body["snippet"]["tags"] == ["a", "b"]
        assert body["snippet"]["title"] == "Test Video Title"

    def test_reply_previews_by_default(self, mock_auth):
        result = mcp_server.reply_to_comment("UgwComment123", "Thanks!")
        assert "Nothing was posted" in result
        mock_auth.comments.return_value.insert.assert_not_called()

    def test_reply_execute(self, mock_auth):
        result = mcp_server.reply_to_comment("UgwComment123", "Thanks!", execute=True)
        assert "UgwReply789" in result
        body = mock_auth.comments.return_value.insert.call_args.kwargs["body"]
        assert body["snippet"] == {"parentId": "UgwComment123", "textOriginal": "Thanks!"}


class TestErrors:
    def test_not_logged_in(self):
        with (
            patch("ytstudio.api.get_credentials", return_value=None),
            pytest.raises(ToolError, match="Run 'ytstudio login' first"),
        ):
            mcp_server.list_videos()

    def test_not_logged_in_over_protocol(self):
        with patch("ytstudio.api.get_credentials", return_value=None):
            result = _call("get_video", {"video_id": "x"})
        assert result.is_error
        assert "ytstudio login" in result.content[0].text

    def test_http_error(self, mock_auth):
        resp = MagicMock(status=500, reason="Backend Error")
        mock_auth.videos.return_value.list.return_value.execute.side_effect = HttpError(resp, b"{}")
        with pytest.raises(ToolError, match="Backend Error"):
            mcp_server.get_video("test_video_123")

    def test_clean_exit_returns_output(self):
        def command():
            print("done")
            raise typer.Exit(0)

        assert mcp_server._capture(command) == "done"

    def test_structured_result_over_protocol(self, mock_auth):
        result = _call("get_video", {"video_id": "test_video_123"})
        assert not result.is_error
        assert result.structured_content["id"] == "test_video_123"


class TestCommand:
    def test_mcp_command_runs_server(self):
        with (
            patch("ytstudio.mcp_server.run") as run,
            patch("ytstudio.main.migrate_legacy_credentials"),
            patch("ytstudio.main.atexit.register") as register,
            patch.dict("ytstudio.main._update_state", {"registered": False}),
        ):
            result = CliRunner().invoke(app, ["mcp"])

        assert result.exit_code == 0
        run.assert_called_once()
        register.assert_not_called()

    def test_mcp_command_without_extra(self):
        # None in sys.modules makes "import mcp" fail as if the extra is missing.
        blocked = {name: None for name in sys.modules if name.split(".")[0] == "mcp"}
        with (
            patch.dict(sys.modules, blocked),
            patch("ytstudio.main.migrate_legacy_credentials"),
        ):
            sys.modules.pop("ytstudio.mcp_server")
            result = CliRunner().invoke(app, ["mcp"])

        assert result.exit_code == 1
        assert "ytstudio-cli[mcp]" in result.output
