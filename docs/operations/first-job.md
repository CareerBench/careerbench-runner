# Your first job

From a running stack to a downloaded set of conversations, first in the browser, then
the same steps with Swagger or curl for scripting. It assumes
[Running it locally](running-locally.md) is done: on **Settings** you have saved a provider key and loaded the content (this page uses an
Anthropic key; the OpenRouter variant is shown next to it).

Every dataset makes paid calls: the learner (persona) model plays the learner on every
turn and the advisor answers on every turn (unless the target is `echo`). Evaluating it
adds the judges. A dataset of one persona and one goal is a cheap first test, typically
a few cents. In the UI a job is called a dataset; the API keeps the name job.

## Best way to run a small test

Do this before a full published run:

1. **Pick a cheap, fast target.** Prefer a low-cost model, not a frontier thinking model.
   Examples: Claude Haiku on the `anthropic` interface with **Effort** `none`, or
   GPT-4o mini / Gemini Flash via `openrouter` (or the current equivalent on that
   provider). **Send a test message** before you save.
2. **Choose a couple of personas and a couple of goals** — for example two of each
   (a 2×2 grid, four conversations). Enough to see the persona × goal grid; far
   cheaper than All published.
3. **Create a synthetic dataset** from those selections. Read the cost review before
   you start generating.
4. **Evaluate with Sync** so verdicts show up right away. Sync is full price; Batch
   is about half the price but slower — fine for later, once the smoke test works.
5. **Check costs** on the review screen and again on the dataset / run pages after
   it finishes.
6. **View results** — open the run overview, skim the persona × goal grid, then open
   one conversation and one judge rationale.

The steps below walk through the same flow in detail (including a 1×1 first run if
you want to start even smaller).

## In the browser

Open the Runner at http://127.0.0.1:1080/ (on your own machine you are signed in
automatically; otherwise sign in with your admin account).

1. **Create a target.** Open **Targets**. Pick the `anthropic` interface, fill in its
   options and name it:
    - **Model**: Anthropic's native id, such as `claude-sonnet-4-6`. Start typing and
      the field suggests the models your Anthropic key can use.
    - **Effort**: required. `none` (no thinking) is the cheapest and a good start.
    - **Max tokens**: the ceiling on each reply; empty means 1024.
    - **System prompt**: empty means the shipped neutral career-advisor prompt.

   For OpenRouter instead, pick `openrouter` and use OpenRouter's `vendor/model` id
   (`anthropic/claude-sonnet-4.6`), which the field also suggests as you type; it has a
   temperature field instead of effort.

   **Send a test message** checks the advisor answers before you save (one small paid
   call). The interface ships with the runner, but a target is one advisor configuration
   you choose, so you create one per model or prompt you want to compare. Targets can't
   be edited: to change the model or prompt, create another one. Saving checks that the
   model exists and costs nothing.

