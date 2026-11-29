import os
import subprocess
from pathlib import Path

import typer

from ytstudio import config
from ytstudio.api import authenticate, get_status
from ytstudio.ui import console, create_table, dim, success_message

app = typer.Typer(help="Manage credential profiles (one per YouTube channel)")


@app.command()
def add(
    name: str = typer.Argument(help="Name for the new profile"),
    headless: bool = typer.Option(
        False,
        "--headless",
        help="Authenticate by pasting a redirect URL from another browser",
    ),
):
    """Authenticate a new profile and switch to it"""
    if not config.is_valid_profile_name(name):
        console.print(
            "[red]Invalid name. Use letters, digits, '-' and '_' "
            "(must start with a letter or digit).[/red]"
        )
        raise typer.Exit(1)
    if config.profile_exists(name):
        console.print(
            f"[red]Profile '{name}' already exists. "
            f"Switch with 'ytstudio profile use {name}'.[/red]"
        )
        raise typer.Exit(1)

    authenticate(headless=headless, profile=name)
    config.set_active_profile(name)
    success_message(f"Profile '{name}' is now active.")


@app.command("list")
def list_profiles():
    """List configured profiles"""
    profiles = config.list_profiles()
    if not profiles:
        console.print("No profiles yet. Run 'ytstudio login' or 'ytstudio profile add <name>'.")
        return

    active = config.get_active_profile()
    table = create_table()
    table.add_column("")
    table.add_column("Name")
    table.add_column("YouTube channel")
    table.add_column("Handle")

    for name in profiles:
        meta = config.load_profile_meta(name)
        marker = "[green]*[/green]" if name == active else " "
        title = meta.get("title") or dim("unknown (run login for this profile)")
        handle = meta.get("custom_url") or ""
        table.add_row(marker, name, title, handle)

    console.print(table)


@app.command()
def use(name: str = typer.Argument(help="Profile to make active")):
    """Switch the active profile"""
    if not config.profile_exists(name):
        console.print(f"[red]No profile named '{name}'. See 'ytstudio profile list'.[/red]")
        raise typer.Exit(1)
    config.set_active_profile(name)
    success_message(f"Active profile: {name}")


@app.command()
def status(name: str = typer.Argument(None, help="Profile name (default: active)")):
    """Show authentication status for a profile"""
    target = name or config.get_active_profile()
    if not config.profile_exists(target):
        console.print(f"[red]No profile named '{target}'. See 'ytstudio profile list'.[/red]")
        raise typer.Exit(1)
    console.print(f"[bold]Profile:[/bold] {target}")
    get_status(target)


@app.command()
def remove(
    name: str = typer.Argument(help="Profile to remove"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Remove a profile and its stored credentials"""
    if not config.profile_exists(name):
        console.print(f"[red]No profile named '{name}'.[/red]")
        raise typer.Exit(1)
    if not force and not typer.confirm(f"Remove profile '{name}' and its stored credentials?"):
        raise typer.Exit()
    config.remove_profile(name)
    success_message(f"Profile '{name}' removed.")


_BRAND_TEMPLATE = """# Brand voice

<!-- Describe the house style an agent should follow when authoring metadata.
     This file is dropped into the agent's context verbatim. Delete these hints. -->

## Audience

## Voice and tone

## Do / don't

## Title conventions

## Description template

## Language
"""

_POLICY_TEMPLATE = """# Moderation policy

<!-- Describe how an agent should triage comments on this channel.
     This file is dropped into the agent's context verbatim. Delete these hints. -->

## Reject

## Leave held

## Never touch

## Always send to me
"""


def _resolve_profile(profile: str | None) -> str:
    target = profile or config.get_active_profile()
    if not config.profile_exists(target):
        console.print(f"[red]No profile named '{target}'. See 'ytstudio profile list'.[/red]")
        raise typer.Exit(1)
    return target


def _markdown_file_app(*, cmd: str, label: str, template: str, load, save, path) -> typer.Typer:
    """show/set/edit commands for one per-profile markdown file (brand.md, moderation.md)."""
    sub = typer.Typer(help=f"Manage per-channel {label.lower()} ({path('x').name})")

    @sub.command("show")
    def show(
        profile: str = typer.Option(None, "--profile", "-p", help="Profile (default: active)"),
    ):
        target = _resolve_profile(profile)
        text = load(target)
        if not text:
            console.print(
                f"[yellow]No {label.lower()} for '{target}'. Set one with "
                f"'ytstudio profile {cmd} edit' or '... {cmd} set --file <path>'.[/yellow]"
            )
            raise typer.Exit(1)
        # Raw stdout so an agent can capture the markdown verbatim for a system prompt.
        print(text)

    show.__doc__ = f"Print the {label.lower()} for a profile"

    @sub.command("set")
    def set_(
        file: str = typer.Option(..., "--file", "-f", help="Path to a markdown file to import"),
        profile: str = typer.Option(None, "--profile", "-p", help="Profile (default: active)"),
    ):
        target = _resolve_profile(profile)
        src = Path(file)
        if not src.is_file():
            console.print(f"[red]File not found: {file}[/red]")
            raise typer.Exit(1)
        save(target, src.read_text())
        success_message(f"{label} set for '{target}'.")

    set_.__doc__ = f"Set {label.lower()} non-interactively from a file"

    @sub.command("edit")
    def edit(
        profile: str = typer.Option(None, "--profile", "-p", help="Profile (default: active)"),
    ):
        target = _resolve_profile(profile)
        if load(target) is None:
            save(target, template)
        file_path = path(target)
        editor = os.environ.get("EDITOR", "vi")
        subprocess.run([editor, str(file_path)], check=False)
        # An editor may rewrite the file with looser permissions; re-assert owner-only.
        if os.name == "posix":
            file_path.chmod(0o600)
        success_message(f"{label} saved for '{target}'.")

    edit.__doc__ = f"Open the {label.lower()} in $EDITOR"
    return sub


app.add_typer(
    _markdown_file_app(
        cmd="brand",
        label="Brand voice",
        template=_BRAND_TEMPLATE,
        load=config.load_brand,
        save=config.save_brand,
        path=config.brand_path,
    ),
    name="brand",
)
app.add_typer(
    _markdown_file_app(
        cmd="policy",
        label="Moderation policy",
        template=_POLICY_TEMPLATE,
        load=config.load_policy,
        save=config.save_policy,
        path=config.policy_path,
    ),
    name="policy",
)
