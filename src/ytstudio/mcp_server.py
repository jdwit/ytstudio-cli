"""MCP server that exposes ytstudio commands as tools over stdio.

Each tool calls the matching CLI command with JSON output and returns the
parsed result, so the CLI stays the single source of behavior.
"""

import contextlib
import io
import json
import threading
from typing import Any, Literal

import typer
from googleapiclient.errors import HttpError
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from oauthlib.oauth2 import OAuth2Error
from rich.text import Text

from ytstudio.commands import analytics, comments, videos

INSTRUCTIONS = (
    "Tools for one YouTube channel: the channel that the user signed in to with "
    "'ytstudio login'. Video IDs and comment IDs come from list_videos and "
    "list_comments. The write tools (update_video, reply_to_comment) change nothing "
    "unless execute is true. Call them first without execute, show the preview to the "
    "user, and call again with execute=true only after the user agrees."
)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
LOCAL_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)

server = MCPServer("ytstudio", instructions=INSTRUCTIONS)

# Commands print to the process-wide stdout. Tools run in worker threads, so
# one call at a time keeps the captured output of two calls apart.
_lock = threading.Lock()


def _capture(command, **kwargs) -> str:
    """Run a command function and return its printed output as plain text.

    A command signals failure by printing a message and exiting. That message
    becomes the ToolError text, so the agent sees the same hint a CLI user sees
    (for example "Not authenticated. Run 'ytstudio login' first.").
    """
    out = io.StringIO()
    try:
        with _lock, contextlib.redirect_stdout(out):
            command(**kwargs)
    except (typer.Exit, SystemExit) as exc:
        code = exc.exit_code if isinstance(exc, typer.Exit) else exc.code
        if code not in (0, None):
            raise ToolError(_plain(out.getvalue()) or "Command failed.") from None
    except HttpError as error:
        message = error.reason or f"YouTube API request failed (HTTP {error.resp.status})."
        raise ToolError(message) from None
    except OAuth2Error as error:
        message = getattr(error, "description", "") or str(error)
        raise ToolError(f"Authorization failed: {message}") from None
    return _plain(out.getvalue())


def _json(command, **kwargs) -> Any:
    text = _capture(command, output="json", **kwargs)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Some commands print a notice instead of JSON, e.g. "No analytics data available".
        raise ToolError(text or "Command returned no data.") from None


def _plain(text: str) -> str:
    return Text.from_ansi(text).plain.strip()


@server.tool(annotations=READ)
def list_videos(
    limit: int = 20,
    sort: Literal["date", "views", "likes"] = "date",
    page_token: str | None = None,
    scheduled_only: bool = False,
) -> dict[str, Any]:
    """List videos on the channel, newest first, with views, likes, comments and privacy.

    Sort by views or likes sorts only the videos on this page. To get the next page,
    pass next_page_token from the result as page_token.
    """
    return _json(
        videos.list_videos,
        limit=limit,
        page_token=page_token,
        sort=sort,
        audio_lang=None,
        meta_lang=None,
        has_localization=None,
        scheduled=scheduled_only,
    )


@server.tool(annotations=READ)
def get_video(video_id: str) -> dict[str, Any]:
    """Get the full metadata of one video: title, description, tags, statistics and privacy."""
    return _json(videos.show, video_id=video_id)


@server.tool(annotations=READ)
def get_transcript(video_id: str, language: str | None = None) -> dict[str, Any]:
    """Get the captions of one video as plain text.

    language is a caption language code such as "en" or "nl". Without it, a manual
    caption track is used before an automatic one.
    """
    return _json(videos.transcript, video_id=video_id, lang=language)


