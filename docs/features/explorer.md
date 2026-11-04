# Eval Explorer

A staff-gated web UI for creating targets, starting, resuming and exporting
synthetic jobs, and browsing what they produce: jobs (in-progress ones included),
eval runs, their persona × goal grids, per-eval pass rates, and individual
synthetic conversations. It is served at the site root (`/`) and reads directly
from the `SyntheticJob` / `EvalRun` / `Transcript` / `EvalResult` schema; there
are no Explorer-specific models.

- **URL:** http://127.0.0.1:1080/
- **Auth:** staff-only. On your own machine no-login mode signs every browser in as a
  built-in admin with no password (`core/local_login.py`; only with `DEBUG` on, the ports on
  a loopback `CAREERBENCH_BIND_HOST`, and the page opened at `localhost` or a loopback IP;
  `LOCAL_NO_LOGIN=0` turns it off). Otherwise a fresh install sends you to `/setup/` to
  create the first admin account; after that, log in at `/admin/`. The pages that change things use the staff login
  and Django's CSRF protection; they need no API key. Settings needs an admin (superuser).
- **Code:** `explorer/`: routes in `urls.py`, thin `views.py`, the view-model logic in
  `queries.py`, the forms in `forms.py`, setup and Settings in `setup_views.py`, and the New
  target page's model suggestions in `model_suggestions.py`.

## Starting work

The action pages build the same schemas the API accepts and call the same services
(`TargetService`, `JobSubmissionService`, `JobResumeService`, `JobRetrievalService`), so
their checks and error messages are the API's, shown on the page.

| Page | Route | Does |
|------|-------|------|
| Setup | `/setup/` | Only until the first admin with a password exists, and never in no-login mode: email, password, and you are signed in |
| Settings | `/settings/` | Provider API keys (a saved key takes precedence over `.env` and reaches the workers on their next task; only its last four characters are ever shown), Load content from the bench checkout at `CONTENT_PATH` with the loader's counts, and runner API keys for Swagger and scripts (create, shown once; revoke) |
| Targets | `/targets/` | Every target with its interface, model, status and creation date; "Start a job" on ready ones |
| New target | `/targets/new/` | Name and interface, then the interface's fields: model, effort, `max_tokens` and prompt for `anthropic`; model, temperature, `max_tokens` and prompt for `openrouter`; a URL and JSON options for any other interface. The model field suggests ids from the provider's model list as you type (Anthropic's needs an Anthropic key; lists are cached for ten minutes, and if one can't be fetched the field is a plain text box with a note saying why). Any id can still be typed, and Anthropic and OpenRouter targets have their model checked before they are saved; creating a target costs nothing |
| New job | `/jobs/new/` | Name, a ready target, persona and goal checkboxes, multiplier, and Auto-evaluate (off by default, because it starts paid judging). Ticking Auto-evaluate shows the published evals to pick from; at least one is required, and only those are scored. Every list has Select all and Clear. A live line counts the conversations and judged pairs |
| Review and start | `/jobs/new/` (second step) | Nothing runs until you confirm here. The box names who will bill you: the advisor (its interface, model and effort, or "no advisor cost" for `echo`), the persona model, the judges when Auto-evaluate is on, the conversation count and message cap, and that retries are billed too. There is no dollar estimate, because token use per conversation isn't known up front |
| Resume | `/jobs/<uuid>/resume/` | From "Resume failed conversations" on a job page: the same cost review for the conversations that will run again, then `JobResumeService` |
| Download JSON | `/jobs/<uuid>/export.json` | Every conversation of the job with its messages, in the shape of `GET /api/retrieve-synthetic-data`, as one file |

A job's `total_cost` covers the advisor only; the persona's calls are not counted
anywhere in the runner, so check your provider's console for the full spend.
Jobs and targets have no Add button in the Django admin: a row added there would skip
the services (a job with nothing dispatched, a target with no model).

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
| Jobs list | `/jobs/` (the home page; `/` redirects here) | Every `SyntheticJob`, newest first and in-progress ones included: status, live transcript progress, target (name, interface, host), eval-run count; a New job button |
| Job detail | `/jobs/<uuid>/` | One job's transcripts (paginated, filterable by status) plus links to its eval runs; usable while the job is still generating. Resume (when conversations are pending, running or failed) and Download JSON |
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
