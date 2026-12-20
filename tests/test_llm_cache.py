import pytest
from pydantic import BaseModel

from app.db.llm_store import InMemoryLLMStore
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.llm.cache import LLMResponseCache, build_cache_key
from app.llm.exceptions import CacheMissError


class SampleVerdict(BaseModel):
    verdict: str


def test_build_cache_key_changes_when_any_input_changes() -> None:
    msgs = [ChatMessage(role="user", content="hello")]
    base = build_cache_key(
        model="demo/a:free",
        messages=msgs,
        tools=None,
        response_schema=None,
        temperature=0.0,
    )
    assert base == build_cache_key(
        model="demo/a:free",
        messages=msgs,
        tools=None,
        response_schema=None,
        temperature=0.0,
    )
    assert base != build_cache_key(
        model="demo/b:free",
        messages=msgs,
        tools=None,
        response_schema=None,
        temperature=0.0,
    )
    assert base != build_cache_key(
        model="demo/a:free",
        messages=[ChatMessage(role="user", content="other")],
        tools=None,
        response_schema=None,
        temperature=0.0,
    )
    assert base != build_cache_key(
        model="demo/a:free",
        messages=msgs,
        tools=[{"type": "function", "function": {"name": "x"}}],
        response_schema=None,
        temperature=0.0,
    )
    assert base != build_cache_key(
        model="demo/a:free",
        messages=msgs,
        tools=None,
        response_schema=SampleVerdict,
        temperature=0.0,
    )
    assert base != build_cache_key(
        model="demo/a:free",
        messages=msgs,
        tools=None,
        response_schema=None,
        temperature=0.2,
    )


def test_cache_readwrite_and_replay_modes() -> None:
    store = InMemoryLLMStore()
    rw = LLMResponseCache(store, mode="readwrite")
    key = "k1"

    assert rw.get(key) is None

    original = LLMResponse(
        text='{"verdict": "low"}',
        usage=LLMUsage(prompt_tokens=10, completion_tokens=5),
        model="demo/a:free",
        latency=0.5,
        cache_hit=False,
        parsed=SampleVerdict(verdict="low"),
    )
    rw.put(key, original)

    hit = rw.get(key, response_schema=SampleVerdict)
    assert hit is not None
    assert hit.cache_hit is True
    assert hit.latency == 0.0
    assert isinstance(hit.parsed, SampleVerdict)
    assert hit.parsed.verdict == "low"

    replay = LLMResponseCache(store, mode="replay")
    replay_hit = replay.get(key, response_schema=SampleVerdict)
    assert replay_hit is not None
    assert replay_hit.cache_hit is True

    with pytest.raises(CacheMissError):
        replay.get("missing-key")


def test_cache_off_mode_never_reads_or_writes() -> None:
    store = InMemoryLLMStore()
    off = LLMResponseCache(store, mode="off")
    resp = LLMResponse(text="hi", model="demo/a:free", latency=0.1)
    off.put("k1", resp)
    assert store.cache == {}
    assert off.get("k1") is None
