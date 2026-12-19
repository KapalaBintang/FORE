import app


def test_package_version_is_non_empty() -> None:
    assert isinstance(app.__version__, str)
    assert app.__version__
