# Start here

**Pre-release.** This is a pre-release copy of CareerBench, shared in confidence until its
public release on December 7, 2026. The content changes several times a day, so what you
see here may change.

## What CareerBench is

CareerBench is an open benchmark for the quality of AI career advice. It tests an AI career
coaching agent in realistic coaching conversations with simulated learners. Then it grades each
conversation against quality criteria that career coaches and other subject-matter
experts wrote. More than 30 organizations contributed to it, including workforce
development nonprofits, schools, career-services providers, education technology
companies, researchers and AI labs.

## What this Explorer is

The CareerBench Explorer is the web interface of CareerBench Runner, the software that
runs the benchmark. You can use it to browse everything in the bench. With API keys, you
can also run the benchmark against an advisor and look through the results.

If you opened the static copy of the Explorer from a file, only the **Bench content**
pages work. The other pages say what they do and how to open them in the Runner.

## What's in the bench

- **Personas** are simulated learners: who they are and how they write. An AI model
  plays them in each conversation.
- **Goals** are what a learner wants from one conversation, such as writing a cover
  letter or preparing for an interview.
- **Quality criteria** say what good coaching looks like, one behavior each. The code
  and the content repository call them "evals", so you'll see that word in web
  addresses and file names. Each criterion has a judge: an AI model with a grading
  prompt that marks a conversation pass or fail. Many criteria also have an
  applicability check, which first decides whether the criterion applies to the
  conversation at all.

A benchmark run pairs personas with goals, has each pair hold a conversation with the
advisor, and grades every conversation against the quality criteria.

## What you can do here

The main parts of the menu on the left:

| Menu | What you can do |
|---|---|
| **Bench content** | Browse the quality criteria, the dynamic criteria (criteria that judge in steps), personas and goals. Filter them by label, search them, and open any item to read it in full. |
| **Run a benchmark** | Run the benchmark in three steps. Add the advisor you want to test as a **target**. Generate **synthetic data**: conversations between personas and the advisor. Then run **evaluations** to grade those conversations. |
| **Explore results** | Look through each run's results, read the conversations and the judges' reasoning, and compare runs. |
| **Settings** | Load the bench content, and add the API keys that running the benchmark needs. |

## How to start

1. **Load the bench content.** Go to [Settings](/settings/) and click **Load content**.
   Until you do, the Criteria, Personas and Goals pages are empty.
2. **Browse the quality criteria.** Open **Criteria** and read a few criteria in a topic
   you know well. Each criterion's page shows the full grading prompt, the models that act as its judge, and
   how well the judge agrees with expert human graders. Browsing needs no API keys.
3. **Try a small run.** Add an Anthropic API key on **Settings**. On **Targets**, create a
   target with a Claude model and leave the system prompt empty, which gives a neutral
   career-coaching prompt. On **Synthetic data**, generate one conversation: one persona
   and one goal. Then grade it on **Evaluations**. Every run makes paid model calls, and
   the Explorer shows the costs before anything starts.
4. **Test an advisor of your own.** Create a target with the model and system prompt you
   want to test, or connect your own product (see "Writing a target interface" in the
   Runner's documentation). Run the same personas, goals and criteria against two targets
   to compare them.

## How to read the labels

- **Published and proposed.** Published items are part of the bench. Proposed items are
  still in progress, usually because their judge hasn't passed validation yet. They're
  hidden until you turn on **Show proposed**.
- **Judge confidence.** How well a criterion's judge agrees with expert human graders,
  measured with Cohen's kappa (κ). **Strong** is κ of 0.6 or above, **moderate** is 0.4
  up to 0.6, **directional** is below 0.4, and **pending validation** means the judge
  hasn't been tested yet. When a criterion also has an applicability gate, its confidence is
  the lower of the two.
- **Realism.** How convincing a persona is as a real learner. Graders compare a
  persona's conversation with a real learner's and pick the real one. A score of 0.5
  means they can't tell the two apart, which is the goal.
- **Journey stage.** Where the learner is in their career journey during a goal:
  explore, prepare, get the job, or grow on the job.

## Learn more

- **The CareerBench method, who made it, and how scoring will work:** the README of the
  bench content (`careerbench-content/README.md` in your copy of CareerBench).
- **How to install and run the Runner:** the Runner's README
  (`careerbench-runner/README.md`), and the Runner's documentation, which the running
  Runner serves at `/docs/`.
- **The project:** [careerbench.org](https://www.careerbench.org/)
- **Questions and feedback:** hello@careerbench.org
