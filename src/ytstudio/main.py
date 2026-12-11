import atexit

import typer
from googleapiclient.errors import HttpError
from oauthlib.oauth2 import OAuth2Error
from rich.console import Console

from ytstudio.api import authenticate, get_status
from ytstudio.commands import analytics, comments, livestreams, playlists, profile, videos
from ytstudio.config import migrate_legacy_credentials, setup_credentials
from ytstudio.version import get_current_version, is_update_available

app = typer.Typer(
    name="ytstudio",
    help="Manage your YouTube channel from the terminal",
    no_args_is_help=True,
    rich_markup_mode="markdown",
)

console = Console()

app.add_typer(videos.app, name="videos")
app.add_typer(analytics.app, name="analytics")
app.add_typer(comments.app, name="comments")
app.add_typer(livestreams.app, name="livestreams")
app.add_typer(playlists.app, name="playlists")
app.add_typer(profile.app, name="profile")


@app.command()
def init(
    client_secrets_file: str = typer.Option(
        None,
        "--client-secrets",
        "-c",
        help="Path to Google OAuth client secrets JSON file",
    ),
):
    """Initialize with Google OAuth credentials"""
    setup_credentials(client_secrets_file)


@app.command()
def login(
    headless: bool = typer.Option(
        False,
        "--headless",
        help="Authenticate by pasting a redirect URL from another browser",
    ),
):
    """Authenticate with YouTube via OAuth"""
    authenticate(headless=headless)


@app.command()
def status():
    """Show current authentication status"""
    get_status()


@app.command()
def mcp():
    """Run an MCP server over stdio, for AI agents (needs the mcp extra)"""
    try:
        from ytstudio.mcp_server import run  # noqa: PLC0415 - optional extra
    except ModuleNotFoundError as error:
        if not (error.name or "").startswith("mcp"):
            raise
        # stdout belongs to the MCP client; report on stderr.
        typer.echo(
            "The MCP server needs the mcp extra. Install it with: "
            "uv tool install 'ytstudio-cli[mcp]'",
            err=True,
        )
        raise typer.Exit(1) from None
    run()


_update_state = {"registered": False}


def _show_update_notification():
    try:
        available, latest = is_update_available()
        if available:
            console.print(
                f"\n[cyan]Update available: {get_current_version()} → {latest}[/cyan]\n"
                f"Run: [bold]uv tool upgrade ytstudio-cli[/bold]"
            )
    except Exception:
        pass  # Silent on errors


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    show_version: bool = typer.Option(False, "--version", "-v", help="Show version"),
):
    """ytstudio - Manage your YouTube channel from the terminal"""
    if show_version:
        console.print(f"ytstudio v{get_current_version()}")
        raise typer.Exit()

    migrate_legacy_credentials()

    # The update notice prints to stdout, which is the MCP wire for 'mcp'.
    if ctx.invoked_subcommand != "mcp" and not _update_state["registered"]:
        atexit.register(_show_update_notification)
        _update_state["registered"] = True


def cli():
    # Error boundary: turn expected API/OAuth failures into one clean line.
    # Unexpected exceptions keep their traceback.
    try:
        app()
    except HttpError as error:
        message = error.reason or f"YouTube API request failed (HTTP {error.resp.status})."
        console.print(f"[red]{message}[/red]")
        raise SystemExit(1) from None
    except OAuth2Error as error:
        message = getattr(error, "description", "") or str(error)
        console.print(f"[red]Authorization failed: {message}[/red]")
        raise SystemExit(1) from None


if __name__ == "__main__":
    cli()
