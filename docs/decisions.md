# Architecture and Evaluation Decisions

## 2026-12-22

### 1. Deprecations count as gold findings
Deprecations (for example, `httpx` 0.28 deprecating `verify` as a string and the `cert` argument) count as gold findings. The same inclusion rule applies consistently to every evaluation case.

### 2. First gold case (`httpx` 0.27.0 to 0.28.0) is dev-only
The first gold case, `httpx` `0.27.0` to `0.28.0`, was inspected while debugging and iterating on the system. It is permanently assigned to `split: dev` and must never be used in `test`.

### 3. Impact scan runs after the agent graph
The impact scan runs deterministically after the LangGraph agent finishes producing findings. As a result, user source code never enters the agent graph, prompts, LLM response cache, checkpoints, or run trace.

### 4. Remote repo scan not used for unauthenticated demos
Remote repository scanning makes one GitHub REST API request per `.py` file, and the unauthenticated GitHub API rate limit is 60 requests per hour. Therefore, remote repo scanning is not used for demos without `GITHUB_TOKEN`; revisit this in stage 10.
