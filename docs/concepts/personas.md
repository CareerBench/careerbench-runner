# Personas

A **persona** is a database record holding a behavioral **script** (`user_persona`). It is **not** an account on the advisor's side. If the advisor keeps accounts, its interface creates a fresh one **per chat**, so the advisor's memory and actions never accumulate across conversations.

## Stored fields

| Field | Role |
|-------|------|
| `user_persona` | Full text script (summary, context, behavior) injected into the persona LLM prompt each turn |
| `geography` | Optional tag for filtering (`GET /api/user-persona?geography=...`) |
| `content_id` / `slug` / hashes | Optional provenance when loaded from `eval-persona-goal-content` |

## How personas are created

```bash
just load-content
```

Loads the published personas from the bench content checkout. That is the only
way in: a persona meant for a run belongs in the content repo, so every run can
name the commit it came from. `just load-fixtures` adds the demo fixture's two
personas for trying the Explorer without content.

There is no HTTP create API; list only via `GET /api/user-persona`.

## Using personas in jobs

Jobs reference personas by **`persona_ids`** (service UUID or content-repo `content_id`) crossed with **`goal_ids`**. See [REST API](../features/api.md).

An interface whose advisor keeps accounts typically registers a **new** user per transcript, opens a chat for the goal and records those ids in the transcript's **`session_ref`**; the reference `echo` interface records only a session id.

`GET /api/user-persona?random=true&number_of_personas=10` samples personas for a sweep. Personas are never deleted when jobs finish; the scripts are reused across jobs while advisor-side users are not.

How a persona *behaves* in a conversation is the persona LLM plus the built-in prompt; see [One conversation, end to end](../architecture/conversation.md). The admin change view previews the first-turn prompt for a persona against a sample goal.
