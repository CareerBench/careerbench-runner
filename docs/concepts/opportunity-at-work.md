# Opportunity@Work

Opportunity@Work contributed a pathways eval and an MCP tool catalog to the
bench. The eval asks whether an advisor's next-step job recommendations are
realistic and desirable against O@W's reference list of observed career moves
for STARs (workers Skilled Through Alternative Routes).

## Research grounding

Most CareerBench evals record Cohen's kappa in `validation_stats` after judge
validation against expert human graders. This pathways eval is different: it is
grounded in Opportunity@Work's STARs research rather than kappa stats. The
studies below are the research that supports the framework and the scoring
rules.

- [Navigating with the STARs](/docs/oaw/navigating-with-the-stars.pdf) —
  *Navigating with the STARs: Reimagining Equitable Pathways to Mobility*
- [Reach for the STARs (2026)](/docs/oaw/reach-for-the-stars-2026.pdf) —
  *Reach for the STARs: Skills and Economic Mobility in the AI Economy*
- [Skills, degrees, and labor market inequality](/docs/oaw/skills-degrees-and-labor-market.pdf) —
  Blair, Debroy, and Heck

## Rubric and MCP tools (in the content repo)

The bench content lives in the sibling content repository
(`eval-persona-goal-content` / careerbench-content):

| What | Where |
|---|---|
| Rubric (judge prompt) | `evals/grounded_next_step_recommendations/judge.md` |
| MCP server and tool signatures | `evals/_schemas/content/tool_servers.yml` (`career_pathways`) |

The judge keeps O@W's applicability rules inside the same prompt (Step 1), then
scores recommended transitions against `eval_recommended_pathways` (Step 2).
The tool catalog names every tool on O@W's MCP server; a runner that can call
tools binds the server name to an endpoint of its own. This first-pass
inclusion shares the rubric and signatures; it does not wire MCP calls into the
default judge panel.

## Related

- [Bench content and evals](evals-and-content.md)
