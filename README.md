# phoneref-iosworld-eval

CI harness that runs a tool-calling model against [ljang0/iOSWorld](https://github.com/ljang0/iOSWorld) (26 SwiftUI apps,
133 tasks, iOS Simulator only) on GitHub `macos-26` runners, using a compact `@eN` accessibility-tree adapter
(`phoneref/iosworld_adapter.py`, stdlib only).

Run it from **Actions → iosworld-eval → Run workflow** (manual trigger only).

| input | meaning |
|---|---|
| `model_label` | artifact label, e.g. `mock-smoke` |
| `base_url` | `mock` (local $0 deterministic server, no secrets), `secret` (repo secret `IOSWORLD_BASE_URL`, masked in logs) or a literal URL (visible in public logs) |
| `model_name` | served model name; must not contain `qwen3.5`, `qwen-vl`, `qwen2-vl`, `qwen2.5-vl`, `qwen3-vl` (iOSWorld would silently switch to its `mobile_use` mode) |
| `shards` | 1–5 concurrent `macos-26` runners; tasks are split round-robin |
| `task_limit` / `task_ids` | cap tasks per shard (`0` = all) / run explicit ids |
| `mode` | `compact` (`@eN` tools) or `native` (iOSWorld's own prompt; untested in CI) |
| `max_steps` | step budget per task |
| `evaluate` | run iOSWorld's LLM rubric judge (needs repo secret `OPENAI_API_KEY`) |

Optional repo secrets: `IOSWORLD_API_KEY` (bearer for the model endpoint, passed to the adapter only by env-var *name*),
`IOSWORLD_BASE_URL`, `OPENAI_API_KEY` (judge). The mock smoke needs none.

Each shard uploads an artifact: toolchain info, bootstrap log (`Success: 26 | Failed: 0`), per-task `adapter.log`,
`trajectory.json`, `ui.xml`, `phoneref_state/*.json`, `shard_summary.json`, Appium log tail. Screenshots are dropped.

Local offline tests: `python3 -m unittest discover -s tests`.
