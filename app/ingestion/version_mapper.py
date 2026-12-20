from collections.abc import Sequence

from packaging.version import InvalidVersion, Version

from app.ingestion.models import TagMatch


def _dedupe_tags(release_tags: Sequence[str], tags: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for tag in (*release_tags, *tags):
        if tag and tag not in seen:
            seen.add(tag)
            ordered.append(tag)
    return ordered


def _package_variants(package: str) -> list[str]:
    lowered = package.strip().lower()
    variants = [lowered, lowered.replace("_", "-"), lowered.replace("-", "_")]
    return list(dict.fromkeys(v for v in variants if v))


def _strip_known_prefix(tag: str, pkg_variants: list[str]) -> str:
    lowered = tag.lower()
    prefixes = [
        *[f"{pkg}-v" for pkg in pkg_variants],
        *[f"{pkg}-" for pkg in pkg_variants],
        *[f"{pkg}_v" for pkg in pkg_variants],
        *[f"{pkg}_" for pkg in pkg_variants],
        *[f"{pkg}/v" for pkg in pkg_variants],
        *[f"{pkg}/" for pkg in pkg_variants],
        "release-v",
        "release-",
        "release/v",
        "release/",
        "rel-v",
        "rel-",
        "v",
        "r",
    ]
    for prefix in prefixes:
        if lowered.startswith(prefix) and len(tag) > len(prefix):
            return tag[len(prefix) :]
    return tag


def map_version_to_tag(
    package: str,
    version: str,
    tags: Sequence[str],
    release_tags: Sequence[str] = (),
) -> TagMatch:
    candidates = _dedupe_tags(release_tags, tags)
    if not candidates:
        return TagMatch(
            version=version,
            tag=None,
            matched=False,
            confidence="none",
            strategy="unmatched",
            reason=f"No git tags or GitHub releases available to match version {version!r}.",
        )

    lowered_map: dict[str, str] = {}
    for tag in candidates:
        lowered_map.setdefault(tag.lower(), tag)

    ver_clean = version.strip()
    ver_lower = ver_clean.lower()
    pkg_variants = _package_variants(package)

    high_confidence_rules: list[tuple[str, list[str]]] = [
        ("exact", [ver_lower]),
        ("v_prefix", [f"v{ver_lower}"]),
        (
            "package_prefix",
            [
                pattern
                for pkg in pkg_variants
                for pattern in (
                    f"{pkg}-{ver_lower}",
                    f"{pkg}-v{ver_lower}",
                    f"{pkg}_{ver_lower}",
                    f"{pkg}_v{ver_lower}",
                    f"{pkg}/{ver_lower}",
                    f"{pkg}/v{ver_lower}",
                )
            ],
        ),
        (
            "release_prefix",
            [
                f"release-{ver_lower}",
                f"release-v{ver_lower}",
                f"release/{ver_lower}",
                f"release/v{ver_lower}",
                f"rel-{ver_lower}",
                f"r{ver_lower}",
            ],
        ),
    ]

    for strategy, patterns in high_confidence_rules:
        for pattern in patterns:
            if pattern in lowered_map:
                return TagMatch(
                    version=ver_clean,
                    tag=lowered_map[pattern],
                    matched=True,
                    confidence="high",
                    strategy=strategy,
                )

    try:
        target_version = Version(ver_clean)
    except InvalidVersion:
        return TagMatch(
            version=ver_clean,
            tag=None,
            matched=False,
            confidence="none",
            strategy="unmatched",
            reason=f"No git tag or GitHub release matched version {ver_clean!r}.",
        )

    normalized_matches: list[str] = []
    for tag in candidates:
        stripped = _strip_known_prefix(tag, pkg_variants)
        try:
            if Version(stripped) == target_version:
                normalized_matches.append(tag)
        except InvalidVersion:
            continue

    if len(normalized_matches) == 1:
        return TagMatch(
            version=ver_clean,
            tag=normalized_matches[0],
            matched=True,
            confidence="medium",
            strategy="normalized",
        )
    if len(normalized_matches) > 1:
        joined = ", ".join(normalized_matches[:5])
        return TagMatch(
            version=ver_clean,
            tag=None,
            matched=False,
            confidence="none",
            strategy="ambiguous",
            reason=f"Multiple candidate tags matched version {ver_clean!r}: {joined}.",
        )

    return TagMatch(
        version=ver_clean,
        tag=None,
        matched=False,
        confidence="none",
        strategy="unmatched",
        reason=f"No git tag or GitHub release matched version {ver_clean!r}.",
    )


def map_version_window(
    package: str,
    from_version: str,
    to_version: str,
    tags: Sequence[str],
    release_tags: Sequence[str] = (),
) -> tuple[TagMatch, TagMatch]:
    return (
        map_version_to_tag(package, from_version, tags, release_tags),
        map_version_to_tag(package, to_version, tags, release_tags),
    )
