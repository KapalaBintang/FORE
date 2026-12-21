class LLMError(Exception):
    """Base exception for LLM gateway failures."""


class LLMConfigError(LLMError):
    """Raised when LLM configuration is missing or violates model policy."""


class QuotaExceeded(LLMError):
    """Raised when the local UTC daily LLM request quota has been reached."""


class CacheMissError(LLMError):
    """Raised in replay cache mode when no cached response exists."""


class LLMUnavailable(LLMError):
    """Raised when primary and fallback models fail after retries."""


class StructuredOutputError(LLMError):
    """Raised when structured output fails Pydantic validation after retry."""

    def __init__(self, message: str, *, requests_made: int = 2) -> None:
        super().__init__(message)
        self.requests_made = requests_made
