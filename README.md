# Adaptive planning

An agent skill for tasks where each result can change what should happen next.
Keep the objective stable, execute one meaningful step, verify the result,
and reassess the remaining plan before continuing.

The skill includes an optional dashboard that shows current work, upcoming
provisional stages, dependencies, evidence, retired steps, and revision history.
Updates arrive through a live event stream whenever the agent publishes a new snapshot.

## How it works

```text
Plan -> Choose -> Execute one step -> Observe -> Reassess -> Report
  ^                                               |
  +---------- update the remaining plan -----------+

Goal: verified report

[x] Inspect inputs
    |
    +--> [>] Filter sales --+
    |                      |
    +--> [ ] Check lookup --+--> [ ] Join --> [ ] Verify report
```

Choose the execution scope in your request:

| Mode | Agent behavior |
| --- | --- |
| Plan only | Inspect without changing the target, produce the plan and requested plan files, then stop. |
| First step | Execute and verify one step, reassess, then stop. |
| Complete the task | Continue through authorized work until the objective is verified or a stopping condition applies. |

A blocked branch does not halt independent authorized work. Failed checks stay
visible, and completing a tool call does not by itself complete a step.

## Install

Clone the skill into your agent's skills directory. These examples use
`.agents/skills`, with `SKILL.md` at the root of the installed skill.

Windows PowerShell:

```powershell
$skillDirectory = Join-Path $env:USERPROFILE '.agents\skills\adaptive-planning'
git clone https://github.com/arduinitavares/adaptive-planning.git $skillDirectory
```

macOS or Linux shell:

```sh
git clone https://github.com/arduinitavares/adaptive-planning.git \
  "$HOME/.agents/skills/adaptive-planning"
```

Use an empty destination. If a copy is already installed, review its local
changes before replacing or updating it. A development checkout can live
elsewhere; the agent must be able to discover or read its `SKILL.md`.

Install Superpowers separately so `superpowers:writing-plans` is discoverable.
Adaptive Planning loads the current installed companion automatically for initial
plans and material replanning. It does not bundle a copy or pin an installation path.
If the companion cannot load, the agent reports the gap and labels the plan
provisional. Existing Adaptive Planning coordination remains available.

