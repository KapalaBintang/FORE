class IngestionError(Exception):
    """Base error for ingestion failures."""


class InvalidInputError(IngestionError):
    """Raised when user-supplied package, version, or repo input is invalid."""


class PackageNotFoundError(IngestionError):
    """Raised when a package does not exist on PyPI."""


class VersionNotFoundError(IngestionError):
    """Raised when one or more requested versions do not exist on PyPI."""


class RepoResolutionError(IngestionError):
    """Raised when a GitHub repository cannot be resolved for a package."""


class GitHubAPIError(IngestionError):
    """Raised when a GitHub API request fails after retries."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubRequestBudgetExceeded(GitHubAPIError):
    """Raised when a client reaches its configured per-run GitHub request cap."""
