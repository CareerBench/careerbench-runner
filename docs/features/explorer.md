# Eval Explorer

The CareerBench Runner web UI, staff-gated: create targets, generate synthetic
datasets, evaluate them, browse the bench content (evals, personas and goals), and read
what the runs produce: datasets (in-progress ones included), eval runs, their
persona × goal grids, per-eval pass rates, and individual synthetic conversations. It
is served at the site root (`/` redirects to Synthetic data, or to All datasets for staff who can't launch) and reads directly from the
`SyntheticJob` / `EvalRun` / `Transcript` / `EvalResult` and content schema; there are
no Explorer-specific models. A dataset is a `SyntheticJob`; the API still calls it a job.

- **URL:** http://127.0.0.1:1080/
- **Auth:** staff-only. On your own machine no-login mode signs every browser in as a
  built-in admin with no password (`core/local_login.py`; only with `DEBUG` on, the ports on
  a loopback `CAREERBENCH_BIND_HOST`, and the page opened at `localhost` or a loopback IP;
  `LOCAL_NO_LOGIN=0` turns it off). Otherwise a fresh install sends you to `/setup/` to
  create the first admin account; after that, sign in at `/admin/login/`. Any staff login can browse. The pages that
  spend provider money also need a Django model permission, and use Django's CSRF protection instead of an API key
  (see [Who can launch](#who-can-launch)). Settings needs an admin (superuser).
- **Header:** Evals, Personas, Goals and Coverage browse the bench. **Run a benchmark**
  (1 Targets, 2 Synthetic data, 3 Evaluations: the create pages) is shown only to staff who
  may launch. **Explore results** always lists **Datasets** and **Evaluation runs**, for
  launchers too (staff who can't launch also get Targets there). Settings is shown to admins.
- **Code:** `explorer/`: routes in `urls.py`, thin `views.py` and `bench_views.py`, the
  view-model logic in `queries.py`, `run_overview.py` (the run overview and its CSV export),
  `pricing_display.py` (derived grading dollars), `bench_queries.py`, `coverage_queries.py` and `evaluate_queries.py`, the
  forms in `forms.py`, the persona/goal/eval pools in `pools.py`, setup and Settings in
  `setup_views.py`, and the target model suggestions in `model_suggestions.py`. The look
  lives in the Tailwind theme in `_head.html` and the `cb-*` component classes in
  `static/explorer/explorer.css`; the design exports it follows are kept in
  `docs/design/` as references (open them in a browser).

## Who can launch

Launching costs money, so a staff login alone is not enough. A staff user who lacks the
permission gets a 403 on the page and on its POST, and the matching buttons and links are
hidden. Superusers hold every permission, so admins launch without further setup.

| To do this | Grant this permission |
|---|---|
| Generate or resume a dataset (`/jobs/new/`, `/jobs/<id>/resume/`) | `jobs.add_syntheticjob` |
| Evaluate a dataset (`/evaluations/new/`) | `jobs.add_evalrun` |
| Create a target or send a test message (`/targets/`) | `targets.add_target` |

The saved targets on `/targets/` stay visible to every staff login; only the form needs the
permission. Resuming a dataset whose auto-eval has not run yet (one submitted through the
API with `auto_evaluate`) also starts the judges, so it needs `jobs.add_evalrun` as well.

Product people get a staff account without superuser rights and can browse everything
else. Create it under **Users** in `/admin/` (tick *Staff status*) and grant the permissions
above to anyone who should launch, directly or through a group. The API and the shared
provider keys are separate: an API key can still submit jobs, and every launcher spends the
same provider keys.

## Starting work

The action pages build the same schemas the API accepts and call the same services
(`TargetService`, `JobSubmissionService`, `EvalRunSubmissionService`, `JobResumeService`,
`JobRetrievalService`), so their checks and error messages are the API's, shown on the page.

| Page | Route | Does |
|------|-------|------|
| Sign in | `/admin/login/` | The Runner's own sign-in card; `/admin/` keeps the stock admin pages |
| Setup | `/setup/` | Only until the first admin with a password exists, and never in no-login mode: email, password, and you are signed in |
| Settings | `/settings/` | Four numbered steps, under a reminder to load content first while none is loaded. **1 · Bench content**: Load content from the bench checkout at `CONTENT_PATH`, with the loaded version and the counts of evals, personas and goals. **2 · Provider keys**: a saved key takes precedence over `.env` and reaches the workers on their next task; only its last four characters are ever shown. **3 · Tool servers**: one row per MCP server in the loaded content's `tool_servers.yml` (URL pre-filled from its `default_url`); a saved URL and API key replace the server's `JUDGE_TOOL_SERVERS` entry. **4 · Runner API keys** for Swagger and scripts (create, shown once; revoke). Ends with "Next: create a target" |
| Create a target | `/targets/` (`/targets/new/` redirects here) | 1 · Interface (one tile per installed interface), 2 · its options: model, effort, `max_tokens` and prompt for `anthropic`; model, temperature, `max_tokens` and prompt for `openrouter`; a URL and JSON options for any other interface, 3 · a name. The model field suggests ids from the provider's model list as you type (Anthropic's needs an Anthropic key; lists are cached for ten minutes, and if one can't be fetched the field is a plain text box with a note saying why). **Send a test message** sends one message to the advisor without saving (one small paid call for Anthropic and OpenRouter, free for `echo`). Saving checks the model and costs nothing. The Saved targets aside lists every target with its interface, model and status |
| Generate a synthetic dataset | `/jobs/new/` | 1 · an optional dataset name (left empty: `{target} · {Mon D}`, with `· v2` / `· v3` if that name is taken), 2 · a ready target, 3 · the personas and goals, each a pool: **All published**, **Filter by label** (label chips; empty groups include everything, any value within a group matches, every group must match) or **Choose** (a searchable list with links to the bench pages). 4 · how many conversations: a **Random sample** of persona × goal pairs (pairs to sample and a seed; the same pools, size and seed always pick the same pairs, and an empty seed is drawn and saved on the dataset) or **Every persona × every goal**, runs per pair, max turns, and the learner (persona) model. The What will run aside counts pairs and conversations live; Recent datasets lists the latest ones |
| Evaluate a dataset | `/evaluations/new/` | 1 · a completed dataset, 2 · the evals: All published or Filter by label, with **Include proposed evals**, 3 · the judges: **Use each eval's configured judge** (an eval's `judge_config`: a single judge, a majority vote of one model, or a panel; evals without one use the deployment panel. The `judge_config` in `applicability.md` gates the same way; gates without one use the applicability model) or **Override with one model** (an Anthropic model id and its thinking effort), 4 · how to call the judges: **Batch API** (recommended, the default: every call through the providers' Batch APIs at half the price, results within a day) or **Sync** (right away at full price, for time-sensitive results; the review warns that it costs twice as much and shows the estimate both ways), 5 · an optional run name (left empty: `{dataset} · {target} · {Mon D}`, with `· v2` / `· v3` if that name is taken). Recent evaluation runs lists the latest ones |
| Review and start | `/jobs/new/` and `/evaluations/new/` (second step) | Nothing runs until you confirm here. The box names who will bill you: for a dataset the advisor (its interface, model and effort, or "no advisor cost" for `echo`), the learner model, the conversation count and message cap; for an evaluation the conversation × eval pairs, the judges of each applicability gate (its own `judge_config`, or the applicability model), and the judge calls each pair makes. Retries are billed too. There is no dollar estimate, because token use per conversation isn't known up front |
| Resume | `/jobs/<uuid>/resume/` | From "Resume failed conversations" on a dataset page: the same cost review for the conversations that will run again, then `JobResumeService` |
| Download JSON | `/jobs/<uuid>/export.json` | Every conversation of the dataset with its messages, in the shape of `GET /api/retrieve-synthetic-data`, as one file |

## Browsing the bench

| Page | Route | Shows |
|------|-------|-------|
| Evals | `/bench/evals/` | Every eval with a judge prompt as a card with its labels, filterable by label (`?content_category=resume&skill_area=domain_guidance`), searchable (`?q=`), sortable (`?sort=`), proposed items hidden unless `?drafts=1` |
| Dynamic evals | `/bench/dynamic-evals/` | The same browser for evals declared as steps; each card also counts the steps by type ("5 steps: 2 LLM, 1 decision, 2 Python") |
| Eval | `/bench/evals/<slug>/` | The judge and applicability prompts, its labels, its judge (configured or the deployment panel) and its agreement with expert labels, or "Pending validation" when there is none. Also the published goals the eval applies to (up to eight). See all opens Goals filtered to those topics; See coverage opens Coverage filtered to this eval. An eval declared as steps (listed under Dynamic evals, which the sidebar then marks) shows its step graph instead of the prompts, then a card per step: its type, model, needs, condition, inputs, its prompt, decision questions, tool or function source, and what it returns |
| Personas, Goals | `/bench/personas/`, `/bench/goals/` | The same browser for personas and goals |
| Persona, Goal | `/bench/personas/<slug>/`, `/bench/goals/<slug>/` | The prompt and labels; a persona page also lists up to three published personas sharing the most engagement style, career stage and topic labels. A goal page lists the evals that apply (up to eight): ones on its topics, then the general evals. See all opens Evals filtered to those topics; See coverage opens Coverage filtered to this goal |
| Coverage | `/bench/coverage/` | Goals down the side, evals across the top, a check where the eval applies: green when they share a topic, rose when the eval is general. The marks come from the `content_category` labels: they say which evals should probably grade a goal, not which ones a run executes (a run uses its `eval_ids`). Above the matrix, the same pairs counted by topic: click a number to show that goal topic and eval topic, or a topic name for the whole row or column (`?goal_category=resume&eval_category=interview`). The sidebar lists each goal and each eval once, to narrow further (`?goal=build_a_resume`). Proposed items stay out. `?format=csv` downloads the matrix on screen |

The filters come from each kind's label file in the content checkout
(`evals/eval_labels.yml` and so on) and its vocabulary (`<kind>/_schemas/content/labels.yml`).
A missing file means no labels yet, not an error: the pages then show no filters.

Jobs and targets have no Add button
in the Django admin: a row added there would skip the services (a job with
nothing dispatched, a target with no model).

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
Datasets ─▶ dataset ─▶ dataset conversation (ungraded) ─▶ graded conversation (via "Graded in" chips)
               │
               └─▶ evaluation run cards ─┐
                                         ▼
Evaluation runs ─▶ run overview ─▶ By eval · Conversations · Persona × goal grid · Criteria detail ─▶ graded conversation
```

A dataset conversation (`/jobs/…/conversation/…`) is the transcript as generated: no
verdicts, just the persona and goal prompts. A run conversation (`/runs/…/conversation/…`)
is the same transcript as one evaluation run graded it, with the judges' verdicts and that
run's grading cost. Each dataset conversation links to every run that graded it.

| View | Route | Shows |
|------|-------|-------|
| Datasets | `/jobs/` | Every `SyntheticJob`, newest first and in-progress ones included, with status tabs (`?status=completed`, `generating` or `failed`). Search (`?q=`, the dataset, target or persona model name) and **Target**, **Interface** and **Persona model** multi-select dropdowns (`?target=`, `?interface=`, `?persona_model=`) work as on Evaluation runs, with counts over every dataset. Each card: target tested (and its interface), persona model, personas × goals, live progress, learner and AI coach cost, how many eval runs it has and the best completed pass rate; Open and Evaluate |
| Dataset | `/jobs/<uuid>/` | Status, generation cost (learner + AI coach), Download JSON and Evaluate; **How it was generated** (target, persona model, persona and goal counts, pairing, message cap, the content version loaded at the time); **Evaluation runs on this dataset** as cards (pass rate, evals, judges, started, derived grading cost); the conversations table (paginated, filterable by status) with a **Pass rate** column from one run (`?run=<uuid>`, default the newest completed). Resume when conversations are pending, running or failed |
| Dataset conversation | `/jobs/<uuid>/conversation/<transcript_uuid>/` | Persona × goal, target, persona model and dataset; a chip per run that graded it with this conversation's pass rate; status, end reason, message count, learner and AI coach cost; the transcript (past ten messages folded behind "Show the other N messages"); Persona and Goal tabs. Partial conversations render as far as they have gotten |
| Evaluation runs | `/runs/` | Every `EvalRun`. Search matches the run, dataset or target name as you type (`?q=`); **Target** (grouped by interface, searchable), **Interface** and **Status** (completed, running, failed) are multi-select dropdowns (`?target=<uuid>&target=<uuid>`, `?interface=`, `?status=`), each option showing its total run count, with targets that have no runs greyed out last. Picks within a dropdown widen the list; dropdowns and search narrow it. Active filters show as removable chips with **Clear all filters** and "X of Y runs". Sort: newest first, highest or lowest pass rate (`?sort=pass_desc` / `pass_asc`; ungraded runs last). Filtering runs in the browser and is kept in the URL. Each card: graded dataset, target, persona model, judges, eval count, highest and lowest eval; pass rate, applied %, verdicts, duration and cost with its gate / judges split ("so far" and an estimated total while running); Open run, Dataset, Details, and Compare runs. A banner links to generating datasets |
| Run overview | `/runs/<uuid>/overview/` (a plain visit to `/runs/<uuid>/` lands here) | **What was run** (target, persona model, applicability gate, judge panel, evals, content version); **Cost of this run** split into gate and judges with check and call counts, next to what generating the dataset cost; pass rate, applied, conversations and duration tiles; tabs **By eval** (skill area, judge confidence, applied to, pass rate, gate and judge cost per eval), **Conversations** (`?tab=conversations`), **Persona × goal** (the grid) and **Criteria detail**. Export CSV and Compare |
| Export CSV | `/runs/<uuid>/export.csv` (`?by=conversation` for one row per conversation) | Per eval (or per conversation): pairs, applied, pass / fail / n/a / error counts, pass rate, gate and judge tokens (input, cached, output, reasoning), call counts, and the derived gate, judge and total dollars, like the pilot reports under `reports/` |
| Run details | `/runs/<uuid>/` (htmx modal) | Pipeline (advisor, persona roleplay, applicability gate, judge panel) and run parameters |
| Grid | `/runs/<uuid>/grid/` | Heatmap of persona rows × goal columns; each cell is one conversation |
| Criteria | `/runs/<uuid>/evals/` | Per-eval pass and applicability rates for the run |
| Eval drilldown | `/runs/<uuid>/evals/<eval_id>/` | One eval's judge / applicability prompt, scope, and its failing conversations |
| Run conversation | `/runs/<uuid>/conversation/<transcript_uuid>/` | Persona × goal, target, persona model and judges; pass rate and pass / fail / n/a counts; a cost line for the learner and AI coach (from generation) and the gate and judges (this conversation's grading in this run); the transcript, folded like the dataset view; then Persona, Goal, **LLM as a judge** and Deterministic tabs. Each eval is a card with one verdict, decided by majority of its judge votes like the run's pass rate, labelled single judge, "Majority of N judges · K of N pass", or Applicability gate when it didn't apply (naming the gate's model). Under it each judge's vote with its own reasoning (long rationales fold), and the applicability check's reasoning once. An eval still waiting on a judge shows PENDING, not FAIL, and stays out of the pass, fail and N/A counts and the pass % until every vote is in. Below the votes, one line per MCP tool call its steps made (the step, the tool, its input and the start of its result; errors in red), and a link that opens its result |
| Eval result | `/runs/<uuid>/conversation/<transcript_uuid>/evals/<eval_id>/` (a modal) | One conversation × eval: each judge's verdict, model and reasoning. Links on to the eval definition. For an eval declared as steps: per judge, the step graph coloured by status (ran, skipped, failed, not run) and a card per step with its model, time, tokens, output, decision answers with their confidence (uncertain ones flagged), error and tool calls; clicking a node opens its card |
| Step grid | `/runs/<uuid>/evals/<eval_id>/steps/` | An eval declared as steps across the run, after Airflow's grid view: the step graph, then one row per conversation and judge with a square per step (ran, skipped, failed, not run) and the verdict; each column counts its steps' outcomes and average time. A square opens that result at that step. Reached from the eval's definition (the run's Criteria tab, where such evals carry a `steps` badge) or its result |
| Axis prompt | `/runs/<uuid>/axis/<persona\|goal>/<uuid>/` | The seed prompt behind a grid row or column |

## What things cost

**Generation.** A transcript's `total_cost` is the AI coach (only when the target reports
it; many don't); `persona_total_cost` and the `persona_*` token fields cover the learner
LLM, which the runner prices itself. Dataset pages show the two side by side.

**Grading.** There is no dollar column per grading stage. The Explorer derives the
**gate** (applicability check) and **judges** dollars from each `EvalResult`'s stage tokens,
priced with `CostCalculator` on the model that ran the stage (an eval's own gate model from
the run's `gate_slots`, else the run's applicability model; the judge's from the row), times
`BATCH_PRICE_FACTOR` for a batch run (`explorer/pricing_display.py`). `*_prompt_tokens` are
non-cached input and `*_cached_tokens` are cache reads, priced at the cheaper cached rate;
reasoning is already inside the output tokens. Results written before the cached columns
existed counted cache reads as input, so older runs price a little high. A model with no
price on file is named on the run overview and left out of the sum. `EvalResult.total_cost`
is still recorded at write time but no page reads it.

The public API exposes token counts only (costs stay off the JSON).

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
- **Grid cell color** runs from red at a 0% pass ratio through a light neutral at
  50% to green at 100%, washed toward grey as its share of N/A results grows. A cell
  with no transcript renders empty. Pass rates drawn as text or bars use the same
  red and green with amber at 50%, so they stay readable on white.
- **A pair's verdict** (one conversation × one eval) is a majority of its judge
  votes: more passes than fails is a pass, a tie is a fail, every vote errored is an
  error, and a pair still waiting on any vote is pending. Every page shows a pending
  pair as pending (the conversation page and the side-by-side compare included), never
  as a fail.

## Deterministic panel

The conversation and run views also show deterministic (non-LLM) metrics:
formatting-directive correctness, URL validity, tool calls, response-duration
p50, and average response length. Formatting / URL / tool-call rows come from the
tables of an installed checks app registered with the Explorer's deterministic
panel and are **not** produced by an eval run; a deployment without such an app
sees an honest note instead of the rows. Latency p50 and average response length are derived directly
from `TranscriptMetadata` and `Message`, so they populate whenever transcripts
exist. (The bundled fixture ships all of these pre-populated.)
