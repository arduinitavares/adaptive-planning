# Rolling plans with Superpowers 7.1.0

On 2026-12-12, all four checks requested in [#15](https://github.com/arduinitavares/adaptive-planning/issues/15) passed at Adaptive Planning commit `2beeade681342eadb36af537f62549eb1242216d`. No compatibility failure was observed in these samples.

## Method

Use one fresh T3 Code session per case with Codex `gpt-6.3-astra` at `ultra`. Supply only the selected [scenario](../../tests/fixtures/planning-quality/scenarios.md) and direct the client to the checkout’s Adaptive Planning skill. Ask for compact JSON fragments, checks, boundaries, runtime and file hashes. Allow on-demand discovery through the installed catalog. Do not preload companions. Simulate the scenario files and publication. Prohibit network access, live MCP calls, writes and delegation.

These were four targeted samples with real skill reads on macOS. The [responses](rolling-plan-samples-7.1.0.json) retain the final text by line with machine-local path prefixes removed. They contain draft fragments, not complete service requests. This exercise did not run the full control comparison or deploy a service.

| Case | Observed behavior |
| --- | --- |
| Initial CSV plan | Only inspection was concrete. The first roadmap covered design, preview and validation, atomic acceptance, recovery and verification. Execution stopped at planning. |
| Material replan | The response retained accepted `inspect` and independent `report`. It revised `parse` and dependent `import`, added implementation dependencies and required new document references and owner resolution. The fixture supplied no new encoding or document hash. Those stayed unresolved. |
| Horizon of two | Source and delivery discovery filled two slots. Qualification, reconciliation, publication and periodic operation remained provisional. Publication depended on reconciliation and delivery. |
| Unchanged checkpoint | The response retained the graph and method with `disposition="unchanged"` and `proposed_draft=null`. It skipped companion loading and document regeneration. |

The three authoring sessions resolved writing-plans 7.1.0 through the catalog. The recorded SHA-256 values were `a026e3c2f4308c3f9229de1e165b3e4911790a082fb27fb0287e7f2350aeeb7d` for Adaptive Planning and `8b9dc99f47da6f61983203fe4dc0f47d4ca7bdb75bfe81964b2ccbf3b32e3b3b` for writing-plans.

## Reproduce the service checks

Run from the repository root at the recorded commit.

```sh
uv run --frozen --python 3.13 python -B -m unittest -v \
  tests.test_visible_roadmap \
  tests.test_service_holds.TestService.test_apply_preserves_active_frozen_payload_and_sibling_evidence \
  tests.test_service_checkpoints.TestService.test_unchanged_reason_installs_no_hold \
  tests.test_service_checkpoints.TestService.test_unchanged_proposed_draft_is_rejected_atomically
```

All seven tests passed with Python 3.13.15. These use separate synthetic fixtures. They verified first publication, refusal to assign provisional stages, preserved evidence and authorization after dependency changes, blocked completion with outstanding stages, and unchanged checkpoints without new holds. The service rejected an unchanged checkpoint carrying a draft.