2. **Generate a dataset.** Open **Synthetic data**. Pick the target (the dataset
   name is optional: left empty it defaults to the target and today's date). Under personas and goals choose **Choose** and tick one of each, and under
   how many conversations pick **Every persona × every goal** with one run per pair:
   one conversation is a cheap test. (For a real comparison, keep **All published** or
   **Filter by label** and a **Random sample** with a fixed seed, so a second target gets
   the same pairs.) The What will run box counts the conversations as you go. Click
   **Review costs**.

   The review page says who will bill you before anything runs: the advisor's provider,
   model and effort, the learner model, the number of conversations and the message
   cap. Click **Start generating (incurs costs)**.

3. **Watch it run.** The dataset page fills in as conversations progress; reload it to
   follow along. If nothing moves after a minute, `just logs worker` shows what the
   worker is doing ([Troubleshooting](running-locally.md#troubleshooting)).

4. **Get the results.** **Download JSON** on the dataset page saves every conversation
   with its messages. If any conversations failed, **Resume failed conversations**
   runs them again from the start, after the same cost review.

5. **Evaluate it (optional, paid).** Open **Evaluations**, pick the finished dataset,
   keep **All published** evals and **Use each eval's configured judge**, and review the
   costs: the page lists the conversation × eval pairs and the judge calls each makes.
   **Start evaluation (incurs costs)**, then open the run from **All runs** for the
   persona × goal grid and the per-eval results.

## Scripting it with Swagger or curl

### Why the API needs a key

The same API runs as a hosted service, where the key keeps strangers from spending
your provider keys. Locally it still matters: without it, any web page open in your
browser could send a request to `127.0.0.1:1080` and start paid jobs. The browser
pages above use your staff login instead.

Create one under **Runner API keys** on **Settings** (or with `just apikey-create my-laptop`).
The key is shown once, with a ready-made line to paste into your terminal:

```bash
export RUNNER_API_KEY='AbCd1234.xxxxxxxx...'   # paste the line Settings showed
```

`RUNNER_API_KEY` is only a variable in your terminal: the runner never reads it, and it
does not belong in `.env`. What the runner sees is the `Authorization: Api-Key ...`
header the commands below send. In **Swagger** (http://127.0.0.1:1080/api/docs), click
**Authorize** and paste `Api-Key <key>` instead; each endpoint's description warns when
it starts paid work.

### The same four steps

Create the target (free; the model is checked):

```bash
curl -s -X POST http://127.0.0.1:1080/api/targets \
  -H "Authorization: Api-Key $RUNNER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name": "sonnet-no-thinking", "interface": "anthropic",
       "options": {"model": "claude-sonnet-4-6", "effort": "none"}}'
```

The OpenRouter equivalent is
`{"name": "sonnet-or", "interface": "openrouter", "options": {"model": "anthropic/claude-sonnet-4.6"}}`.

Look up the ids the job needs: `target_id` from the targets, `persona_uuid` from the
personas, `goal_id` from the goals (add `| python3 -m json.tool` to read them):

```bash
curl -s http://127.0.0.1:1080/api/targets -H "Authorization: Api-Key $RUNNER_API_KEY"
curl -s http://127.0.0.1:1080/api/user-persona -H "Authorization: Api-Key $RUNNER_API_KEY"
curl -s http://127.0.0.1:1080/api/goals -H "Authorization: Api-Key $RUNNER_API_KEY"
```

Submit the job. This starts paid calls at once, and `auto_evaluate` defaults to `true`
in the API, so turn it off explicitly:

```bash
curl -s -X POST http://127.0.0.1:1080/api/generate-synthetic-data \
  -H "Authorization: Api-Key $RUNNER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"job_name": "first-job", "target_id": "<target_id>",
       "persona_ids": ["<persona_uuid>"], "goal_ids": ["<goal_id>"],
       "multiplier": 1, "auto_evaluate": false}'
```

The answer carries `synthetic_job_id`. Poll it, with the messages, until `status` is
`completed`, `partial` or `failed`; `page_size` goes up to 200:

```bash
curl -s "http://127.0.0.1:1080/api/retrieve-synthetic-data?synthetic_job_id=<id>&include_messages=true&page_size=200" \
  -H "Authorization: Api-Key $RUNNER_API_KEY" > first-job.json
```

Re-run failed conversations (billed again):

```bash
curl -s -X POST http://127.0.0.1:1080/api/resume-synthetic-job \
  -H "Authorization: Api-Key $RUNNER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"synthetic_job_id": "<id>"}'
```

[API guide](../features/api.md) has every field.

### Command-line pitfalls

- A backslash must be the **last** character on its line. A space after it, or a
  comment, ends the command there and the next line runs as a command of its own.
- Use straight quotes. Quotes copied from a word processor or chat app (`“ ”`, `‘ ’`)
  break the JSON and the shell quoting.
- `export` lasts for one terminal window. In a new one `$RUNNER_API_KEY` is empty and
  every call answers `{"detail": "Unauthorized"}`; check with `echo $RUNNER_API_KEY` and
  paste the `export` line again (or create a new key: the old one is shown only once).
