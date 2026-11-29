import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

import httplib2
import typer
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from ytstudio import comment_signals, config
from ytstudio.api import api, handle_api_error
from ytstudio.services import get_data_service
from ytstudio.ui import console, create_table, time_ago, truncate

app = typer.Typer(help="Comment commands")

# comments.setModerationStatus accepts up to 50 ids per call (50 quota units each call).
MODERATION_BATCH_SIZE = 50
# commentThreads.list / comments.list with id= accept a comma-separated list. Keep it bounded.
LOOKUP_BATCH_SIZE = 50


class SortOrder(StrEnum):
    relevance = "relevance"
    time = "time"


class ModerationStatus(StrEnum):
    published = "published"
    held = "held"
    spam = "spam"

    def to_api_value(self) -> str:
        """Convert to YouTube API moderationStatus value"""
        return {"published": "published", "held": "heldForReview", "spam": "likelySpam"}[self.value]


@dataclass
class Comment:
    id: str
    author: str
    text: str
    likes: int
    published_at: str
    video_id: str = ""
    author_channel_id: str = ""
    reply_count: int = 0
    has_link: bool = False
    off_youtube_link: bool = False
    link_hosts: list[str] = field(default_factory=list)
    duplicate_of: str | None = None
    impersonation_suspect: bool = False


@dataclass
class Owner:
    id: str
    names: list[str]


def get_owner(service) -> Owner:
    response = api(service.channels().list(part="id,snippet", mine=True))
    if not response.get("items"):
        console.print("[red]No channel found[/red]")
        raise typer.Exit(1)
    item = response["items"][0]
    snippet = item.get("snippet", {})
    names = [n for n in (snippet.get("title"), snippet.get("customUrl")) if n]
    return Owner(id=item["id"], names=names)


def _parse_comment(comment_id: str, snippet: dict, reply_count: int = 0) -> Comment:
    return Comment(
        id=comment_id,
        author=snippet.get("authorDisplayName", ""),
        # The API does not always return textOriginal. textDisplay is the fallback.
        text=snippet.get("textOriginal", snippet.get("textDisplay", "")),
        likes=snippet.get("likeCount", 0),
        published_at=snippet.get("publishedAt", ""),
        video_id=snippet.get("videoId", ""),
        author_channel_id=snippet.get("authorChannelId", {}).get("value", ""),
        reply_count=reply_count,
    )


def _parse_thread(item: dict) -> Comment:
    snippet = item["snippet"]
    return _parse_comment(
        item["id"], snippet["topLevelComment"]["snippet"], snippet.get("totalReplyCount", 0)
    )


def add_signals(comments: list[Comment], owner: Owner | None) -> None:
    duplicates = comment_signals.duplicate_map(comments)
    for c in comments:
        c.link_hosts = comment_signals.link_hosts(c.text)
        c.has_link = bool(c.link_hosts)
        c.off_youtube_link = any(not comment_signals.is_youtube_host(h) for h in c.link_hosts)
        c.duplicate_of = duplicates.get(c.id)
        if owner:
            c.impersonation_suspect = comment_signals.impersonation_suspect(
                c.author, c.author_channel_id, owner.id, owner.names
            )


def _iter_pages(request_fn, params: dict) -> Iterator[dict]:
    """Yield items across all pages of a list call."""
    token = None
    while True:
        page_params = {**params, "pageToken": token} if token else params
        response = api(request_fn(**page_params))
        yield from response.get("items", [])
        token = response.get("nextPageToken")
        if not token:
            return


def _owner_replied(service, item: dict, owner_id: str) -> bool:
    replies = item.get("replies", {}).get("comments", [])
    if any(r["snippet"].get("authorChannelId", {}).get("value") == owner_id for r in replies):
        return True
    if item["snippet"].get("totalReplyCount", 0) <= len(replies):
        return False
    # The replies part holds only a few replies. Page through the rest.
    params = {"part": "snippet", "parentId": item["id"], "maxResults": 100}
    for reply in _iter_pages(service.comments().list, params):
        if reply["snippet"].get("authorChannelId", {}).get("value") == owner_id:
            return True
    return False


