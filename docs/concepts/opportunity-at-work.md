# Opportunity@Work

Opportunity@Work contributed a pathways eval and an MCP tool catalog to the
bench. When the user asks where they could move from their current job, the eval
asks whether the advisor's recommended next steps are realistic and desirable
moves according to real, observed, upwardly mobile career pathways based on
O@W's research on STARs (workers Skilled Through Alternative Routes).

## Research grounding

Most CareerBench evals record Cohen's kappa in `validation_stats` after judge
validation against expert human graders. This pathways eval is different: it is
grounded in Opportunity@Work's STARs research rather than kappa stats, so the
Explorer shows its confidence as N/A and sorts it after strong and before
moderate. The study list, note and heading live in the content repo's
`evals/_schemas/content/research_sources.yml` (`oaw_stars`); both pathways evals
declare `research_grounding: oaw_stars`. The studies below are the research that
supports the framework and the scoring rules.

- [Navigating with the STARs](https://www.opportunityatwork.org/topics/reports/navigating-with-the-stars) —
  *Navigating with the STARs: Reimagining Equitable Pathways to Mobility*
- [Reach for the STARs (2026)](https://www.opportunityatwork.org/topics/reports/reach-for-the-stars) —
  *Reach for the STARs: Skills and Economic Mobility in the AI Economy*
- [Skills, degrees, and labor market inequality](https://www.nber.org/papers/w28991) —
  Blair, Debroy, and Heck

## Rubric and MCP tools (in the content repo)

The bench content lives in the sibling content repository
(`eval-persona-goal-content` / careerbench-content):

| What | Where |
|---|---|
| Published eval (O@W's rubric, one model with tools) | `evals/grounded_next_step_recommendations/` (rubric in `prompts/judge.md`) |
| Proposed step-by-step version | `evals/grounded_next_step_recommendations_dag/` |
| Research sources (STARs studies) | `evals/_schemas/content/research_sources.yml` (`oaw_stars`) |
| MCP server and tool descriptions | `evals/_schemas/content/tool_servers.yml` (`career_pathways`) |

The published eval runs O@W's rubric as written. Its `judge` step is one Opus
call that may use `lookup_occupation` and `eval_recommended_pathways`. It decides
applicability (Step 1), scores each recommended transition against the pathways
list (Step 2), and returns PASS, FAIL or N/A. A small Python step maps that label
to the runner's verdict, so N/A conversations are recorded as not applicable.

The step-by-step version splits the same rubric into model, tool and Python
steps. It stays proposed while the two are compared.

`tool_servers.yml` lists only the two tools the evals call, with O@W's
descriptions. They are shown on the eval page. The judge model reads O@W's
server's own descriptions at run time, so the two can differ until both are
updated. The runner's `.env.example` binds `career_pathways` with O@W's
publishable CareerBench key; replace it with your own key on the Settings page
or in `JUDGE_TOOL_SERVERS`.

The `run_oaw_notebook_eval` command reads the same rubric from
`Data/Rubric.md`. Keep it in sync with the content repo's `prompts/judge.md`.

## Related

- [Bench content and evals](evals-and-content.md)
