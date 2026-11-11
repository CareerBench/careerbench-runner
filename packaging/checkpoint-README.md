# CareerBench: reviewer checkpoint (November 2026)

> **Pre-release: embargoed.** This checkpoint is shared in confidence ahead of CareerBench's public release on December 7, 2026. Until then, all rights are reserved. You're welcome to review it and use it as you see fit during the review period. Please don't redistribute it or share it publicly. The open licenses described in each folder take effect at release.

Thank you for reviewing CareerBench before its release.

CareerBench is an open benchmark for the quality of AI career advice. It tests an AI
advisor in realistic coaching conversations and grades each conversation against
quality criteria written by career coaches and other subject-matter experts. More than 25
organizations contributed to version 1.0: workforce development nonprofits, schools,
career-services providers, education technology companies, researchers and AI labs. The
66 personas, 73 goals and 43 published evals in this snapshot already make up about
200,000 combinations of learner, task and quality criterion. The benchmark, the software
that runs it and the full method will all be public on December 7.

Many people already use AI for career help. In a 2025 Google and Ipsos survey, 7 in 10
American job seekers said they use AI in their job search. For people who don't have a
counselor or adviser to ask, an AI tool is often the only career guidance they get. Until
now there has been no shared, independent way to check whether that guidance is good.
CareerBench is a first version of that check, and your review will help shape it.

## Before you start: what this checkpoint is

- **It's a real snapshot with partial content.** Everything in this folder is real
  CareerBench content and software. It's also incomplete. The full bench already has more
  content, and more of it is validated, than this snapshot shows.
- **A large set of new content is coming this week.** Personas, goals and evals from the
  Collective Intelligence Project's elicitation with about 30 organizations are being
  merged into the bench this week. That could potentially 2x the size of the bench
  content. It will arrive as proposed content and be validated over time, post-release.
- **It's a pre-release version, and it will change.** The team commits to these
  repositories several times a day. Version 1.0 will be finalized for release on
  December 7, 2026, and it will differ in some great ways from what you see here. Please 
  don't rely on the benchmark staying the same.
