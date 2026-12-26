from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from app.guardrails.policy import PolicyViolationError

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_LOCALHOST_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    name: str
    label: str
    base_url: str
    default_model_hint: str


ALLOWED_PROVIDERS: dict[str, ProviderSpec] = {
    "openrouter": ProviderSpec(
        name="openrouter",
        label="OpenRouter",
        base_url=OPENROUTER_BASE_URL,
        default_model_hint="nvidia/nemotron-3.5-super-vl:free",
    ),
    "openai": ProviderSpec(
        name="openai",
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        default_model_hint="gpt-4o-mini",
    ),
    "groq": ProviderSpec(
        name="groq",
        label="Groq",
        base_url="https://api.groq.com/openai/v1",
        default_model_hint="llama-3.3-70b-versatile",
    ),
    "together": ProviderSpec(
        name="together",
        label="Together AI",
        base_url="https://api.together.xyz/v1",
        default_model_hint="meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo",
    ),
    "fireworks": ProviderSpec(
        name="fireworks",
        label="Fireworks AI",
        base_url="https://api.fireworks.ai/inference/v1",
        default_model_hint="accounts/fireworks/models/llama-v3p3-70b-instruct",
    ),
    "mistral": ProviderSpec(
        name="mistral",
        label="Mistral AI",
        base_url="https://api.mistral.ai/v1",
        default_model_hint="mistral-small-latest",
    ),
}


@dataclass(frozen=True, slots=True)
class ResolvedProvider:
    provider: str
    base_url: str
    is_custom: bool = False


def list_allowed_providers() -> list[dict[str, str]]:
    """Return metadata for hosted-mode allowlisted OpenAI-compatible providers."""
    return [
        {
            "id": spec.name,
            "label": spec.label,
            "base_url": spec.base_url,
            "default_model_hint": spec.default_model_hint,
        }
        for spec in ALLOWED_PROVIDERS.values()
    ]


def _validate_custom_base_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned) or "\\" in cleaned:
        raise PolicyViolationError(
            "invalid_input",
            "Malformed custom LLM base_url.",
            hint="Provide a valid https:// URL (or http://localhost in SELF_HOST mode).",
        )
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        raise PolicyViolationError(
            "not_allowed",
            "Embedded credentials in LLM base_url are forbidden.",
            hint="Send API keys only in the X-LLM-Api-Key header.",
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise PolicyViolationError("invalid_input", "Custom LLM base_url must include a hostname.")

    is_local = host in _LOCALHOST_HOSTS
    if scheme == "http" and not is_local:
        raise PolicyViolationError(
            "not_allowed",
            "Plain HTTP custom base_url is allowed only for localhost/127.0.0.1 in SELF_HOST mode.",
            hint="Use https:// for remote self-hosted endpoints.",
        )
    if scheme not in {"https", "http"}:
        raise PolicyViolationError(
            "not_allowed",
            f"Unsupported scheme {scheme or '<empty>'!r} for custom LLM base_url.",
            hint="Only https:// (or local http://localhost) is allowed.",
        )
    # Block link-local / cloud metadata IP ranges even in self-host mode.
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise PolicyViolationError(
                "not_allowed",
                f"Blocked unsafe IP target {host!r} for LLM base_url.",
            )
    except ValueError:
        pass

    return cleaned.rstrip("/")


def resolve_provider_endpoint(
    provider: str | None = None,
    *,
    custom_base_url: str | None = None,
    self_host: bool = False,
) -> ResolvedProvider:
    """Resolve an LLM provider to its base URL, blocking custom URLs unless SELF_HOST=true."""
    cleaned_url = (custom_base_url or "").strip()
    if cleaned_url:
        if not self_host:
            raise PolicyViolationError(
                "not_allowed",
                "Custom LLM base_url is forbidden in hosted mode to prevent SSRF.",
                hint=(
                    f"Use an allowlisted provider ({', '.join(sorted(ALLOWED_PROVIDERS))}) "
                    "or deploy with SELF_HOST=true."
                ),
            )
        validated_url = _validate_custom_base_url(cleaned_url)
        provider_name = (provider or "custom").strip().lower() or "custom"
        return ResolvedProvider(provider=provider_name, base_url=validated_url, is_custom=True)

    normalized_provider = (provider or "openrouter").strip().lower() or "openrouter"
    spec = ALLOWED_PROVIDERS.get(normalized_provider)
    if spec is None:
        raise PolicyViolationError(
            "not_allowed",
            f"Provider {normalized_provider!r} is not on the hosted allowlist.",
            hint=f"Allowed providers: {', '.join(sorted(ALLOWED_PROVIDERS))}.",
        )
    return ResolvedProvider(provider=spec.name, base_url=spec.base_url, is_custom=False)
