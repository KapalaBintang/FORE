import pytest

from app.agent.state import AgentBudgets, EvidenceRecord, initial_agent_state
from app.agent.synthesize import SynthesisDraft, make_synthesize_node
from app.llm.base import LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding
from tests.test_agent_classify import ScriptedLLM


def _synth_resp(draft: SynthesisDraft) -> LLMResponse:
    return LLMResponse(
        text=draft.model_dump_json(),
        parsed=draft,
        usage=LLMUsage(prompt_tokens=80, completion_tokens=40),
        model="fake/model:free",
        latency=0.01,
        requests_made=1,
    )


@pytest.mark.asyncio
async def test_synthesize_uses_findings_only_and_enforces_low_coverage_rule() -> None:
    raw_secret_marker = "RAW_EVIDENCE_BODY_MUST_NOT_APPEAR_IN_SYNTHESIZE_PROMPT"
    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["evidence"] = [
        EvidenceRecord(
            evidence_id="ev_1",
            source_group="releases",
            source_type="release",
            url="https://github.com/encode/httpx/releases/tag/0.28.0",
            snippet="Release",
            excerpt=raw_secret_marker,
        )
    ]
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies parameter.",
            affected_symbols=["Client.proxies"],
            evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
            evidence_ids=["ev_1"],
        )
    ]
    state["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases"],
        sources_missing=["changelog", "compare", "prs", "issues"],
        is_low_coverage=True,
        low_coverage_reason="missing core sources: changelog, compare",
    )

    # Even though the model returns verdict='low', enforce_coverage_rule forces 'unknown'.
    llm = ScriptedLLM(
        [
            _synth_resp(
                SynthesisDraft(
                    verdict="low",
                    summary="Looks safe.",
                    recommended_steps=["Upgrade directly."],
                    not_found=[],
                )
            )
        ]
    )

    out = await make_synthesize_node(llm)(state)
    assert out["requests_used"] == 1
    assert raw_secret_marker not in llm.calls[0][1].content
    assert "F-001" in llm.calls[0][1].content
    assert out["report"].verdict == "unknown"
    assert "Coverage is low" in out["report"].summary


@pytest.mark.asyncio
async def test_synthesize_falls_back_deterministically_when_budget_exhausted() -> None:
    state = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_llm_requests=4),
    )
    state["requests_used"] = 4
    state["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=["prs", "issues"],
        is_low_coverage=False,
    )
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies parameter.",
            evidence_ids=["ev_1"],
        )
    ]

    llm = ScriptedLLM([])
    out = await make_synthesize_node(llm)(state)
    assert len(llm.calls) == 0
    assert out["report"].verdict == "high"
    assert "budget was exhausted" in out["report"].summary


@pytest.mark.asyncio
async def test_synthesize_v2_prompt_rules_and_version_recorded_in_trace_eval_and_ledger(
    tmp_path,
) -> None:
    import json
    from pathlib import Path

    from app.agent.graph import make_finalize_node
    from app.agent.prompts import PROMPTS_DIR, SYNTHESIZE_PROMPT_VERSION
    from evals.runner import run_report_eval
    from evals.schema import EvalCase
    from evals.test_guard import load_test_split_runs
    from tests.test_mcp_tools import make_fixture_case

    assert SYNTHESIZE_PROMPT_VERSION == "synthesize_v2"
    assert (PROMPTS_DIR / "synthesize_v1.txt").is_file()
    assert (PROMPTS_DIR / "synthesize_v2.txt").is_file()

    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        is_low_coverage=False,
    )
    state["findings"] = [
        Finding(
            id="F-001",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.Client.__init__`.",
            affected_symbols=["httpx.Client.__init__"],
            evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
            evidence_ids=["ev_1"],
        )
    ]
    state["public_api_symbols"] = ["httpx.Client", "httpx.Client.__init__"]
    state["public_api_params"] = {"httpx.Client": ["proxy", "verify"]}

    llm = ScriptedLLM(
        [
            _synth_resp(
                SynthesisDraft(
                    verdict="high",
                    summary="High risk upgrade.",
                    recommended_steps=["See the cited source for migration details."],
                    not_found=[],
                )
            )
        ]
    )
    synth_out = await make_synthesize_node(llm)(state)
    sys_prompt = llm.calls[0][0].content
    assert "see the cited source" in sys_prompt.lower()
    assert "confirm" in sys_prompt.lower()
    assert "recorded status" in sys_prompt.lower()

    # run_trace records prompt_versions including synthesize_v2.
    state["report"] = synth_out["report"]
    fin = await make_finalize_node()(state)
    assert fin["trace"].prompt_versions["synthesize"] == "synthesize_v2"
    assert fin["report"].run_trace["prompt_versions"]["synthesize"] == "synthesize_v2"

    # Eval result JSON and test-split ledger record synthesize_v2.
    ledger = tmp_path / "results" / "test_split_runs.jsonl"
    case_data = make_fixture_case()
    eval_case = EvalCase(
        id="test-prompt-ver",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="minor_control",
        split="test",
        expected_verdict="low",
        gold_findings=[],
    )

    class _MinEvalLLM:
        def chat(self, messages, *, tools=None, response_schema=None, temperature=0.0):
            from app.report.schema import LLMReportDraft

            parsed = LLMReportDraft(verdict="low", summary="Clean", findings=[])
            return LLMResponse(
                text=parsed.model_dump_json(),
                model="fake:free",
                usage=LLMUsage(prompt_tokens=5, completion_tokens=5),
                latency=0.01,
                parsed=parsed,
            )

    eval_out, eval_path = run_report_eval(
        [eval_case],
        dataset_label="inline.jsonl",
        case_loader=lambda _c: case_data,
        llm=_MinEvalLLM(),  # type: ignore[arg-type]
        mode="baseline-a",
        split="test",
        out_path=Path(tmp_path / "eval_out.json"),
        test_ledger_path=ledger,
    )
    raw = json.loads(eval_path.read_text(encoding="utf-8"))
    assert "finding_match" in eval_out.prompt_versions
    assert raw["prompt_versions"] == eval_out.prompt_versions
    records = load_test_split_runs(ledger)
    assert len(records) == 1
    assert "finding_match" in records[0].prompt_versions
