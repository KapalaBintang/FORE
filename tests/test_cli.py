from typer.testing import CliRunner

from app import __version__
from app.cli import app

runner = CliRunner()


def test_help_lists_version_command() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "repo-analyst" in result.stdout
    assert "version" in result.stdout


def test_version_command_outputs_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"repo-analyst {__version__}"
