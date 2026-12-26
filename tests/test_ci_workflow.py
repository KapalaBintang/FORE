from pathlib import Path

import yaml


def test_ci_workflow_has_web_job_with_ci_typecheck_unit_build_playwright_e2e() -> None:
    ci_path = Path(".github/workflows/ci.yml")
    data = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    assert "web" in jobs, "Expected a 'web' job in .github/workflows/ci.yml"

    web_job = jobs["web"]
    steps = web_job.get("steps") or []
    uses_list = [str(s.get("uses") or "") for s in steps]
    run_cmds = [str(s.get("run") or "") for s in steps if s.get("run")]

    assert any(u.startswith("actions/checkout@") for u in uses_list)
    assert any(u.startswith("actions/setup-node@") for u in uses_list)

    expected_patterns = [
        "npm ci",
        "npm run typecheck",
        "npm test",
        "npm run build",
        "playwright install",
        "npm run test:e2e",
    ]
    matched_indices: list[int] = []
    for pattern in expected_patterns:
        idx = next((i for i, cmd in enumerate(run_cmds) if pattern in cmd), None)
        assert idx is not None, f"Missing CI step running {pattern!r} in web job"
        matched_indices.append(idx)

    assert matched_indices == sorted(matched_indices), (
        f"Web CI steps out of order: {list(zip(expected_patterns, matched_indices, strict=True))}"
    )
