from app.guardrails.redaction import (
    REDACTED,
    REDACTED_EMAIL,
    redact_output_text,
    redact_report,
)
from app.obs.redact import ephemeral_secrets
from app.report.render import render_report_markdown
from app.report.schema import (
    Coverage,
    Finding,
    LargeFileChange,
    Regression,
    UpgradeReport,
)


def test_redact_output_text_strips_secrets_tokens_keys_and_emails() -> None:
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEpAIBAAKCAQEAtestkeymaterial1234567890\n"
        "-----END RSA PRIVATE KEY-----"
    )
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    byok = "BYOK_SENTINEL_OUTPUT_KEY_778899"
    raw = (
        "Contact alice.smith+ops@corp.example.com or <bob@sub.domain.org>. "
        "AWS=AKIA1234567890ABCDEF "
        "Slack=xoxb-1234567890-abcdefghijkl "
        "Stripe=sk_live_1234567890abcdef1234 "
        "PyPI=pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4 "
        "Google=AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGqeQe "
        "GH=ghp_1234567890abcdef1234567890abcdef "
        "OR=sk-or-v1-abcdef1234567890 "
        f"JWT={jwt} "
        f"PEM={pem} "
        f"BYOK={byok} "
        "Keep @staticmethod and https://github.com/encode/httpx/releases/tag/0.28.0."
    )

    with ephemeral_secrets([byok]):
        cleaned = redact_output_text(raw)

    for leaked in (
        "alice.smith+ops@corp.example.com",
        "bob@sub.domain.org",
        "AKIA1234567890ABCDEF",
        "xoxb-1234567890-abcdefghijkl",
        "sk_live_1234567890abcdef1234",
        "pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4",
        "AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGqeQe",
        "ghp_1234567890abcdef1234567890abcdef",
        "sk-or-v1-abcdef1234567890",
        jwt,
        "MIIEpAIBAAKCAQEAtestkeymaterial1234567890",
        byok,
    ):
        assert leaked not in cleaned

    assert REDACTED in cleaned
    assert REDACTED_EMAIL in cleaned
    assert "@staticmethod" in cleaned
    assert "https://github.com/encode/httpx/releases/tag/0.28.0" in cleaned


def test_redact_report_and_markdown_render_strip_pii_and_secrets() -> None:
    report = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Maintainer dev@example.com noted token ghp_1234567890abcdef1234567890abcdef.",
        findings=[
            Finding(
                id="F-001",
                category="api_removed",
                severity="high",
                description=(
                    "Removed proxies; email maintainer@company.io with key AKIA0987654321FEDCBA."
                ),
                evidence=[
                    "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md?token=secret999"
                ],
                evidence_ids=["chg:1"],
                verification_note="Verified by qa@example.org",
            )
        ],
        large_file_changes=[
            LargeFileChange(
                file_path="httpx/_client.py",
                description="Large edit by author@example.com",
                evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py"],
            )
        ],
        regressions=[
            Regression(
                url="https://github.com/encode/httpx/issues/99",
                summary="Reported by user@example.net with sk-or-v1-abcdef1234567890",
                status="open",
            )
        ],
        recommended_steps=[
            "Contact security@example.com after rotating pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4."
        ],
        coverage=Coverage(
            sources_found=["mapped_tags", "releases", "changelog", "compare"],
            sources_missing=[],
            truncation_notes=["Note from ops@example.com"],
        ),
        not_found=["internal token xoxb-9876543210-abcdefghij"],
    )

    cleaned = redact_report(report)
    rendered = render_report_markdown(report)

    for target in (cleaned.model_dump_json(), rendered):
        for leaked in (
            "dev@example.com",
            "maintainer@company.io",
            "qa@example.org",
            "author@example.com",
            "user@example.net",
            "security@example.com",
            "ops@example.com",
            "ghp_1234567890abcdef1234567890abcdef",
            "AKIA0987654321FEDCBA",
            "secret999",
            "sk-or-v1-abcdef1234567890",
            "pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4",
            "xoxb-9876543210-abcdefghij",
        ):
            assert leaked not in target

    assert REDACTED_EMAIL in cleaned.summary
    assert REDACTED in cleaned.summary
    assert (
        "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
        in cleaned.findings[0].evidence[0]
    )