def fetch_comments(
    data_service,
    video_id: str | None = None,
    limit: int = 100,
    order: SortOrder = SortOrder.relevance,
    moderation_status: ModerationStatus = ModerationStatus.published,
    owner: Owner | None = None,
    unanswered: bool = False,
) -> list[Comment]:
    """List comment threads, following nextPageToken until `limit` comments are collected."""
    params = {
        "part": "snippet,replies" if unanswered else "snippet",
        "textFormat": "plainText",
        "maxResults": 100 if unanswered else min(limit, 100),
        "order": order.value,
    }
    if video_id:
        params["videoId"] = video_id
    else:
        params["allThreadsRelatedToChannelId"] = (owner or get_owner(data_service)).id
    if moderation_status != ModerationStatus.published:
        params["moderationStatus"] = moderation_status.to_api_value()

    comments = []
    try:
        for item in _iter_pages(data_service.commentThreads().list, params):
            c = _parse_thread(item)
            if unanswered and (
                c.author_channel_id == owner.id or _owner_replied(data_service, item, owner.id)
            ):
                continue
            comments.append(c)
            if len(comments) >= limit:
                break
    except HttpError as e:
        handle_api_error(e)
    except Exception as e:
        console.print(f"[yellow]Could not fetch comments (may be disabled): {e}[/yellow]")
        raise typer.Exit(1) from None
    return comments


@app.command("list")
def list_comments(
    video_id: str = typer.Option(None, "--video", "-v", help="Filter by video ID"),
    status: ModerationStatus = typer.Option(
        ModerationStatus.published, "--status", help="Moderation status: published, held, spam"
    ),
    limit: int = typer.Option(20, "--limit", "-n", help="Number of comments"),
    sort: SortOrder = typer.Option(SortOrder.time, "--sort", "-s", help="Sort order"),
    unanswered: bool = typer.Option(
        False, "--unanswered", help="Show only threads that have no reply from the channel owner"
    ),
    output: str = typer.Option("table", "--output", "-o", help="Output format: table, json"),
):
    """List comments across channel or for a specific video"""
    if sort == SortOrder.relevance and not video_id:
        console.print("[red]--sort relevance requires --video (YouTube API limitation)[/red]")
        raise typer.Exit(1)
    if unanswered and status != ModerationStatus.published:
        console.print("[red]--unanswered works only with published comments[/red]")
        raise typer.Exit(1)

    service = get_data_service()
    owner = get_owner(service)
    comments = fetch_comments(service, video_id, limit, sort, status, owner, unanswered)
    add_signals(comments, owner)

    if output == "json":
        print(json.dumps([asdict(c) for c in comments], indent=2))
        return

    status_label = {"published": "Published", "held": "Held for Review", "spam": "Likely Spam"}
    label = status_label.get(status.value, status.value)
    if unanswered:
        label = f"Unanswered {label}"
    scope = f"video {video_id}" if video_id else "channel"
    console.print(f"\n[bold]{label} Comments ({len(comments)})[/bold] — {scope}\n")

    table = create_table()
    table.add_column("ID", style="yellow")
    if not video_id:
        table.add_column("Video", style="cyan")
    table.add_column("Author")
    table.add_column("Posted")
    table.add_column("Comment")

    for c in comments:
        date = f"{c.published_at[:16].replace('T', ' ')} ({time_ago(c.published_at)})"
        row = [c.id]
        if not video_id:
            row.append(c.video_id)
        row += [c.author, date, truncate(c.text, 80)]
        table.add_row(*row)

    console.print(table)


# --- moderation: preview, write-ahead log, batched apply ---


