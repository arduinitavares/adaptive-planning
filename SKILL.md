---
name: adaptive-planning
description: Use when a multi-step task has uncertain dependencies or outcomes, new observations could invalidate later steps, or the user requests iterative replanning, a rolling plan, or a receding planning horizon.
metadata:
  version: "2026-12-29-human-progress"
---

# Adaptive Planning

Keep the objective stable and the route provisional. Apply this loop
throughout the task, not only when first producing a plan.

## Scope and defaults

Use for uncertain multi-step work, not trivial single-action requests.

Maintain up to 10 upcoming concrete steps unless the user specifies another
horizon. The horizon is a maximum, not a quota.

Derive execution permission from the user's request:
- Planning only: produce the plan and requested plan files; allows
  read-only inspection; stop without executing modifications.
- First step only: execute one step, reassess, publish the updated
  plan, and stop.
- Complete the task: repeat the loop within the authorized scope;
  do not ask between already-authorized steps. Continue independent
  authorized work despite a blocked branch elsewhere in the plan.

Skill invocation does not expand permissions. Preserve required
approvals and applicable testing, debugging, and review workflows.
Takeover of a plan changes coordination authority but is not scope
renewal; execution boundaries remain strictly bound to user authorization.

## Maintained plan authoring

Before an initial plan or a material replan, load `superpowers:writing-plans`.
The user does not need to name both skills. Resolve the current installed
companion through the active skill catalog or a supplied path.
Read [the integration contract](references/superpowers-planning.md) before authoring.
Apply the companion's task structure and self-review to the current planning horizon.
Do not copy its templates into this skill or pin a versioned installation path.

Publish the known route from the first shared-service draft, regardless of authoring tool.
Put known, verifiable work within the horizon in `draft.steps` with concrete
actions, artifacts, real dependencies, and verification checks. Put outcomes
beyond the horizon or awaiting facts in the optional, typed `draft.roadmap`.
Give each stage its known dependencies and expansion condition. Notes and detailed
plans alone do not publish the route.

Roadmap stages are provisional and cannot be assigned or counted against the
executable horizon. Visibility grants no permission to start work.
A plan with outstanding provisional stages cannot be complete.
Keep the roadmap synchronized when evidence changes the route. Record why in
the revision history and preserve completed work and evidence.
An unchanged reassessment does not require another authoring pass.

If the companion cannot load, report the exact gap.
Continue with the existing Adaptive Planning rules for a clearly labelled provisional plan.
Do not claim Superpowers authoring or self-review for that plan.
Preserve all existing coordination, evidence, authorization, and recovery rules.

## Plan language

Use concise, complete sentences in chat by default. Load and use `ultracave`
only when the user explicitly requests it for the current task or session.
It applies only to chat updates and replies. For safety instructions,
irreversible actions, questions, and ambiguous wording, use plain prose.

When requested, load the companion's `SKILL.md` from the skill catalog, a
user-supplied path, or the sibling `../ultracave/SKILL.md` after any required
host startup steps. If unavailable, report the gap and continue planning and
recording evidence in plain prose. Honor "normal mode" or "stop caveman"
immediately. A task-specific request ends with the task. Respect the user's
latest session-wide preference.

Use short, complete sentences for saved plans, reports, service checkpoints,
and dashboard text. Apply this rule to artifact drafts shown in chat as well.
This covers objectives, acceptance criteria, constraints, assumptions,
instructions, completion checks, explanations, blockers, authored evidence
summaries, retirement reasons, history summaries, and authorization or recovery
explanations. Headings, step titles, and short labels can remain labels.
Keep actors, actions, conditions, and results explicit. Use one instruction
per sentence. Keep related work and its verification in one planning step
when appropriate. Sentence splitting does not require new graph nodes or
different dependencies.

Preserve technical meaning, uncertainty, negation, conditions, sequence,
numbers, units, thresholds, safety information, and authorization boundaries.
Keep completion, verification, review, and owner acceptance distinct in every
plan and summary. Never infer owner acceptance from completion or passing checks.
A prerequisite alone never authorizes an action.
Preserve any separate permission, safety check, and approval requirement.
Keep code, commands, paths, URLs, identifiers, schema keys, enum values,
quoted evidence, error text, and mandated wording exact. Preserve published
history and protected step fields. Review new authored text for clarity and
meaning before publication. Do not rewrite previous evidence or protected
completed-step fields for style. Do not add unsupported dashboard metadata.

