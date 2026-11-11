# What CareerBench Runner is

Two names, two things:

- **CareerBench** is the bench: a set of personas, goals and evals for career
  coaching, kept as content in a sibling repository (checked out as
  `eval-persona-goal-content` or an equivalent repo with a compatible structure like `bench-content-sample`), and the method of scoring an advisor with them.
- **CareerBench Runner**, this codebase, runs the bench against an advisor. It
  plays each persona with an LLM, talks to the advisor for a few turns towards a
  goal, and has a panel of LLM judges score every conversation against the evals.

Run the same bench against two versions of an advisor and you can say whether the
change made coaching better. That is the whole purpose.

Two things make it more than a script:

- **The advisor is pluggable.** A target interface is a Django app that implements
  one contract: a session that opens a conversation with the advisor, sends the
  learner's messages and returns the advisor's turns, plus a handful of optional
  hooks. CareerBench Runner ships `echo`, a reference advisor that repeats the learner,
  so a fresh checkout runs end to end, and `openrouter`, a plain LLM advisor; a
  real advisor is one app of your own.
  [Targets](concepts/targets.md), [Writing a target interface](architecture/target-contract.md).
- **Runs are comparable.** Every eval run records the judge panel, the content
  hashes and the target it scored, and `GET /api/compare` puts two runs side by
  side per eval, with the n behind every rate. An interface that provisions its
  advisor can pin exactly what was evaluated, so a comparison is reproducible.

## The moving parts

| Part | What it is | Where |
|---|---|---|
| Bench content | Personas, goals and evals, loaded from the content repository. Read-only at runtime; the fixed instrument. | `careerbench_runner/content/` |
| Targets | The interface registry and hooks, the session contract, `Target` rows; the reference `echo` interface | `careerbench_runner/targets/` |
| Conversations | The persona loop, persistence of messages and tool events | `careerbench_runner/conversation/`, `careerbench_runner/jobs/` |
| Evaluation | Judge panel, applicability checks, eval runs and results, synchronous or through the providers' Batch API; evals whose prompts call MCP tools, and judges that return their working as structured output | `careerbench_runner/evals/` |
| Compare | Two eval runs side by side, per eval, with applicability drift flagged | `careerbench_runner/compare/` |
| Surfaces | REST API, the Eval Explorer UI, these docs | `careerbench_runner/api.py`, `careerbench_runner/explorer/`, `careerbench_runner/docs/` |
| Platform | Users, health, metrics, auth, shared model mixins | `careerbench_runner/core/`; settings and configuration in `careerbench_runner/settings/`, `conf.py` |

## Where to go next

- Run it on your laptop: [Running it locally](operations/running-locally.md).
- Understand the shape of the code before changing it: [Code structure](architecture/code-structure.md).
- Add an advisor of your own: [Writing a target interface](architecture/target-contract.md).
- Drive it over HTTP: [REST API](features/api.md).

Every configuration variable is listed in the
[configuration reference](operations/configuration.md), generated from the code.
Provider 429s, and what CareerBench Runner does about them, are in
[Upstream rate limits](operations/rate-limits.md).

!!! note "CareerBench Runner and the advisor"
    CareerBench Runner never opens the advisor's own database. It talks to the advisor the
    way a user would, through whatever the interface implements, so an advisor
    that keeps accounts and chats will record the synthetic ones. Point a target
    at the environment you mean to write into.
