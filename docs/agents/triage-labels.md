# Issue triage and pull request checks

[Issue triage](../../.github/workflows/issue-triage.yml) runs once when the
repository owner opens a new issue. Leave its state unset for automatic
triage. The workflow uses OpenAI API credits to read the title and body
against the repository and records its reasoning, checks and questions
in the Actions summary. It adds a category (`bug` or `enhancement`) and one
state. It never closes issues or posts issue comments.

| State | Next step |
| --- | --- |
| `ready-for-agent` | Start implementation in Codex when you choose. No coding job starts automatically. |
| `needs-info` | Supply missing details and follow up with interactive `/triage`. |
| `needs-triage` | Resolve scope, uncertainty or dependencies. |
| `ready-for-human` | A person needs to make a decision, access a service or verify behavior. |
| `wontfix` | Reserved for a manual decision. |

Edits, reopens and reruns do not repeat paid triage. Existing state labels,
conflicting categories, closed or locked issues and changed titles or bodies
prevent labeling. A category change during assessment also stops the write.
If two state labels appear during a simultaneous edit, the job flags the
conflict. Keep the intended state manually.

[CI](../../.github/workflows/ci.yml) runs Python, dashboard and triage tests
on PRs to `main`, including drafts, and on pushes to `main`. It receives no
OpenAI key. [AI review](../../.github/workflows/ai-review.yml) uses the shared
reviewer on the owner's same-repository, non-draft PRs to `main` for owner
events. It posts advisory feedback on eligible changes. Follow-up reviews
focus on changed files when comparison is possible. Failed CI runs linked to
the current PR revision can trigger diagnosis using job and step names and
filtered changes. Raw logs are excluded. Fixes and merges stay manual.

To pause automatic PR review or diagnosis, set `AI_REVIEW_ENABLED` or
`AI_DIAGNOSIS_ENABLED` to `false` respectively. Disable **Issue triage** in
Actions to pause new issue assessments independently.