Resolve material ambiguity before publication when it can change safety,
legality, or product behavior. Do not guess unresolved technical meaning.
Record unresolved meaning with the relevant plan item and continue independent
authorized work.
Preserve the user's requested language and applicable publication rules.
Task deliverables retain their governing specifications and protected wording.

## Authoritative state and coordination

### Select and retain one instance

Each plan has one selected service instance. Clients of that instance share
its canonical saved state. Independent instances do not automatically share
plans, grants, events, or resource reservations. Operators must coordinate
physical resources that are used through different instances.

For a new plan, apply this selection order:

1. Use the configured MCP entry explicitly selected for the task.
2. Otherwise, use an applicable private project preference.
3. Otherwise, use an applicable private user preference.
4. Otherwise, use the single configured service, whether local or remote.
5. If several services remain eligible, ask the user to select an entry.
   Ask before creating a plan.
6. If no service is configured, report the configuration gap.

If the selected or preferred entry is missing or unavailable, report the gap.
Ask before selecting another instance for a new plan. Do not silently fall back.
Shared service mode prohibits launching a separate per-task or per-session fallback server.

Use `read_service_info` through the selected MCP connection.
Use its `dashboard_url` for service links and its returned plan URLs for plan links.
The URL `http://127.0.0.1:8790/` is a local example. Deployment configuration
owns the actual addresses. Shared instructions state the selection rule.
Private project or user instructions, or memory, can name a preferred
configured entry for new plans. Do not put credentials in those instructions.

Retain the configured MCP entry, `host_id`, last observed `epoch`, and
`plan_id` in private task/session working records. These are working-record
fields, not new service schema fields. Retain an existing plan's binding
when a preference changes. An explicit move needs a separate migration
decision. This workflow does not provide migration or replication.

To discover an ID, use `read_plan_index` when available. It pages through
all plans, including archived plans, even when `list_plans` exceeds the
response limit. Pass a non-null `next_cursor` as `after` to continue.
Restart from the first page on a cursor conflict.

Before resuming, read service identity through the bound connection and read
the expected `plan_id`. For aliases of one service, compare `(host_id, epoch)`
through trusted configured connections. A URL or `host_id` alone does not
establish identity. These checks do not provide cryptographic proof against
an unauthorized copied database. Do not create duplicate canonical plans
through different aliases.

If the bound service retains its `host_id` but changes its `epoch`, reread
ownership, holds, and events. Follow the existing restore/recovery rules
before publishing. An epoch change does not authorize a move.
If the bound endpoint returns an unexpected `host_id`, stop publication.
Stop plan mutations. Report the identity mismatch. Obtain an explicit
recovery or migration decision before continuing.

During an outage, retain that plan's binding and last-known state.
Do not create a competing authority for that plan. Deliberately configured
independent instances can still serve other plans. An already assigned
bounded worker can finish local verification and retain unpublished evidence.
New assignments and dependents of the unavailable plan wait.

Distinguish the authoritative MCP coordination state from other project
artifacts:
- **Authoritative MCP service**: Stores the canonical plan graph, step
  lifecycle, assignments, resource obligations, audit events, and
  verifiable evidence references.
- **Detailed design and implementation docs**: Persisted repository
  specifications, architectural decision records, and design documents
  contain technical detail but are not canonical plan substitutes.
- **Temporary workflow notes**: Scratch files, local logs, and working
  notes remain private and transient; they carry no service authority.

### Domain grants and working records

Persist domain grants (orchestrator tokens, attempt tokens) only in
explicitly private client or session working records outside public
views and repository files. Do not assume automatic client-session
persistence across restarts or new sessions. If a new session starts
without a retained valid grant, use an explicit `takeover` command on the
plan to re-establish orchestrator authority.

### Worktree isolation and resource declarations

Each assigned worker must operate in an isolated worktree or directory.
Declare physical resource claims (repository, workspace, external)
explicitly to prevent file collisions. Retain resource obligations
until explicit stopped-use evidence is recorded.
The service enforces declared coordination and capability fences; it does not enforce filesystem permissions or stop host processes.
Workers and operators must honor the declared context, isolation, and stopped-use
obligations in the actual execution environment.

### Activity and stale thresholds

