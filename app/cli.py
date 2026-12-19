import typer

from app import __version__

app = typer.Typer(
    name="repo-analyst",
    help="Produce cited upgrade risk reports for Python packages.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """Upgrade Risk Analyst CLI."""


@app.command()
def version() -> None:
    """Print the installed repo-analyst version."""
    typer.echo(f"repo-analyst {__version__}")
