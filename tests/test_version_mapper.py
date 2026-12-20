from app.ingestion.version_mapper import map_version_to_tag, map_version_window


def test_exact_and_v_prefix_matches() -> None:
    exact = map_version_to_tag("httpx", "0.28.0", ["0.27.0", "0.28.0"])
    assert exact.matched is True
    assert exact.tag == "0.28.0"
    assert exact.confidence == "high"
    assert exact.strategy == "exact"

    v_prefixed = map_version_to_tag("pydantic", "2.10.0", ["v2.9.0", "v2.10.0"])
    assert v_prefixed.matched is True
    assert v_prefixed.tag == "v2.10.0"
    assert v_prefixed.confidence == "high"
    assert v_prefixed.strategy == "v_prefix"


def test_package_and_release_prefix_matches() -> None:
    pkg_match = map_version_to_tag("my-pkg", "1.2.0", ["my_pkg_1.2.0", "my_pkg_1.1.0"])
    assert pkg_match.matched is True
    assert pkg_match.tag == "my_pkg_1.2.0"
    assert pkg_match.confidence == "high"
    assert pkg_match.strategy == "package_prefix"

    rel_match = map_version_to_tag("demo", "1.2.0", ["release-1.2.0"])
    assert rel_match.matched is True
    assert rel_match.tag == "release-1.2.0"
    assert rel_match.confidence == "high"
    assert rel_match.strategy == "release_prefix"


def test_normalized_medium_confidence_match() -> None:
    match = map_version_to_tag("demo", "2.0.0rc1", ["v2.0.0-rc.1", "v1.9.0"])
    assert match.matched is True
    assert match.tag == "v2.0.0-rc.1"
    assert match.confidence == "medium"
    assert match.strategy == "normalized"


def test_ambiguous_normalized_match_does_not_guess() -> None:
    match = map_version_to_tag("demo", "1.2.0", ["v1.2", "1.2.0.0"])
    assert match.matched is False
    assert match.tag is None
    assert match.confidence == "none"
    assert match.strategy == "ambiguous"
    assert match.reason is not None


def test_unmatched_version_never_guesses_nearest() -> None:
    match = map_version_to_tag("demo", "1.2.0", ["v1.1.9", "v1.2.1"])
    assert match.matched is False
    assert match.tag is None
    assert match.confidence == "none"
    assert match.strategy == "unmatched"


def test_map_version_window_uses_release_tags_too() -> None:
    from_match, to_match = map_version_window(
        "demo",
        "1.0.0",
        "2.0.0",
        tags=["v1.0.0"],
        release_tags=["v2.0.0"],
    )
    assert from_match.tag == "v1.0.0"
    assert to_match.tag == "v2.0.0"
