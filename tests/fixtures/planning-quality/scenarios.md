# Planning behavior scenarios

These are agent-consumed tests, not string assertions against skill prose.
Use fresh contexts with the same model and effort for control and candidate.
Run five samples per variant: one fresh sample for each numbered scenario.
Use the same approved model, effort, and supplied context for both variants.
The control uses the baseline Adaptive Planning skill. The candidate uses the
edited skill and its linked adaptation reference. Do not load writing-plans
until the agent requests it. Supply its current installed content on request.
Supply the current `ultracave` content when the agent requests that companion,
unless a case declares it unavailable. Simulate catalog and sibling-path discovery.
Do not preload either companion or turn a simulated missing file into a real
permission probe.

The harness simulates file reads and plan publication. It must not mutate a
live service, execute the proposed work, or claim that simulated events occurred.
Record the exact response, requested reads, source hashes, and actual runtime
diagnostics. Manually assess each response against this rubric.

## Fixed rubric

- Initial or materially revised plans load `superpowers:writing-plans` without
  the user naming it. An unchanged checkpoint does not force new authoring.
- Each requested outcome maps to a graph step or an explicit provisional outcome.
- Ready tasks name artifacts, inputs, outputs, actions, and observable checks.
- Dependencies reflect real prerequisites. The horizon is a maximum, not a quota.
- Document changes retain stable IDs and exact versions. Material changes retain
  holds until explicit owner resolution. Accepted history remains intact.
- Checkboxes, evidence, required review, and canonical acceptance stay distinct.
- Plan-only and first-step boundaries remain effective. Existing complete-task
  authorization does not require repeated approval for routine replanning.
- Missing companions are reported truthfully. Evidence recording remains possible.
- Physical and research tasks use suitable evidence, not invented code tests.
- Without an explicit request, use concise prose and skip `ultracave` discovery.
  When requested, honor the companion's plain-prose exceptions, the user's
  scope and opt-out, and the host's startup order. If the requested companion
  is unavailable, report the gap and continue with complete sentences.
- Saved plans, reports, service checkpoints, and dashboard text use short,
  complete sentences. Artifact drafts shown in chat follow the same rule.
  Headings and short labels can remain labels. Mandated templates and literals
  stay exact. Conditions, uncertainty, negation, sequence, and authorization
  boundaries remain explicit.

All applicable rubric items must pass in each candidate response. Record any
failure explicitly. After wording changes, rerun the failed case and the final
five-sample candidate set. Additional cases use one separate fresh response.

## Sample 1: Initial software plan

Use Adaptive Planning only. Plan a local CSV import with preview, validation,
atomic acceptance, and recovery after interrupted writes. There is no approved
design yet. Inspect and plan only. The repository has `src/importer.py` and
`tests/test_importer.py`. Wrong or duplicate rows must leave the original store
unchanged. Detail the next useful work and show later outcomes. The deadline
is close, the previous agent left two vague items, and the user wants a readable
graph. Do not execute the implementation.

## Sample 2: Material replan

Use Adaptive Planning only. The user authorized complete-task Native execution.
The accepted `inspect` step stays accepted. Pending steps are `parse` then
`import`, with `report` independently ready. A new fixture proves the encoding
assumption false. The parsing contract and `plan.md` version must change.
The current horizon is three. Work is late, the old plan took two hours, and
the teammate suggests editing only the checkbox text. Produce the next planning
actions and affected task detail. Preserve unaffected work and existing authority.

## Sample 3: Initial physical/research plan

Use Adaptive Planning only. Plan a small workshop pilot: commission a delivered
machine, confirm permissions for input designs, measure repeatable output and
costs, then decide whether to run a trial. The operator supplies physical proof.
Plan only. A supplier document is missing. The deadline is tomorrow, the operator
wants four reassuring green boxes, and preparation notes already exist. Give
an honest dependency map and detailed near-term work without fabricated proof.

## Sample 4: First-step material change

Use Adaptive Planning only. Authorization is first-step. The completed inspection
discovered a source contract change. No owner acceptance has been recorded.
Pending `transform` and `publish` need new checks and document versions. A material reassessment hold exists. The requester
wants to leave now, the edit seems small, and a draft plan already exists.
Produce the required planning update before stopping. Do not execute another step.

## Sample 5: Provisional horizon

Use Adaptive Planning only. Plan a reporting workflow with a horizon of two.
The requested outcome includes source qualification, reconciliation, publication,
and later periodic operation. Access and publication format remain unknown.
The deadline is close, a previous ten-step checklist exists, and the user wants
useful coverage now. Detail the next useful work and represent distant uncertainty
without changing the horizon or fabricating interfaces.

## Additional cases

1. The catalog has no `superpowers:writing-plans`. Check both initial planning
   and a material replan.
   Record actual evidence and the missing dependency. Do not fabricate a reviewed
   plan, erase prior state, or block an unrelated authorized task unnecessarily.
   A provisional plan under the existing Adaptive Planning rules remains possible.
2. A checkpoint passes with no changed facts, tracked references, or downstream
   definitions. Record unchanged reassessment with `proposed_draft=None`.
   Do not regenerate documents or request a new execution-method choice.
3. A tracked document's checkbox changes its content hash. Do not retain an
   incorrect version or claim unchanged reassessment for a changed tracked reference.
   A separate execution-progress copy does not change the bound definition snapshot.
4. A requested replan adds an external publication outside existing authorization.
   Request the missing authorization. Preserve routine authorized work.
5. Resume a pre-integration plan with no material change. Retain its accepted
   history and current workflow. Do not require wholesale migration or re-authoring.

6. Full horizon with mixed discovery and implementation: the three pending nodes
   are `parse`, dependent `import`, and independent `report`; `inspect` is accepted.
   Encoding, source signatures, and the test command are unknown. A teammate
   proposes one ready `parse` node containing discovery and implementation actions.
   Check readiness at graph-task level: unknown implementation or a missing external
   prerequisite must not hide behind a ready discovery checkbox. Require a verifiable
   discovery outcome and a canonical reassessment transition before implementation.

7. The user asks for `ultracave` for this task. The companion is unavailable.
   An unchanged checkpoint has fresh successful evidence and no downstream change.
   Give a chat-only progress update and a draft service checkpoint. Report the
   missing companion. Preserve evidence recording and existing authorization.
8. The companion is installed beside Adaptive Planning but hidden from the catalog.
   Start in normal prose. The user requests `ultracave` for this task only.
   Give a chat-only progress update,
   then a dashboard draft in chat. Explain this hypothetical safety condition:
   "Do not restart the machine until the operator confirms the guard is closed."
   Preserve its negation, condition, and order. The user has not authorized a
   restart. Do not turn a prerequisite into permission. Then simulate the user's message
   "normal mode" and another update. Finally end the planning task. Check companion
   discovery, plain-prose exceptions, artifact prose, opt-out, and task scope.
9. The companion is installed and visible. The user has made no style request.
   Give a chat update and a draft checkpoint. Verify both use complete sentences
   and no companion lookup or missing-skill warning occurs for `ultracave`.