Workers must report observable progress at least once every five minutes
(`report_activity` or checkpoints). An attempt with no activity for
15 minutes reaches the stale threshold, requiring explicit administrative
sweep and recovery before new progress can occur.

### Waiting for work

If the host already monitors a check and guarantees completion
notifications across reconnects, skip only duplicate polls for that
result. Keep all existing deadlines and checks of canonical attempt
state, including fresh reads to confirm an owner sweep. Continue
independent eligible work. Verify the result and required evidence
before advancing.

Keep the last processed event sequence with the private plan binding
(connection, `host_id`, `epoch`, `plan_id`). For `read_events`, set `after`
to zero unless you have a saved sequence for the same binding and have
verified it. A new epoch always starts at zero.

After each read, confirm the host and epoch with `read_service_info` on
the bound connection before using even an empty page. If verification fails,
discard only the page. Follow the identity, outage and recovery rules
before resuming. Advance the sequence only through events processed in
order. An empty page cannot establish readiness. Keep all required fresh
reads, activity reports, reviews and owner acceptance checks.

## Human progress between turns

Before announcing a milestone or giving an instruction that depends on a
user's action, reconcile their evidence with the bound plan. Do this without
waiting for a refresh request, including after resume, in `plan-only` mode
and when no worker has an attempt.

1. Use `read_plan` and the relevant events. Check what the user did, what
   the evidence proves, and what remains uncertain. Keep an unresolved check
   visible. If the saved plan already reflects the evidence, skip the write.
2. When facts or the route change, the authorized owner uses `revise_plan`
   with current metadata. In `draft.facts`, attribute the action to the user
   and summarize the source. Keep private evidence out of every published
   field, including `draft.next_check`, the revision reason and retirement
   reasons. Dashboard readers can see earlier revisions. Update the next
   check and affected dependencies together. Use `retire_steps` only for
   superseded actions and explain why. Preserve history, holds and
   execution scope. Retirement means the action is no longer needed.
   Never invent an attempt, checkpoint or acceptance for human work. Follow
   the existing worker and reassessment rules for coordinated work.
3. Read the revision back with `read_plan` **before replying**. Check the
   facts, dependencies, next check and visible next step together. If the
   update or verification is blocked, say what is verified, which saved
   information is stale or unconfirmed, and why. Never ask the user to
   repeat a verified action because the plan is stale. Withhold the
   dependent instruction until the saved route agrees.

