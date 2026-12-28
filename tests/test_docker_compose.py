from pathlib import Path
from typing import Any

import yaml

COMPOSE_PATH = Path("docker-compose.yml")
SELF_HOST_COMPOSE_PATH = Path("docker-compose.self-host.yml")
DOCKERIGNORE_PATH = Path(".dockerignore")


def _load_compose(path: Path = COMPOSE_PATH) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_all_published_ports_bind_to_loopback_127_0_0_1() -> None:
    for compose_path in (COMPOSE_PATH, SELF_HOST_COMPOSE_PATH):
        compose = _load_compose(compose_path)
        services = compose.get("services") or {}
        assert services, f"Expected services in {compose_path}"

        published_count = 0
        for svc_name, svc in services.items():
            ports = svc.get("ports") or []
            for entry in ports:
                published_count += 1
                if isinstance(entry, str):
                    assert entry.startswith("127.0.0.1:"), (
                        f"{compose_path}: service {svc_name!r} publishes port {entry!r} "
                        "without 127.0.0.1 host binding"
                    )
                elif isinstance(entry, dict):
                    assert entry.get("host_ip") == "127.0.0.1", (
                        f"{compose_path}: service {svc_name!r} publishes port {entry!r} "
                        "without host_ip=127.0.0.1"
                    )
                else:
                    raise AssertionError(f"Unsupported port entry on {svc_name!r}: {entry!r}")

        assert published_count >= 2


def test_obs_secrets_require_env_vars_without_hardcoded_defaults() -> None:
    compose = _load_compose(COMPOSE_PATH)
    services = compose["services"]
    for svc_name in ("langfuse-web", "langfuse-worker"):
        env = services[svc_name]["environment"]
        for key, env_var in (
            ("NEXTAUTH_SECRET", "LANGFUSE_NEXTAUTH_SECRET"),
            ("SALT", "LANGFUSE_SALT"),
            ("ENCRYPTION_KEY", "LANGFUSE_ENCRYPTION_KEY"),
        ):
            raw = str(env[key])
            assert raw == f"${{{env_var}}}", (
                f"{svc_name}.environment.{key} must reference env var ${{{env_var}}} "
                f"with no hardcoded fallback default (got {raw!r})"
            )


def test_compose_marks_default_credentials_as_local_development_only() -> None:
    for compose_path in (COMPOSE_PATH, SELF_HOST_COMPOSE_PATH):
        text = compose_path.read_text(encoding="utf-8").lower()
        assert "local development only" in text


def test_self_host_compose_has_no_hardcoded_api_keys() -> None:
    compose = _load_compose(SELF_HOST_COMPOSE_PATH)
    app_env = compose["services"]["app"]["environment"]
    assert app_env["SELF_HOST"] == "true"
    for secret_var in ("OPENROUTER_API_KEY", "GITHUB_TOKEN"):
        val = str(app_env[secret_var])
        assert val.startswith(f"${{{secret_var}"), (
            f"Self-host compose must pass {secret_var} via env substitution, got {val!r}"
        )


def test_dockerignore_excludes_secrets_cache_and_eval_results() -> None:
    lines = {
        line.strip().rstrip("/")
        for line in DOCKERIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert ".env" in lines
    assert ".cache" in lines
    assert "evals/results" in lines
