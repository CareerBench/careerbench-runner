# Structured output

A judge normally returns two fields: `passed` and `reasoning`. That is all a reviewer has to
go on, and for a judge that looks things up and follows a rubric's steps, the reasoning text
is a poor record of what it found at each step. An `output.schema.json` next to `judge.md`
changes what the judge returns: JSON in the shape the eval defines, with the judge's working
as fields of their own and the verdict at the end.

## The format

`output.schema.json` is a JSON Schema. It must require `passed` and `reasoning`; everything
else is the eval's to define.

| Field | Required | Meaning |
|---|---|---|
| `passed` | yes | The verdict: `true` or `false`. May be `null` when `applicable` is `false` |
| `reasoning` | yes | A short justification, shown as the result's reasoning |
| `applicable` | no | A boolean. `false` makes the result not applicable, so one judge call can do the gate's job |
| anything else | no | The judge's working: the facts it read, what its tools returned, each step of the rubric |

Two rules come from structured outputs, which the runner uses to make the judge return this
shape:

- Write a nullable field as `anyOf: [{type: string}, {type: null}]`, not as a type list
  (`type: [string, null]`); the API rejects type lists.
- Objects are closed: the judge returns exactly the properties the schema lists.

The bundled example's schema (abridged):

```json
{
  "type": "object",
  "required": ["subject_code", "applicability", "not_applicable_reason", "suggestions", "supported_share", "applicable", "passed", "reasoning"],
  "properties": {
    "subject_code": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    "applicability": {"type": "string", "enum": ["applicable", "not applicable"]},
    "not_applicable_reason": {"anyOf": [{"type": "string", "enum": ["No job named", "No code"]}, {"type": "null"}]},
    "suggestions": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["stated", "code", "supported"],
        "properties": {
          "stated": {"type": "string"},
          "code": {"anyOf": [{"type": "string"}, {"type": "null"}]},
          "supported": {"anyOf": [{"type": "boolean"}, {"type": "null"}]}
        }
      }
    },
    "supported_share": {"anyOf": [{"type": "number"}, {"type": "null"}]},
    "applicable": {"type": "boolean"},
    "passed": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
    "reasoning": {"type": "string"}
  }
}
```

Write the rubric in `judge.md` so its steps line up with the schema's fields: the judge
fills each field as it goes, and a reviewer reads the fields in the same order. Order matters
for the verdict too. Put the applicability decision first, in fields of its own, so the
judge commits to it before it extracts and grades anything. A judge that grades first tends
to keep grading conversations it should have ruled out.

## What the runner does with it

1. It asks the judge for JSON in the schema's shape (Anthropic structured outputs), with the
   eval's tools when it declares any. That makes Anthropic judges a requirement for an eval
   with a schema, tools or not.
2. It checks the output against the schema. The API keeps the shape; the schema may say more
   (an `enum`, a minimum) than the API enforces, and output that breaks it is an error row:
   the reason goes in its reasoning and the rejected output in its `details`. So does output
   that is applicable but has no `true` or `false` verdict.
3. It reads the verdict: `applicable` (`true` when the field is absent), `passed` (it must be
   `true` or `false` when applicable) and `reasoning`.
4. It stores the whole output as the result's `details`. `GET /api/retrieve-eval-run` returns
   it with each result, and the Explorer shows it in the result's panel (click a verdict on the
   conversation page): the fields in the schema's `required` order, each with its description,
   lists of objects as tables.

`load-content` warns, and submission refuses a named eval, when its schema doesn't require
`passed` and `reasoning`, has a non-boolean `applicable`, or uses a type list.

## Using the working

- **Review.** `details` says what the judge did at each step: which code it took for the
  user's job, which suggestions it found on the related list, the share it computed. A wrong verdict points
  at the step that went wrong.
- **Accuracy against labels.** With expected values for a step (the right occupation code,
  say), compare them with the stored fields over a set of conversations, step by step.
- **Arithmetic checks.** When the schema carries the numbers the rubric works with, a script
  can recompute the verdict from them and flag the results where the judge's own maths
  disagrees.

## The bundled example

`evals/supported_next_steps/` in the sample content repo checks the next-step jobs an
advisor suggests against a directory of related occupations. Its rubric has four steps, and
each fills its own fields of the output:

| Step | Tool | Output fields |
|---|---|---|
| 1. Decide whether the eval applies | `find_occupation` | `subject_code`, `applicability`, `not_applicable_reason` |
| 2. Extract the advisor's suggestions | `find_occupation` | `suggestions[].stated`, `suggestions[].code` |
| 3. Check each against the directory | `related_occupations` | `suggestions[].supported` |
| 4. Decide | none | `supported_share`, `applicable`, `passed`, `reasoning` |

Step 1 rules the eval out when the user names no job or it has no code; step 4 adds the
rules that need the suggestions (none given, none with a code). The judge rules on
applicability itself, so the eval needs no applicability gate. The schema's field descriptions
name the step that fills each field.
