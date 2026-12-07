# Tool servers

A dynamic eval reaches outside data through tools on an MCP server. An `llm` step in
`eval.yml` names the server and the tools its model may call:

```yaml
steps:
  applicability:
    type: llm
    tools:
      - server: occupation_reference
        allow: [find_occupation, related_occupations]
```

A `tool` step instead names a server and one tool and calls it with arguments taken from
earlier steps, with no model deciding the call:

```yaml
steps:
  lookups:
    type: tool
    needs: [suggestions]
    server: occupation_reference
    tool: find_occupation
    for_each: {in: steps.suggestions.output.titles, as: title}
    arguments: {query: "{{title.query}}"}
```

Later steps read what a tool returned with `steps.<id>.tool_results.<tool>`
([Evals declared as steps](dags.md)).

## Declaring and binding a server

The content repo declares each server and its tools in
`evals/_schemas/content/tool_servers.yml`, but never says where a server runs. Each
content load stores that file's servers with the loaded version (`ContentSnapshot`), since
a deployed runner keeps no content checkout after the load. The Settings page lists one row
per stored server, its URL pre-filled from the server's optional `default_url`, and an eval
page describes the tools that eval's own steps call. Both show what the latest load stored,
so load the content again after `tool_servers.yml` changes.

The deployment binds each name to an endpoint, either on the Settings page (step 3, Tool
servers: a URL and API key, which replace that server's `.env` entry) or in
`JUDGE_TOOL_SERVERS`:

```json
{
  "occupation_reference": {
    "url": "https://mcp.example.org/",
    "authorization_token": "..."
  }
}
```

### Publishable keys

A server's owner may issue a key meant for every bench user, not a private
credential each runner brings. Opportunity@Work's `career_pathways` ships one, and the
runner binds it by default to `https://mcp.opportunityatwork.org/` (the
`PUBLISHABLE_TOOL_SERVERS` constant in `conf.py`), so the pathways eval runs on a fresh
checkout with no `.env`. The key is shared by everyone who runs the bench and is
rate-limited, so `cache_tools` keeps repeat calls off it. To use your own key, bind
`career_pathways` in `JUDGE_TOOL_SERVERS` (an entry with the same name replaces the
built-in one; other names are added next to it) or save a binding on the Settings page, which
replaces either one. Removing the saved binding falls back to the `.env` entry, then to the
built-in default.

### Servers with expiring OAuth tokens

A server that issues expiring OAuth access tokens is bound with its refresh token
instead:

```json
{
  "occupation_reference": {
    "url": "https://mcp.example.org/",
    "oauth": {
      "token_url": "https://mcp.example.org/token",
      "client_id": "...",
      "refresh_token": "..."
    }
  }
}
```

The runner refreshes the access token a few minutes before it expires. Such servers
usually rotate the refresh token on every use and revoke the grant when an old one is
reused, so the current refresh token is kept in the database (`ToolServerToken`) and only
one worker refreshes at a time. Configure a new refresh token and the runner starts over
from it. Never use the configured refresh token anywhere else once the runner has used it.

### Caching a tool's results

A binding may list tools whose results `tool` steps can reuse:

```json
{
  "occupation_reference": {
    "url": "https://mcp.example.org/",
    "authorization_token": "...",
    "cache_tools": ["find_occupation", "related_occupations"]
  }
}
```

A `tool` step calling one of these keeps each result in Redis for `DAG_TOOL_CACHE_TTL_S`
seconds (a day by default; `0` turns caching off), keyed by the server's URL, the tool and
its arguments. The same call within that time, from any worker, any conversation or any run,
is answered from the cache without reaching the server. Error results are never kept. If
Redis can't be reached, the call goes to the server as usual. Caching applies only to `tool`
steps; `llm` steps' calls go through Anthropic and are never cached.

List only tools that read data and answer the same request the same way. A cached result is
as old as the TTL allows, so after the server's data changes, either wait out the TTL or
clear the cache (`manage.py shell -c "from django.core.cache import caches;
caches['tool_results'].clear()"`) before comparing runs.

## How the runner calls them

An `llm` step calls the tools it allows through Anthropic's MCP connector: the runner sends
the server's URL and a live token with the request, enables only the allowed tools, and
Anthropic makes the calls. The runner itself never connects to the server. So the URL must
be reachable from the internet, and `llm` steps run on Anthropic models only. An `llm` step
without a pinned `model` runs on each judge slot's model, so give the eval its own
`judge_config` with an Anthropic judge if the deployment panel has another provider.

A `tool` step is the opposite: the runner connects to the server itself, over MCP's
streamable HTTP transport with the same live token as a bearer header, makes the calls in
order over one session, and stops at the first error. So the URL must be reachable
from the runner's workers, and the step runs the same whatever the judge's provider.
`DAG_TOOL_TIMEOUT_S` bounds each call. A call that fails in transport (a dropped connection,
a protocol error, a rate limit) closes the session and is tried again on a new one, up to
`DAG_TOOL_MAX_ATTEMPTS` times, waiting
`DAG_TOOL_RETRY_BACKOFF_S` before the second try and twice as long before each next one, up to
`DAG_TOOL_RETRY_BACKOFF_MAX_S`; an error result from the tool itself is not retried. A
`for_each` step waits `DAG_TOOL_CALL_PACE_S` between calls, so a rate-limited server isn't
flooded. The step's time limit covers every call, retry and wait; past it the step is an error.

## What the runner checks and records

- **Binding.** `load-content` loads an eval whose server (of an `llm` or a `tool` step) isn't
  bound, with a warning line under `evals`. An eval run that names such an eval, or gives an `llm` step a
  non-Anthropic judge, is rejected with the reason. A run of all published evals leaves
  out the ones that can't run here.
- **Recording.** Every call is kept on the result row in `tool_calls`, each
  `{step, server, tool, input, result, is_error}` with the result cut to 4,000
  characters, plus `cached: true` when the cache answered it; the step that made it keeps the whole result for the steps after it.
  `GET /api/retrieve-eval-run` returns the calls, and the run's `tool_servers` (each
  server's URL, never its token). The Explorer lists the calls under each result's
  reasoning, and a result's panel shows each one in full under its step.
- **Batch mode.** A tool loop can't run in a provider batch, and neither can a tool step, so a batch-mode run runs
  these evals synchronously, the way it treats a provider without a batch client.
- **Rate limits.** In sync mode every conversation × eval pair is its own Celery task, so
  several pairs can call one server at once. `EVAL_DISPATCH_SEQUENTIAL=1` queues a run's pairs
  as a chain, one after another, for a server that can't take that; leave it off otherwise.
- **Long loops.** When Anthropic pauses a long tool loop (`pause_turn`), the step
  resumes it, up to `JUDGE_TOOL_MAX_CONTINUATIONS` times, then records an error.
- **What isn't pinned.** The content hashes pin the eval's files, not the server's data.
  The same transcript can score differently once the server's data changes, so compare
  runs against the same server only, and read the recorded calls when a result moves.
