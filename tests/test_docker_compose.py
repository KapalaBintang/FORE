from pathlib import Path
from typing import Any

import yaml

COMPOSE_PATH = Path("docker-compose.yml")


def _load_compose() -> dict[str, Any]:
    loaded = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_all_published_ports_bind_to_loopback_127_0_0_1() -> None:
    compose = _load_compose()
    services = compose.get("services") or {}
    assert services, "Expected services in docker-compose.yml"

    published_count = 0
    for svc_name, svc in services.items():
        ports = svc.get("ports") or []
        for entry in ports:
            published_count += 1
            if isinstance(entry, str):
                assert entry.startswith("127.0.0.1:"), (
                    f"Service {svc_name!r} publishes port {entry!r} without 127.0.0.1 host binding"
                )
            elif isinstance(entry, dict):
                assert entry.get("host_ip") == "127.0.0.1", (
                    f"Service {svc_name!r} publishes port {entry!r} without host_ip=127.0.0.1"
                )
            else:
                raise AssertionError(f"Unsupported port entry on {svc_name!r}: {entry!r}")

    assert published_count >= 2


def test_obs_secrets_require_env_vars_without_hardcoded_defaults() -> None:
    compose = _load_compose()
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
    text = COMPOSE_PATH.read_text(encoding="utf-8").lower()
    assert "local development only" in text
