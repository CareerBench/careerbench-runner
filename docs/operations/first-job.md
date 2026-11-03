# Your first job

From a running stack to a downloaded set of conversations, first in the browser, then
the same steps with Swagger or curl for scripting. It assumes
[Running it locally](running-locally.md) is done up to `just load-content`, and one
provider key in `.env` (this page uses `ANTHROPIC_API_KEY`; the OpenRouter variant is
shown next to it).

Every job makes paid calls: the persona model plays the learner on every turn, the
advisor answers on every turn (unless the target is `echo`), and Auto-evaluate adds the
judges. A job with one persona, one goal and Auto-evaluate off is a cheap first test,
typically a few cents.

## In the browser

Log in at http://127.0.0.1:1080/admin/ with the account from `just admin`, then open
the Explorer at http://127.0.0.1:1080/.

1. **Create a target.** Open **Targets**, then **New target**. Name it, pick the
   `anthropic` interface and fill in:
    - **Model**: Anthropic's native id, such as `claude-sonnet-4-6`. Start typing and
      the field suggests the models your `ANTHROPIC_API_KEY` can use.
    - **Effort**: required. `none` (no thinking) is the cheapest and a good start.
    - **Max tokens**: the ceiling on each reply; empty means 1024.
    - **System prompt**: empty means the shipped neutral career-advisor prompt.

   For OpenRouter instead, pick `openrouter` and use OpenRouter's `vendor/model` id
   (`anthropic/claude-sonnet-4.6`), which the field also suggests as you type; it has a
   temperature field instead of effort.

   The interface ships with the runner, but a target is one advisor configuration you
   choose, so you create one per model or prompt you want to compare. Targets can't be
   edited: to change the model or prompt, create another one. Saving checks that the
   model exists and costs nothing.

2. **Start a job.** Open **New job** (or "Start a job" next to the target). Pick the
   target, check one persona and one goal, keep the multiplier at 1 and leave
   **Auto-evaluate** off: one conversation is a cheap test, and Auto-evaluate starts
   paid scoring by the judge panel when the job finishes. Click **Review costs**.

   The review page says who will bill you before anything runs: the advisor's provider,
   model and effort, the persona model, the judges if Auto-evaluate is on, and the
   number of conversations. Click **Start job (incurs costs)**.

3. **Watch it run.** The job page fills in as conversations progress; reload it to
   follow along. If nothing moves after a minute, `just logs worker` shows what the
   worker is doing ([Troubleshooting](running-locally.md#troubleshooting)).

4. **Get the results.** **Download JSON** on the job page saves every conversation
   with its messages. If any conversations failed, **Resume failed conversations**
   runs them again from the start, after the same cost review.

To score the job later, start an eval run with `POST /api/evaluate-job`
([Bench content and evals](../concepts/evals-and-content.md)).

## Scripting it with Swagger or curl

### Why the API needs a key

The same API runs as a hosted service, where the key keeps strangers from spending
your provider keys. Locally it still matters: without it, any web page open in your
browser could send a request to `127.0.0.1:1080` and start paid jobs. The Explorer
pages above use your staff login instead.

`just apikey-create` prints the key once, with a ready-made line to paste:

```bash
just apikey-create my-laptop
# Key (store securely): AbCd1234.xxxxxxxx...
# To use it from this shell (curl examples in the docs read RUNNER_API_KEY):
# export RUNNER_API_KEY='AbCd1234.xxxxxxxx...'
export RUNNER_API_KEY='AbCd1234.xxxxxxxx...'   # paste the line it printed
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
