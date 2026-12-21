# Upgrade Risk Analyst — LangGraph Agent Diagram

> Generated automatically by `uv run python scripts/export_agent_graph.py` from `compiled.get_graph().draw_mermaid()`. Do not edit by hand.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	resolve(resolve)
	plan(plan)
	collect(collect)
	gather(gather)
	signals(signals)
	classify(classify)
	assess_regressions(assess_regressions)
	assess(assess)
	followup(followup)
	synthesize(synthesize)
	verify(verify)
	finalize(finalize)
	__end__([<p>__end__</p>]):::last
	__start__ --> resolve;
	assess -.-> followup;
	assess -.-> synthesize;
	assess_regressions --> assess;
	classify -.-> assess_regressions;
	classify -.-> finalize;
	collect --> gather;
	followup -.-> finalize;
	followup -.-> synthesize;
	gather --> signals;
	plan -.-> collect;
	resolve -.-> finalize;
	resolve -.-> plan;
	signals -.-> classify;
	signals -.-> synthesize;
	synthesize -.-> finalize;
	synthesize -.-> verify;
	verify -.-> finalize;
	verify -.-> synthesize;
	finalize --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