def _chunks(items: list, size: int) -> Iterator[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _log_lookup(ids: set[str]) -> dict[str, Comment]:
    """Latest logged copy of each id, so a rejected comment can still be previewed for undo."""
    found = {}
    for r in config.read_moderation_log():
        if r.get("phase") == "intent" and r.get("id") in ids:
            found[r["id"]] = Comment(
                id=r["id"],
                author=r.get("author", ""),
                text=r.get("text", ""),
                likes=0,
                published_at=r.get("published_at", ""),
                video_id=r.get("video_id", ""),
                author_channel_id=r.get("author_channel_id", ""),
            )
    return found


def resolve_comments(service, ids: list[str], owner: Owner) -> tuple[dict[str, Comment], set[str]]:
    """Look up comment ids so the preview and the log show API truth, not caller input.

    Order: threads by id, comments by id (replies), the held and spam queues, then the
    local moderation log. Returns (found, from_log) where from_log marks log-only hits.
    """
    found: dict[str, Comment] = {}

    def missing() -> list[str]:
        return [i for i in ids if i not in found]

    for chunk in _chunks(missing(), LOOKUP_BATCH_SIZE):
        resp = api(
            service.commentThreads().list(
                part="snippet", id=",".join(chunk), textFormat="plainText"
            )
        )
        for item in resp.get("items", []):
            found[item["id"]] = _parse_thread(item)

    for chunk in _chunks(missing(), LOOKUP_BATCH_SIZE):
        resp = api(
            service.comments().list(part="snippet", id=",".join(chunk), textFormat="plainText")
        )
        for item in resp.get("items", []):
            found[item["id"]] = _parse_comment(item["id"], item["snippet"])

    if missing():
        # The docs do not say if id lookups return held comments. The queues do.
        owner_id = owner.id
        for status in (ModerationStatus.held, ModerationStatus.spam):
            params = {
                "part": "snippet",
                "textFormat": "plainText",
                "allThreadsRelatedToChannelId": owner_id,
                "moderationStatus": status.to_api_value(),
                "maxResults": 100,
            }
            wanted = set(missing())
            for item in _iter_pages(service.commentThreads().list, params):
                if item["id"] in wanted:
                    found[item["id"]] = _parse_thread(item)
                    wanted.discard(item["id"])
                    if not wanted:
                        break
            if not missing():
                break

    from_log = set()
    if missing():
        logged = _log_lookup(set(missing()))
        found.update(logged)
        from_log = set(logged)
    return found, from_log


def _flags(c: Comment, from_log: bool) -> str:
    flags = []
    if c.off_youtube_link:
        flags.append("link:" + ",".join(c.link_hosts))
    elif c.has_link:
        flags.append("link:youtube")
    if c.duplicate_of:
        flags.append(f"dup:{c.duplicate_of}")
    if c.impersonation_suspect:
        flags.append("impersonation?")
    if from_log:
        flags.append("from log")
    return " ".join(flags)


def _print_preview(comments: list[Comment], from_log: set[str], action: str) -> None:
    console.print(f"\n[bold]{action} {len(comments)} comment(s)[/bold]\n")
    table = create_table()
    table.add_column("ID", style="yellow")
    table.add_column("Video", style="cyan")
    table.add_column("Author")
    table.add_column("Flags")
    table.add_column("Comment")
    for c in comments:
        table.add_row(
            c.id, c.video_id, c.author, _flags(c, c.id in from_log), truncate(c.text, 100)
        )
    console.print(table)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _api_error_text(error: Exception) -> str:
    if isinstance(error, RefreshError):
        return "session expired or revoked"
    if not isinstance(error, HttpError):
        return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    details = error.error_details[0] if getattr(error, "error_details", None) else {}
    reason = details.get("reason") if isinstance(details, dict) else None
    return f"HTTP {error.resp.status}" + (f" {reason}" if reason else "")


@dataclass
class ModerationResult:
    applied: list[str] = field(default_factory=list)
    # Sent, but the call failed with a 5xx or a network error: the change may have landed.
    unknown: list[str] = field(default_factory=list)
    # Never sent, or refused by the API (4xx, auth).
    unapplied: list[str] = field(default_factory=list)
    error: str | None = None


def _outcome_unknown(error: Exception) -> bool:
    if isinstance(error, HttpError):
        return error.resp.status >= 500
    return not isinstance(error, RefreshError)


def _set_moderation_status(
    service, comments: list[Comment], action: str, status: str, ban_author: bool
) -> ModerationResult:
    """Apply in batches. Log each batch before its call. Stop at the first failed batch."""
    result = ModerationResult()
    batches = list(_chunks(comments, MODERATION_BATCH_SIZE))
    for n, batch in enumerate(batches):
        ids = [c.id for c in batch]
        config.append_moderation_log(
            [
                {
                    "ts": _now(),
                    "phase": "intent",
                    "action": action,
                    "ban": ban_author,
                    "id": c.id,
                    "author": c.author,
                    "author_channel_id": c.author_channel_id,
                    "video_id": c.video_id,
                    "published_at": c.published_at,
                    "text": c.text,
                }
                for c in batch
            ]
        )
        params = {"id": ",".join(ids), "moderationStatus": status}
        if ban_author and status == "rejected":
            params["banAuthor"] = True
        try:
            service.comments().setModerationStatus(**params).execute()
        except (HttpError, RefreshError, OSError, httplib2.HttpLib2Error) as e:
            result.error = _api_error_text(e)
            phase = "unknown" if _outcome_unknown(e) else "failed"
            config.append_moderation_log(
                [
                    {"ts": _now(), "phase": phase, "action": action, "id": i, "error": result.error}
                    for i in ids
                ]
            )
            (result.unknown if phase == "unknown" else result.unapplied).extend(ids)
            result.unapplied.extend(c.id for b in batches[n + 1 :] for c in b)
            return result
        config.append_moderation_log(
            [{"ts": _now(), "phase": "applied", "action": action, "id": i} for i in ids]
        )
        result.applied.extend(ids)
    return result


def _moderate(comment_ids: list[str], action: str, status: str, ban: bool, execute: bool) -> None:
    ids = list(dict.fromkeys(comment_ids))
    service = get_data_service()
    owner = get_owner(service)
    found, from_log = resolve_comments(service, ids, owner)
    comments = [found[i] for i in ids if i in found]
    unresolved = [i for i in ids if i not in found]
    add_signals(comments, owner)

    label = f"{'Would ' if not execute else ''}{action}" + (" and ban the author of" if ban else "")
    _print_preview(comments, from_log, label[0].upper() + label[1:])

    if unresolved:
        console.print(
            f"\n[red]The CLI did not find {len(unresolved)} id(s) in the API or in the "
            "moderation log. The CLI changed nothing.[/red]\n" + " ".join(unresolved)
        )
        raise typer.Exit(1)

    if not execute:
        console.print(
            f"\n[dim]Dry run. Run with --execute to apply "
            f"({len(list(_chunks(comments, MODERATION_BATCH_SIZE)))} call(s), "
            f"50 quota units each).[/dim]"
        )
        return

    result = _set_moderation_status(service, comments, action, status, ban)
    past = {"reject": "rejected", "publish": "published"}[action]
    console.print(f"\n{len(result.applied)} comment(s) {past}")
    if result.error:
        console.print(f"[red]Stopped: {result.error}.[/red]")
    if result.unknown:
        console.print(
            f"[yellow]{len(result.unknown)} comment(s) have status unknown, check:[/yellow]\n"
            + " ".join(result.unknown)
        )
    if result.unapplied:
        console.print(
            f"[red]{len(result.unapplied)} comment(s) are not {past}:[/red]\n"
            + " ".join(result.unapplied)
        )
    console.print(f"[dim]Log: {config.moderation_log_path()}[/dim]")
    if result.error:
        raise typer.Exit(1)


@app.command()
def publish(
    comment_ids: list[str] = typer.Argument(help="Comment IDs to publish"),
    execute: bool = typer.Option(False, "--execute", help="Apply changes (default is dry-run)"),
):
    """Publish held comments (approve for public view). The default is a dry run."""
    _moderate(comment_ids, "publish", "published", ban=False, execute=execute)


@app.command()
def reject(
    comment_ids: list[str] = typer.Argument(help="Comment IDs to reject"),
    ban: bool = typer.Option(False, "--ban", help="Also ban the comment author"),
    execute: bool = typer.Option(False, "--execute", help="Apply changes (default is dry-run)"),
):
    """Reject comments (hide from public view). The default is a dry run."""
    _moderate(comment_ids, "reject", "rejected", ban=ban, execute=execute)


@app.command()
def reply(
    comment_id: str = typer.Argument(
        help="Top-level comment ID to reply to (from 'comments list')"
    ),
    text: str = typer.Option(..., "--text", "-t", help="Reply text"),
    execute: bool = typer.Option(False, "--execute", help="Post the reply (default is dry-run)"),
):
    """Reply to a top-level comment. The default is a dry run.

    Replies are flat on YouTube: COMMENT_ID must be a top-level comment id
    (the id shown by 'comments list'), not the id of another reply.
    """
    service = get_data_service()
    if not execute:
        resp = api(
            service.commentThreads().list(part="snippet", id=comment_id, textFormat="plainText")
        )
        items = resp.get("items", [])
        if items:
            parent = _parse_thread(items[0])
            console.print(f"\n[bold]Comment[/bold] {parent.id} by {parent.author}:\n{parent.text}")
        else:
            console.print(
                f"\n[yellow]The API did not return comment {comment_id} for this id.[/yellow]"
            )
        console.print(f"\n[bold]Would reply:[/bold]\n{text}")
        console.print("\n[dim]Dry run. Run with --execute to post (50 quota units).[/dim]")
        return
    try:
        response = api(
            service.comments().insert(
                part="snippet",
                body={"snippet": {"parentId": comment_id, "textOriginal": text}},
            )
        )
    except HttpError as e:
        if e.resp.status in (400, 404):
            console.print(
                f"[red]Could not reply to '{comment_id}'.[/red] Pass a top-level "
                "comment id from 'comments list' (not a reply id)."
            )
            raise typer.Exit(1) from None
        handle_api_error(e)
    console.print(f"Reply posted: {response['id']}")
