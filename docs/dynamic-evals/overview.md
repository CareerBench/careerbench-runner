# Dynamic evals

A classic eval judges from two things: the transcript and the rubric in its prompt. A
**dynamic eval** also needs data that lives outside the bench and is fetched while it
judges: a directory of related occupations to check the advisor's suggestions against, an
occupation lookup to tell which job the user means. The data comes from tools on an MCP
server. The bench content names the server and the tools; each deployment says where the
server runs.

A dynamic eval is still just content: a `judge.md` whose rubric tells the judge what to look
up and how to grade, a `tools` block naming what it may call, and optionally an
`output.schema.json` that makes the judge return its working as data next to the verdict.
The runner's part is small: bind the server, keep its token live, let the judge call the
tools, check and store what comes back. A new rubric never needs runner code.

## One pair, step by step

```excalidraw
dynamic-evals-workflow
```

1. **The judge does every step in one call.** The rubric in `judge.md` lays the work out as
   steps, each with its own job and its own output fields. For the bundled example:
   - **Step 1, decide whether the eval applies**: look up the user's occupation with
     `find_occupation` and rule on applicability before reading any suggestion; output
     `subject_code`, `applicability` and `not_applicable_reason`.
   - **Step 2, extract the advisor's suggestions**, each looked up with
     `find_occupation`; output `suggestions[].stated` and `suggestions[].code`.
   - **Step 3, check each suggestion** against the occupations `related_occupations`
     lists for the user's; output `suggestions[].supported`.
   - **Step 4, decide**: the rules that need the suggestions, then the supported share; output
     `supported_share`, `applicable`, `passed` and `reasoning`.

   The tool calls go through Anthropic's MCP connector, with only the tools the eval allows.
2. **It returns structured output.** Without an `output.schema.json` the judge returns the
   usual `passed` and `reasoning`. With one, it returns JSON in that shape: its working (the
   codes it chose, whether each suggestion is on the related list, the share it computed) and then `applicable`, `passed` and `reasoning`. The runner checks the output
   against the schema.
3. **The runner reads the verdict and keeps the working.** `applicable`, `passed` and
   `reasoning` become the result row's verdict; the whole output is stored as `details`, and
   every tool call as `tool_calls`.

Because the working is data, a reviewer can see why a verdict came out the way it did: "the
judge took the wrong code for the user's job, so it checked the suggestions against the
wrong list". It also
makes accuracy checks possible step by step: compare the stored codes with expected ones, or
recompute the verdict from the stored numbers to catch arithmetic the judge got wrong.

## The building blocks

| Where | Piece | What it is |
|---|---|---|
| Content repo | `judge.md` | The rubric, written as the steps the judge takes |
| Content repo | `tools` in `judge.md` / `applicability.md` | The server and the tools that prompt's model may call |
| Content repo | `output.schema.json` (optional) | The shape the judge returns: its working, then the verdict fields |
| Content repo | `evals/_schemas/content/tool_servers.yml` | The servers an eval may name and the tools each offers; no URLs or secrets |
| Deployment | `JUDGE_TOOL_SERVERS` | Binds each server name to a URL and a static token or an OAuth refresh token |
| Runner | `evals/tool_servers.py`, `evals/tool_auth.py` | Resolves bindings and keeps tokens live (OAuth tokens refreshed under a lock, the rotated refresh token in `ToolServerToken`) |
| Runner | Anthropic's MCP connector | How the judge's tool calls reach the server |
| Runner | `evals/output_schema.py` | Checks an output schema and reads the verdict out of a judge's output |
| Runner | `EvalResult`, `EvalRun` | `tool_calls` and `details` per result; each tool server's URL per run |

## One pair, end to end in a run

1. **Submission.** The run checks every eval it was given: its tool servers are bound, its
   `output.schema.json` (if any) requires the verdict fields, and its judges are Anthropic
   models where it calls tools or has a schema. A named eval that can't run here rejects the
   run with the reason; a run of all evals leaves it out. The run records each server's URL.
2. **Gate.** When the eval has an `applicability.md`, it runs first, calling its own tools if
   it declares any. With an `output.schema.json` that has `applicable`, the judge can rule
   the eval not applicable itself, so the gate becomes optional.
3. **Each judge slot.** One model call with the tools, as above. A slot that fails (a tool
   error, output that breaks the schema, a refused token) is an error row that still carries
   the tool calls it made, with the reason in its reasoning.
4. **Settling.** The pair's verdict is the majority of its slots, as for any eval.

In batch mode these evals run synchronously inside the batch run: a tool loop can't run in a
provider batch, and batch requests use the fixed verdict schema.

## What is pinned, and what isn't

The content hashes pin the rubric, the schema and the tool list; the run records each
server's URL. The server's data is not pinned: the same transcript can score differently once
that data changes. And the judge is a model: two runs can read the same conversation
differently. Compare runs against the same server, and read `details` and the recorded calls
when a result moves.

## Next

- [Tool servers](tool-servers.md): declaring tools, binding servers (static and OAuth), how
  the judge reaches them, what is checked and recorded.
- [Structured output](structured-output.md): writing an `output.schema.json`, what the runner
  reads from it, and the bundled example.
- [Evals declared as steps](dags.md): an `eval.yml` that splits a rubric into llm, decision
  and python steps, so judgment stays with a model and the arithmetic doesn't.
