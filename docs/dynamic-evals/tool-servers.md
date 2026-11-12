# Tool servers

A dynamic eval reaches outside data through tools on an MCP server. An eval's `judge.md`
or `applicability.md` frontmatter names the server and the tools that prompt's model may
call:

```yaml
tools:
  - server: occupation_reference
    allow: [find_occupation, related_occupations]
```

## Declaring and binding a server

The content repo declares each server and its tools in
`evals/_schemas/content/tool_servers.yml`, but never says where a server runs. The
deployment binds each name to an endpoint in `JUDGE_TOOL_SERVERS`:

```json
{
  "occupation_reference": {
    "url": "https://mcp.example.org/",
    "authorization_token": "..."
  }
}
```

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

## How the runner calls them

The judge and the gate call the tools their prompt allows through Anthropic's MCP
connector: the runner sends the server's URL and a live token with the request, enables
only the allowed tools, and Anthropic makes the calls. The runner itself never connects to
the server. So the URL must be reachable from the internet, and every judge of such an
eval must be an Anthropic model. Give the eval its own `judge_config` with an Anthropic
judge if the deployment panel has another provider. The same holds for a gate that calls
tools: every judge in its `applicability.md` `judge_config` must be Anthropic.

The verdict is the usual one: the gate returns applicable or not, the judge pass or fail.
An `output.schema.json` makes the judge return its working too
([Structured output](structured-output.md)).

## What the runner checks and records

- **Binding.** `load-content` loads an eval whose server isn't bound, with a warning
  line under `evals`. An eval run that names such an eval, or gives it a non-Anthropic
  judge, is rejected with the reason. A run of all published evals leaves out the ones
  that can't run here.
- **Recording.** Every call is kept on the result row: `applicability_tool_calls` for
  the gate and `tool_calls` for the judge, each `{server, tool, input, result, is_error}`
  with the result cut to 4,000 characters. `GET /api/retrieve-eval-run` returns both,
  and the run's `tool_servers` (each server's URL, never its token). The Explorer lists
  the calls under each result's reasoning, and a result's panel shows each one in full.
- **Batch mode.** A tool loop can't run in a provider batch, so a batch-mode run gates
  and judges these evals synchronously, the way it treats a provider without a batch
  client.
- **Long loops.** When Anthropic pauses a long tool loop (`pause_turn`), the judge
  resumes it, up to `JUDGE_TOOL_MAX_CONTINUATIONS` times, then records an error.
- **What isn't pinned.** The content hashes pin the prompts, not the server's data.
  The same transcript can score differently once the server's data changes, so compare
  runs against the same server only, and read the recorded calls when a result moves.
