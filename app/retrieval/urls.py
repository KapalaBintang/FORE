from urllib.parse import urlparse, urlunparse


def normalize_url(url: str) -> str:
    """Normalize a URL by lowercasing scheme/host, stripping fragments, and trailing slashes."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if parsed.port is not None:
        is_default = (scheme == "http" and parsed.port == 80) or (
            scheme == "https" and parsed.port == 443
        )
        netloc = hostname if is_default else f"{hostname}:{parsed.port}"
    else:
        netloc = hostname or parsed.netloc.lower()

    path = parsed.path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))