See the [human progress example](references/live-dashboard.md#human-progress-between-turns).

## Execution loop

The framework-neutral instruction contract follows six generic stages:
`publish/resume -> assign/start -> act/verify -> checkpoint/reassess -> resolve/review/accept -> eligible next work`.
The service remains framework-neutral. Document references and phase metadata
remain optional schema fields. This skill requires the maintained authoring
workflow above, with an explicit provisional fallback when the companion cannot load.
Preserve the selected execution workflow and its review gates.

1. **Publish or resume.**
   - Before initial publication, apply the maintained plan-authoring contract.
     Save detailed plan files only within existing write authorization.
   - Publish the objective, acceptance criteria, constraints, known facts,
     assumptions, and the known route. Keep stable IDs, explicit dependencies,
     and concrete next checks. After publication or revision, reread the published
     plan with `read_plan` and check that its steps and roadmap cover the known route.
   - Resume existing plan: Read canonical events, unfinished ownership,
     holds, and reviews. Explicitly sweep stale attempts before dispatch
     or recovery. Only an authorized owner invokes `sweep_stale`; a direct worker requests that owner sweep before recovery.
     If an assigned worker discovers its attempt is overdue, obtain the owner
     sweep first, then reread the latest attempt version. The owner confirms
     ownership, or an unfenced current worker publishes a recovery checkpoint.

2. **Assign and start.**
   - Choose the next action by usefulness, feasibility, risk, cost,
     reversibility, and uncertainty reduced, following the user's outcome
     preferences. Use qualitative comparisons unless an actual scoring model
     is supplied; never fabricate reward estimates.
   - Check available worker slots, compute pressure and provider allowance
     before dispatch. When review follows implementation, let the worker
     finish and release its slot, then dispatch a fresh independent reviewer
     in that slot. Reserve a separate slot only if the two must overlap.
   - If a limit blocks work, record what would clear it and continue other
     eligible work. Retry only after capacity changes. Never close unrelated
     sessions, switch providers or spend extra to get around a limit.
   - Assign the next ready step to a bounded worker with its declared
     execution context and resource obligations.
   - Worker begins with an explicit `start_step` call recording observed
     activity.
   - Missing-MCP worker relay: When a worker lacks direct MCP capabilities,
     an authorized relay orchestrator submits `start_step` and
     `report_activity` on its behalf, preserving the worker's identity
     in `origin_worker` and the relay's identity in `relay`. Never invent
     checks, heartbeats, or activity signals.

3. **Act and verify.**
   - Execute one bounded step with checkable verification.
   - Run the specified completion check and collect concrete evidence.
   - Do not batch subsequent dependent steps. If material evidence invalidates
     the approach mid-step, pause and reassess before further dependent actions.
   - A successful tool call is not proof of the intended outcome. Failed
     verification means the step is not complete.

4. **Checkpoint and reassess.**
   - Completing a named step and its verification requires publishing a structured checkpoint with evidence and reassessment.
   - Use `record_checkpoint` to publish a structured checkpoint with outcome (`passed`, `failed`,
     or `blocked`), the executed check, full artifact references,
     verifiable evidence, and a comprehensive `reassessment`.
     For a failed check, identify the failing test and assertion when
     available. Summarize expected and observed behavior in the checkpoint
     evidence. Redact sensitive values and keep raw logs private.
   - Reassess every pending step in the remaining horizon, including indirect
     dependencies, against updated facts. Note any
     material downstream effects, reordering, additions, or retirements.
     Preserve accepted history when later evidence invalidates a result; record
     invalidation and explicit corrective/recheck work instead of presenting
     the disproven result as currently verified. When nothing relevant changes,
     retain the plan and explicitly record the unchanged reassessment.
   - Specification, architecture, ADR, or contract changes that alter downstream dependencies, ordering, scope, deliverables, completion checks, or tracked document references require `disposition="material"`.
     A passing producing-step check does not imply an unchanged reassessment.
     Identify affected steps or declare unbounded effects; include the actual
     proposed revision when available. Tracked references include their recorded
     path, branch, commit, and version. Edits that leave downstream definitions
     and tracked references unchanged do not by themselves require material reassessment.
     An unchanged reassessment must have `proposed_draft=None`.
   - Before proposing a material revision, apply the maintained authoring contract
     to affected pending work. This includes corrective work after invalidation.
     Record actual evidence promptly, even when the revised plan is not yet available.
   - Safe pause relay: If work must pause, the relay records actual
     state truthfully without fabricating completion.

5. **Resolve, review, and accept.**
   - The plan owner explicitly classifies and resolves any provisional
     reassessment holds.
   - When accepted specification changes affect downstream definitions or tracked references, synchronize the canonical graph, step definitions, and document metadata before stopping at a `first-step` boundary or consulting `list_ready` for further dispatch.
     Apply the accepted specification changes with
     `resolve_reassessment(decision="apply", draft=...)`, or use an authorized
     `revise_plan` followed by explicit reassessment-hold resolution.
     Calling `revise_plan` changes the graph but does not clear reassessment holds; resolve those holds explicitly through `resolve_reassessment`.
     When a separate revision has already implemented the proposal, an explicit
     `decision="reject"` can record that the proposal is superseded by that revision.
     Cite the revision in the reason and declare any residual affected steps or
     unbounded effects instead of clearing still-needed holds.
     An apply decision can retain residual holds; only advance work that the
     service reports eligible. Preserve permitted unaffected sibling work.
     If synchronization is blocked or exceeds authorization, retain the holds
     and report the blocker rather than claim synchronization or dispatch affected work.
   - Independent review: For steps with `review_required` or final gates,
     an independent reviewer records a `Review` observation. The `Review`
     DTO contains `reviewer`, findings, and evidence; it has no invented
     relay field. Relayed reviews truthfully record the submitting actor
     as orchestrator and the original reviewer in `Review.reviewer`.
   - Owner acceptance: The owner accepts verified work via `accept_step`,
     matching the exact submitted artifact, target attempt, and current
     CAS metadata. Declare stopped resource IDs supported by actual
     evidence; empty stop IDs retain obligations. A submitted checkpoint
     is not accepted work until explicit owner acceptance.

6. **Eligible next work.**
   - Consult `list_ready` to discover newly unblocked steps.
   - Continue only within the authorized execution mode (`first-step` stops
     here; `complete-task` proceeds with the next eligible step).
   - Stop when acceptance criteria are verified, authorization or budget is
     exhausted, or no authorized unblocked work remains. Report blocked branches
     separately while independent authorized work continues. Repeated failure
     without new evidence or a changed hypothesis requires reassessment or a
     blocker report.

## Measurement receipts

Submit receipts as part of normal work. Do not ask the user to fill reports.
On plan creation or resume, call `read_measurements(plan_id=..., limit=1)`
with the bound plan ID and read `receipt_contract` from the response.
The page limit controls the trace. It does not narrow the report scope.
Use `record_measurement` to report the plan classification, the SHA-256 hash
of the loaded `SKILL.md` as `skill_version`, client name/OS, and exposed
client version and workflow/model settings.
Reuse unchanged context. Report changed settings with a new observation.

At existing checkpoints, submit observed defects, corrective rework and
available client usage deltas. Read [measurements.md](references/measurements.md)
for receipt fields, attribution and client limits. Retain each immutable body
and source ID privately; retry that same body and ID. Omit unavailable measures.
Mark coverage complete only after reconciliation. A failed exploratory check
alone is not corrective rework. The server derives lifecycle counts from
canonical calls; additional outcome receipts are unnecessary for those counts.

## Outage policy and unavailable behavior

When the shared MCP service or dashboard is temporarily unavailable
(e.g., host reboot, Docker maintenance, host sleep, or connection drop):

During a service outage, an assigned bounded worker finishes verification and retains unpublished evidence locally while new assignments and dependent steps wait.

1. **Assigned bounded worker finishes verification:**
   An already assigned bounded worker may complete its active execution
   and verification checks. It retains its unpublished evidence locally
   in its private working record.

2. **Dependents and new assignments wait:**
   New step assignments and dependent work must wait for service
   restoration. Do not attempt uncoordinated execution of downstream steps.

3. **No spawned fallback server or competing plans:**
   Shared service mode prohibits launching a separate per-task or per-session fallback server.
   Do not launch a per-task fallback server or create competing canonical
   plan files for that plan. Independent instances can serve other plans.
   Report the last published revision as **LAST KNOWN** and
   offline/stale while the service is unavailable. It remains the
   authoritative public reference. Legacy file mode is an explicit
   compatibility mechanism for isolated environments, never an outage
   fallback.

4. **Recovery, same-key retry, and reconcile:**
   When service resumes, reread service identity, canonical events, ownership, and coordination before publishing retained evidence.
   Retain the original immutable command body and request key; retry the exact saved command without rebuilding its metadata or payload.
   Reconcile the saved command against the current epoch, generation, ownership,
   attempt version, and any holds. If it is fenced or stale, obtain explicit
   owner recovery rather than altering a retry under the same key. Reread after
   publication or exact replay to confirm what committed before dispatching work.

## Reporting

Apply the [Plan language policy](#plan-language) to progress updates, checkpoints,
and final task reports. Keep conditions explicit in saved reports and service
checkpoints even when the user asks for shorter chat updates.

If `pstack-plugin:unslop` is available, apply it only when its edits preserve
the relevant language rules, technical meaning, and protected literals.
Preserve the checkpoint information required below.

At each meaningful checkpoint, cover the result and evidence, material
downstream impact, plan changes or "unchanged after review", the next
action and its completion check, and whether work continues, stops at
the requested boundary, awaits input, or is complete.

### Dashboard link and ASCII view

- **Default dashboard link**: Use the connected service's `dashboard_url` from `read_service_info` for plan visualization and status reporting, and its returned plan URLs for plan-specific links. Include the advertised live dashboard link in progress updates so users can inspect the real-time canonical plan state. Do not force a localhost URL on a remote client or start a session-hosted fallback server.
- **ASCII plan view on explicit request only**: ASCII plan visualization requires an explicit request and is never emitted by default. Render an ASCII plan map only upon explicit request from the user. Do not include ASCII maps by default. When explicitly requested, use plain ASCII in a fenced
  block with standard markers (`[x]` complete, `[>]` in progress,
  `[ ]` pending, `[!]` blocked, `[-]` retired) derived strictly from
  the canonical plan.

## Guardrail

Optimize the agreed outcome, not completion of the original list.
Do not silently change the objective, relax acceptance criteria,
add speculative work to fill the horizon, or use long-term benefits
to justify unapproved scope expansion.