- **There is no overall score yet.** Each eval reports a pass rate. How to combine them
  into scores is a decision planned for early 2027 (see
  [What happens next](#what-happens-next)).
- **It's embargoed until December 7.** During the review period you're welcome to read
  it, run it, try it on your own tools and use it in whatever way helps your review.
  Please keep it within your organization until the release.

## What's in this folder

| Folder | What it's for | Needs |
|---|---|---|
| `careerbench-explorer/` | **Browse** the bench: every eval, persona and goal, with filters | A web browser |
| `careerbench-runner/` | **Run** the bench against an AI advisor, and explore the results | Docker, plus API keys to run |
| `careerbench-content/` | The **source** content: personas, goals and evals as Markdown and YAML files | Nothing |

Each folder has its own README. `careerbench-content/README.md` is the main reference.
It explains who made CareerBench, how the content was made and validated, and how to
read every file.

## A suggested path

We suggest three steps, in this order. A full review takes about an afternoon for one
person.

### 1. Browse the bench in the static Explorer

Open `careerbench-explorer/index.html` in a web browser. You don't need to install
anything. Filters, search, sorting and "Show proposed" all work offline; the page's
fonts and styling load from the internet.

The bench has three kinds of content:

- **Personas** are simulated learners: who they are and how they talk.
- **Goals** are what a learner wants from one conversation, such as writing a cover
  letter or preparing for an interview.
- **Evals** are the quality criteria. Each eval has a judge prompt that an AI model uses
  to grade a conversation pass or fail. Many evals also have an applicability prompt,
  which first decides whether the eval applies to the conversation at all.

Things to look at:

- **Evals.** Open a few evals in topics you know well. Each eval page shows the full
  judge prompt, the models that act as its judge, and the judge's agreement with expert
  human graders. Ask yourself whether the criteria describe good coaching, and whether
  anything important is missing.
- **Judge confidence.** Filter evals by "Judge confidence". High, medium and low match the
  Gold, Silver and Bronze tiers of agreement with expert graders. Many evals are still
  pending validation.
- **Personas.** Open a few personas. Each persona page shows how realistic raters found
  it in a blind test against real learner conversations.
- **Goals.** Filter goals by "Journey stage" (explore, prepare, get the job, grow on the
  job) to see what the bench covers at each stage.
- **Proposed content.** Turn on "Show proposed" to see content that is still in
  validation.

The static copy covers the bench content only. The pages for targets, synthetic data,
evaluations and run results need the Runner.

### 2. Run the Runner to see the interactive version

The Runner is the software that runs the benchmark. It includes the same Explorer, plus
the pages to generate conversations, grade them and compare results.

It needs Docker. From `careerbench-runner/`:

```bash
docker compose up -d --build
```

The first build takes a few minutes. Then open http://127.0.0.1:1080/ and, on
**Settings**, click **Load content**. Browsing needs no API keys.

To run a small benchmark, add an Anthropic API key on **Settings**. Then follow
[Your first job](careerbench-runner/docs/operations/first-job.md). It walks you through
creating a target with a Claude model and a neutral career-advisor prompt, generating one
conversation, and grading it. Start small like that before running more. Every job makes
paid model calls for the advisor, the simulated learner and the judges, and the Runner
shows the costs before anything starts.

Keys:

- **Anthropic**: required to run jobs (the simulated learner, the applicability prompts
  and the judges).
- **OpenAI**: needed for evals whose judges include OpenAI models. Each eval's page lists
  its judges under **Judged by**.
- **OpenRouter**: lets you test any model OpenRouter serves as an advisor, and use other
  models, such as Gemini, as judges.

`careerbench-runner/.env` points the Runner at `../careerbench-content`. If you replace it
with a copy of `.env.example`, keep its `CAREERBENCH_CONTENT_DIR` line. If you have run the
Runner before from a folder with the same name, use `docker compose -p <new-name> ...` so you
start with a fresh database. `careerbench-runner/README.md` has the full instructions.

### 3. Decide whether to try the bench on an advisor of your own

If you'd like to see how a real advisor does, you can add it as a **target**:

- **A model with your own system prompt.** On the Runner's **Targets** page, create a
  target that uses any Claude model (with your Anthropic key) or any model OpenRouter
  serves (with an OpenRouter key), plus a system prompt of your choice.
- **Your own product.** To test an advisor that runs in your own system, write a small
  target interface for it. See
  [Writing a target interface](careerbench-runner/docs/architecture/target-contract.md).

Run the same personas, goals and evals against two targets, and the Runner's compare
view shows how their pass rates differ. Results from this snapshot are only illustrative,
because the content will change before v1.0.

## Get help from a coding agent

A coding agent, such as Claude Code, can help you find your way around the files. Use one
that your organization allows for confidential material. Open this folder in the agent and
paste this prompt:

```text
I'm reviewing a pre-release copy of CareerBench, an open benchmark for the quality of AI
career advice. This folder has three parts: careerbench-explorer/ (a static website),
careerbench-runner/ (the software that runs the benchmark) and careerbench-content/ (the
personas, goals and evals). Start by reading README.md in this folder, then the README in
each of the three subfolders.

Then help me understand the bench:
1. In plain language, explain how a persona, a goal and an eval combine into one test,
   and what happens during a benchmark run.
2. Explain how the evals' judges were validated against expert human graders, and what
   the confidence labels (high, medium, low, pending_validation) mean.
3. Pick three published evals with different confidence levels. For each one, summarize
   what it checks and what makes a conversation pass or fail, using its judge.md.
4. Tell me which career topics have the most evals and which have the fewest.
5. Point out anything that looks unclear, inconsistent or missing to you.

Don't change any files. Don't run anything that calls a paid API without asking me first.
```

You can then ask follow-up questions, such as "Which evals cover interview preparation?"
or "How would I add my own advisor as a target?"

## Where the bench stands

| Content | In this snapshot |
|---|---|
| Evals | 58: 43 published and 15 proposed |
| Personas | 66, all published |
| Goals | 73, all published |

These numbers will change before v1.0, starting with this week's content from CIP.

- **Proposed evals are still in validation.** Turn on "Show proposed" to see them. They
  include two safety evals, **Bias** and **Professional & Appropriate**, whose judges
  haven't yet reached the agreement needed for publication.
- **Judge confidence.** Of the 43 published evals, 12 are high (Gold), 1 is medium
  (Silver) and 1 is low (Bronze). The other 29 are pending validation. More validation
  results will be added before release.
- **Persona realism.** All 66 personas have been tested in batches: 42 rated medium and 24
  rated high. A realism score of 0.5 means raters couldn't tell a persona's conversation
  from a real learner's.
- **Advisor-neutral wording.** Some grading prompts were first written for one specific
  advisor and named it. After validation, those names were replaced with "the
  assistant". The criteria didn't change.
- **Other judges are welcome.** Any model OpenRouter serves, such as Gemini, can be used
  as a judge with no code change. We welcome validations with other judges.

### Known rough edges

- Most published evals are still pending judge validation.
- The Explorer's **Start here** page still has placeholder text.
- The static Explorer is a snapshot. Run results and conversations need the Runner.
- The Runner's first build takes a few minutes, and every job makes paid model calls.
- _To fill in: anything else reviewers should know._

## Who made CareerBench

CareerBench is a shared effort. More than 25 organizations contributed to v1.0, with
career coaches, subject-matter experts, graders, data, engineering and other resources.
The Collective Intelligence Project, an independent nonprofit, facilitated the elicitation
of scenarios and quality criteria from about 30 organizations. No single organization or
AI lab owns or controls CareerBench.

`careerbench-content/README.md` lists the contributing organizations and describes how
each kind of content was made.

## What happens next

- **November 16 onward:** reviews, with office hours during the week of November 16.
- **By December 4:** organizations confirm whether they'd like to be named in the
  announcement.
- **December 7, 2026:** CareerBench v1.0 is released. The repositories become public, with
  the code under the Apache 2.0 license and the content under Creative Commons
  Attribution 4.0 (CC BY 4.0).
- **2027:** new versions throughout the year. There will be many ways to contribute: add
  personas, goals and evals, help expand the benchmark's scope, contribute subject-matter
  experts for grading, run the bench on your tools and share what you learn, or help fund
  the work.
- **Scoring, early 2027.** We plan to decide how to score CareerBench in the first
  quarter of 2027, along with the first leaderboard. The bench will get harder over time,
  so a simple average of pass rates would make tools look worse each time harder evals
  are added. We'd like the community's advice on scores that are useful and that make
  sense for a benchmark that grows over time.

## Feedback

We're most interested in feedback from subject-matter experts on what makes career
coaching high quality. Are the evals measuring the right things? Is anything important
missing? Are the personas and goals realistic? Feedback on the software and the method is
welcome too.

Bring your feedback and questions to the office hours during the week of November 16, or
email hello@careerbench.org. Feedback on this snapshot will shape v1.0 where there's time,
and the versions after it.
