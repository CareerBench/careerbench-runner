# Eval Explorer

A staff-gated, read-only web UI for browsing synthetic jobs (in-progress ones
included), eval runs, their persona × goal grids, per-eval pass rates, and
individual synthetic conversations. It is served at the site root (`/`) and
reads directly from the `SyntheticJob` / `EvalRun` / `Transcript` /
`EvalResult` schema; there are no Explorer-specific models.

- **URL:** http://127.0.0.1:1080/
- **Auth:** staff-only. Log in via `/admin/` first (create a superuser with `just admin <email> <password>`;
  `just load-content`).
- **Code:** `explorer/`: routes in `urls.py`, thin `views.py`, and all the
  view-model logic in `queries.py`.

## Seeding it locally

Real transcripts require a generate + evaluate cycle against an advisor (see
[One conversation, end to end](../architecture/conversation.md) and
[Bench content and evals](../concepts/evals-and-content.md)). To explore the UI offline,
load the bundled fixture instead:

```bash
just load-fixtures
```

This installs two eval runs, one per demo job, over a 2×2 persona-by-goal grid:
8 short canned conversations, each scored on 2 demo evals, with passes, fails and
one not-applicable result. Run B passes where run A fails, so comparing the two
runs shows a difference. Everything in it is fictional (`demo_*` slugs, no names,
places or real content) and it makes no advisor or LLM calls. Its rows are separate
from the bench content, so `just load-content` before or after leaves both in place.

## Navigation model

```
runs list  ─▶  run detail  ─▶  grid (persona × goal)  ─▶  conversation
                    │                                          ▲
                    └─▶  evals list  ─▶  eval drilldown ────────┘
                                          (failing conversations)
```

| View | Route | Shows |
|------|-------|-------|
| Runs list | `/runs/` | Every `EvalRun`, newest first, with pass %, applicability %, conversation count, duration, advisor. A banner links to Jobs while any job is generating |
| Jobs list | `/jobs/` (the home page; `/` redirects here) | Every `SyntheticJob`, newest first and in-progress ones included: status, live transcript progress, target (name, interface, host), eval-run count |
| Job detail | `/jobs/<uuid>/` | One job's transcripts (paginated, filterable by status) plus links to its eval runs; usable while the job is still generating |
| Job conversation | `/jobs/<uuid>/conversation/<transcript_uuid>/` | A transcript read straight off the job, no eval run required; partial conversations render as far as they have gotten |
| Run detail | `/runs/<uuid>/` | Pipeline (advisor, persona roleplay, applicability gate, judge panel) and run parameters |
| Grid | `/runs/<uuid>/grid/` | Heatmap of persona rows × goal columns; each cell is one conversation |
| Evals list | `/runs/<uuid>/evals/` | Per-eval pass and applicability rates for the run |
| Eval drilldown | `/runs/<uuid>/evals/<eval_id>/` | One eval's judge / applicability prompt, scope, and its failing conversations |
| Conversation | `/runs/<uuid>/conversation/<transcript_uuid>/` | The transcript plus its persona, goal, per-eval verdicts, and deterministic metrics |
| Axis prompt | `/runs/<uuid>/axis/<persona\|goal>/<uuid>/` | The seed prompt behind a grid row or column |

## How the numbers are computed

Aggregation in `explorer/queries.py` reuses `evals.reporting.BucketCounts`, the
same code path behind `just eval-report`, so the Explorer and the Markdown report
always agree. Every `EvalResult` falls into exactly one bucket:

| Result | `applicable` | `passed` | `error` |
|--------|--------------|----------|---------|
| Pass | `true` | `true` | `false` |
| Fail | `true` | `false` | `false` |
| Not applicable | `false` | `null` | `false` |
| Error | any | `null` | `true` (or `status = failed`) |

- **Pass rate** = passed / (passed + failed); N/A and errors are excluded from
  the denominator.
- **Applicability rate** = (passed + failed) / (passed + failed + not applicable).
- **Grid cell color** is a red→green gradient on the cell's pass ratio, dimmed
  toward grey as its share of N/A results grows. A cell with no transcript
  renders empty.

## Deterministic panel

The conversation and run views also show deterministic (non-LLM) metrics:
formatting-directive correctness, URL validity, tool calls, response-duration
p50, and average response length. Formatting / URL / tool-call rows come from the
tables of an installed checks app registered with the Explorer's deterministic
panel and are **not** produced by an eval run; a deployment without such an app
sees an honest note instead of the rows. Latency p50 and average response length are derived directly
from `TranscriptMetadata` and `Message`, so they populate whenever transcripts
exist. (The bundled fixture ships all of these pre-populated.)