The optional `ultracave` skill shortens chat updates and replies only on
explicit request. Adaptive Planning works without it. See the
[Plan language policy](SKILL.md#plan-language) for scope and exceptions.

Ordinary planning composes these Markdown instructions. The shared planning
service defaults to persistent MCP; see [docs/operations.md](docs/operations.md).
For isolated legacy compatibility, the standalone local dashboard requires
Python 3.10+ and a browser, using the Python standard library and local assets,
with no package installation or hosted service; this standard-library claim
applies only to the legacy local script, not to the shared MCP service.

## Use

In an agent that supports named skills, ask:

```text
Use $adaptive-planning to plan this migration. Inspect what you need,
but stop after producing the plan.
```

```text
Use $adaptive-planning. Execute the first step, verify it,
update the plan, and stop.
```

```text
Use $adaptive-planning to complete this task. Keep a live HTML dashboard
updated as you execute and verify each step.
```

You can also give the agent the path to [SKILL.md](SKILL.md). Shared persistent
MCP is the default for agents, with stable dashboard URLs first, canonical
MCP saved state, and no per-task server; see [docs/operations.md](docs/operations.md)
and client guides for [Codex](docs/clients/codex.md),
[Antigravity](docs/clients/antigravity.md), and [Copilot](docs/clients/copilot.md). The server owns saved state, not
models, dispatch, or Superpowers methodology; the agent follows its chosen
workflow and records checkpoints and feedback.

The agent uses maintained Superpowers guidance to write detailed near-term tasks.
The first shared plan shows the known route to the goal. Concrete steps fit
within the horizon. Stages beyond the horizon or awaiting facts appear in the
provisional roadmap with known dependencies and expansion conditions. Visibility
grants no permission to start work. Readiness, required review, and owner acceptance
still apply.
The agent updates the roadmap when evidence changes the route, records why in
revision history, and rereads the published plan to verify coverage.
See [the integration contract](references/superpowers-planning.md).

For a candidate checkout, give the agent that checkout's `SKILL.md` path and ask
it to use the relative references there. This permits branch testing without
replacing the installed skill or changing the running service.

Chat updates use concise prose by default. Saved plans, reports, service
checkpoints, and dashboard text use short, complete sentences with explicit
conditions and relationships.
Artifact drafts shown in chat use the saved-text rules. Headings, step titles,
and short labels can remain labels. One instruction per sentence does not
require one graph node per sentence.

The optional `pstack-plugin:unslop` skill can remove filler when it preserves
these rules and technical meaning. Preserve exact literals, quoted evidence,
published history, protected completed-step fields, and existing evidence
prefixes. Pending steps can still change within the planning and publisher
rules. Preserve uncertainty, negation, sequence, and authorization boundaries.
Review new text for clarity before publication. The requested language and
governing publication rules remain authoritative.

For clients on a trusted local network, see [optional LAN access](docs/operations.md#optional-trusted-lan-access).
Choose the Docker host's private address in a private `.env` using [.env.example](.env.example),
preserve the existing deployment's Compose project, and give clients the resulting server URL.

For a client in a Docker Desktop container on the same Mac, enable the Docker host
endpoint by setting this value in the private `.env` used by the deployment's
existing `--env-file` option:

```dotenv
ADAPTIVE_PLANNING_DOCKER_HOST_ACCESS=true
```

For a service started without Compose, set the same variable in its process
environment. The service accepts only exact `true` or `false`; an absent variable
means `false`, and other values are rejected. Compose defaults this option to
`false` when the interpolation variable is unset or empty. See Docker's
[interpolation rules](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/).

The container client can use `http://host.docker.internal:8790/mcp` with the
existing bearer credential. If the local service uses another port, use that
same port. This option adds only the `host.docker.internal:<local-port>` Host
and matching `http://host.docker.internal:<local-port>` Origin pair. Local
loopback and optional LAN access remain available. Advertised service and plan
dashboard URLs retain the existing local or LAN identity. Keep the deployment's
existing Compose project, data volume and LAN overlay when applying the option.
Set the option to `false` to disable the Docker host identity.

Checkpoints use concise prose; ASCII dependency maps are provided only on
explicit request.

## Select a service instance

Configure each service with a distinct MCP entry in the client's private
configuration. A plan retains its selected instance across sessions.
For a new plan, selection follows the explicit task choice, private project
preference, private user preference, then the single configured service.
Ask when several services remain eligible. Report a missing or unavailable
selection before choosing another instance. Discover links with
`read_service_info` and `dashboard_url` through that selected connection.
See the [selection and resume rules](SKILL.md#select-and-retain-one-instance).

To find a plan ID, call the read-only MCP tool `read_plan_index(limit=25)`.
It lists compact summaries of all plans, including archived plans, newest
first. The `status` field describes execution. Archived plans can still show
`complete` or `stopped`. Use a limit from 1 to 100. Pass `next_cursor` as `after` or
`previous_cursor` as `before`, one at a time. Stop at a null cursor.
Restart on `conflict` if a plan was added or the service epoch changed.
Use `read_plan(plan_id=...)` to verify the intended plan when titles match.
The index still works when `list_plans()` exceeds the 10 MiB response limit.
The full list excludes terminal plans by default and never returns a
truncated result.

Clients of one instance share its saved state. Independent instances have
separate databases and credentials. They do not synchronize plans, grants,
events, or resource reservations. Operators must coordinate resources that
are used through more than one instance.

Instances on separate Docker hosts can use the same default port.
On one host, use distinct published ports and data volumes. The explicit
default volume name `adaptive-planning-data` is not isolated by a different
Compose project name. See [independent deployments](docs/operations.md#independent-deployments)
before initializing another instance.

Actual addresses belong in private deployment/client configuration.
Generic agent instructions can state the selection rule. A private preference
can name a configured entry for new plans; it does not move an existing plan.

## Dashboard boundaries

The default shared service uses persistent MCP with no per-task server and
canonical MCP saved state and dashboard URLs; see [docs/operations.md](docs/operations.md)
and current client docs ([Codex](docs/clients/codex.md), [Antigravity](docs/clients/antigravity.md)).

The shared dashboard opens on **Open**. A plan with any remaining provisional
stages cannot be complete. Completed plans move to **Completed** automatically.
Use **Archive** for plans you no longer want to pursue. You can restore them
later with their history intact. The local **Actions** menu also
lets the current owner pause, resume or validate completion. See
[Managing plans](docs/operations.md#managing-plans) for access and bulk actions.

### Isolated legacy compatibility

For isolated legacy compatibility, the standalone server binds to `127.0.0.1` and
serves a read-only view. Keep its state in the current task's directory, outside
the shared skill installation. Publish updates through `scripts/live_plan.py`;
do not edit canonical state by hand.

Keep the state directory and its lock file in place while publishing or
recovering. On POSIX, use a readable local directory that supports `flock`
on directories. Both operations also lock that directory so replacing
`live_plan.lock` cannot admit a second writer. If that lock is busy, the
command exits with code 75. Read the current revision before retrying.
Stop older publishers before switching versions.

Schema v2 has no roadmap field. It checks dependency order, generation and
revision conflicts, append-only evidence, retirement, and execution scope.
A first-step interval retains its claimed step even if that attempt becomes blocked.
Scope changes require a recorded authorization note grounded in the user's instructions.

The publisher checks consistency. The agent remains responsible for whether
permission was actually given and whether evidence proves a result. Evidence
has no structured pass/fail verdict yet. Historical completed steps remain
trusted by the publisher; if later evidence disproves a result, the agent must
preserve that history, add corrective work, and report the invalidation clearly.

In plan-only mode, a finished plan retains status `planning` and records
"Plan ready; execution has not started" in its change summary.

## Verification

For a quick local check, run the relevant module or individual test. For
example, after changing receipt accounting, run this from the repository root.

```sh
uv run --frozen --python 3.13 python -B -m unittest tests.test_measurements
```

Run required checks and independent reviews on the exact candidate in
their declared environments. If a required check cannot run, record a
blocker. If an optional check cannot run, note the skip in the evidence
limitations. The required checks determine the verification outcome.

Reuse a result only for optional feedback when the candidate, command,
environment and all relevant inputs match, including uncommitted changes
and untracked inputs.

Keep raw logs private. In the checkpoint, name the failing test and
assertion when available. Summarize what you expected and what happened
without exposing sensitive data.

For full local verification with the locked dependencies and Node.js 22, run
the following checks. The Python summary lists the ten slowest tests.

```sh
uv run --frozen --python 3.13 python -B -m unittest discover -s tests -p "test_*.py" --durations 10
node --check assets/dashboard/app.js
node --check tests/test_frontend_dom.js
node --test tests/test_frontend_dom.js tests/test_issue_triage.mjs
```

The suite covers publishing, scope accounting, migration, recovery, server
behavior, and frontend event handling. Node.js runs the frontend checks.
Windows-specific checks use real file handles; symlink checks can skip when
the operating system denies symlink creation. Tests create their own temporary
state and servers.

The initial release was verified on Windows with Python 3.13.3 and Node.js
22.14.0: 63 tests, 61 passed and 2 skipped for symlink privileges. Browser
checks covered live updates, narrow screens, literal text rendering, and
reduced motion. macOS, Linux, screen readers, and long-running streams have
not been verified.

## Inspiration

The original idea came from reinforcement learning: an action changes the
situation, so the next decision must use what actually happened.
[DeepMind's explanation of Acme](https://deepmind.google/blog/acme-a-new-framework-for-distributed-reinforcement-learning/)
describes the interaction between actions, observations, rewards, and learning.
The [University of Alberta's Reinforcement Learning Specialization](https://www.ualberta.ca/en/admissions-programs/online-courses/reinforcement-learning/index.html)
and Sutton and Barto's
[Reinforcement Learning: An Introduction](https://mitpress.ublish.com/book/reinforcement-learning-an-introduction-2)
provide the background for that intuition.

For this repository, the practical method is **closed-loop, receding-horizon
planning**:

1. Build a provisional plan toward the goal.
2. Execute one meaningful step.
3. Verify the result and update what you know.
4. Reassess the remaining plan before continuing.

"Closed-loop" means observed results feed back into decisions. "Receding
horizon" means planning ahead, executing the next step, and planning again
from the updated situation. Model predictive control uses a related principle:
it calculates a sequence of actions, applies the first, and repeats using
the current state.
[MathWorks explains this control loop](https://www.mathworks.com/help/mpc/gs/what-is-mpc.html).

For example, a provisional plan might be: inspect data, transform data,
generate a report. If inspection finds missing fields, the next plan must
resolve those fields before transformation.

This skill uses feedback to revise a task plan. It does not train a policy,
learn value functions across tasks, calculate rewards, or tune a discount
factor. Keeping distant steps coarse is a planning choice. The cited sources
provide inspiration, with no affiliation or endorsement implied.

**The goal stays stable. The route remains provisional. Evidence determines
the next step.**

## Measurements

The shared service can retain optional outcome, regression, corrective-rework,
time and resource observations in its existing container volume. Open
`/measurements` on that service. Missing data stays unknown. MCP call traces
are automatic; client model usage, human effort and billing need explicit
receipts. See [measurement collection](references/measurements.md) for the
two MCP tools, version metadata, coverage and interpretation. This does not
change the adaptive planning loop or the skill instructions.

## License

[MIT](LICENSE).