@server.tool(annotations=READ)
def list_comments(
    video_id: str | None = None,
    status: Literal["published", "held", "spam"] = "published",
    sort: Literal["time", "relevance"] = "time",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """List top-level comments on the whole channel, or on one video if video_id is set.

    status "held" gives comments that wait for review. status "spam" gives comments
    that YouTube marked as likely spam. sort "relevance" needs video_id. limit is at most 100.
    """
    return _json(
        comments.list_comments,
        video_id=video_id,
        status=comments.ModerationStatus(status),
        limit=limit,
        sort=comments.SortOrder(sort),
    )


@server.tool(annotations=READ)
def channel_analytics(days: int = 28, compare: bool = True) -> dict[str, Any]:
    """Get channel totals for the last N days: views, watch time, subscribers, likes, comments.

    If compare is true, the result also has the totals of the previous N days and the
    percent change for each metric.
    """
    return _json(analytics.overview, days=days, compare=compare)


@server.tool(annotations=READ)
def video_analytics(video_id: str, days: int = 28) -> dict[str, Any]:
    """Get analytics of one video for the last N days: views, watch time, average view
    duration, average percentage viewed, likes and comments."""
    return _json(analytics.video, video_id=video_id, days=days)


@server.tool(annotations=READ)
def query_analytics(
    metrics: list[str],
    dimensions: list[str] | None = None,
    filters: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 28,
    sort: str | None = None,
    limit: int | None = None,
    currency: str | None = None,
    resolve_titles: bool = False,
) -> list[dict[str, Any]]:
    """Run a custom YouTube Analytics report. Returns one row per dimension value.

    Use list_analytics_metrics and list_analytics_dimensions to find valid names.
    filters items have the form "key==value", for example "video==VIDEO_ID" or "country==NL".
    Dates have the form YYYY-MM-DD. Without start_date, the report covers the last N days.
    sort is a metric name; put "-" in front for descending order, for example "-views".
    The "video" dimension needs sort and limit. resolve_titles adds video and playlist titles.
    """
    return _json(
        analytics.query,
        metrics_str=",".join(metrics),
        dimensions_str=",".join(dimensions) if dimensions else None,
        filter_list=filters,
        start=start_date,
        end=end_date,
        days=days,
        sort=sort,
        limit=limit,
        currency=currency,
        raw=True,
        resolve=resolve_titles,
    )


@server.tool(annotations=LOCAL_READ)
def list_analytics_metrics(group: str | None = None) -> list[dict[str, Any]]:
    """List the metric names that query_analytics accepts, with a description of each.

    Monetary metrics (revenue, CPM) need a channel in the YouTube Partner Program.
    """
    return _json(analytics.list_metrics, group=group)


@server.tool(annotations=LOCAL_READ)
def list_analytics_dimensions(group: str | None = None) -> list[dict[str, Any]]:
    """List the dimension names that query_analytics accepts, with a description of each.

    A dimension with filter_only true can only be used in filters.
    """
    return _json(analytics.list_dimensions, group=group, name=None)


@server.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def update_video(
    video_id: str,
    title: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    execute: bool = False,
) -> str:
    """Change the title, description or tags of one video.

    A value that you give replaces the full current value. A value that you do not give
    stays the same. If execute is false (the default), the tool shows a preview and
    changes nothing. Set execute to true only after the user approves the preview.
    """
    return _capture(
        videos.update,
        video_id=video_id,
        title=title,
        description=description,
        tags=",".join(tags) if tags else None,
        execute=execute,
    )


@server.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
def reply_to_comment(comment_id: str, text: str, execute: bool = False) -> str:
    """Post a public reply to a top-level comment, as the channel.

    comment_id must be an ID from list_comments, not the ID of a reply. If execute is
    false (the default), the tool shows a preview and posts nothing. Set execute to true
    only after the user approves the text.
    """
    if not execute:
        return (
            f"Preview: reply to comment {comment_id} with:\n{text}\n\n"
            "Nothing was posted. Call again with execute=true to post."
        )
    return _capture(comments.reply, comment_id=comment_id, text=text)


def run() -> None:
    server.run("stdio")
