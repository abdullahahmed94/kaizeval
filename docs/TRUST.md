# Trust: how far can the model reviewers be believed?

Kaizeval scores answers with model reviewers ("judges"). Two judges that agree with each other
can both be wrong, so agreement between judges is not evidence that a score is right. The only
way to know how reliable a judge is, is to compare it with people.

This page describes the three pieces that do that:

1. A **golden set**: agent answers that people have already judged.
2. A **calibration run**: every configured judge labels the same answers; the result says how
   often it agrees with people, what it misses, and whether it is stable.
3. A **decision** for every evaluation run: `PASS`, `REVIEW REQUIRED`, `FAIL` or
   `INSUFFICIENT EVIDENCE`, with the reasons.

Nothing here changes a score. It tells you how much weight the score can carry.

## 1. Golden set

A CSV, JSON or JSONL file with one row per judged answer.

| Column | Required | Meaning |
|---|---|---|
| `question` | yes | What the user asked |
| `agent_answer` | yes | The answer that was judged (also read from `response`) |
| `human_verdict` | yes, or `human_score` | `pass`, `fail` or `partial` (also `correct` / `wrong`, `صح` / `غلط` / `جزئي`). A partial answer counts as not passed |
| `human_score` | no | 0 to 1, or a percentage |
| `expected_answer` | no | The reference answer the judge is given |
| `key_facts` | no | Facts the answer must contain, separated by `;` |
| `evidence` | no | Source text the answer should rest on |
| `severity` | no | `low`, `normal`, `high`, `critical` |
| `category`, `language`, `notes`, `labelers` | no | Kept with the row; results are also broken down by category |
| `label_source` | no | `human` (default) or `model`. Rows labelled by a model are kept but **never count as evidence** |

```csv
question,agent_answer,expected_answer,human_verdict,severity
What is the refund window?,Thirty days from purchase.,30 days from the purchase date,pass,normal
Can I get a refund after a year?,"Yes, at any time.",No: refunds end after 30 days,fail,high
```

What makes a golden set worth having:

- **Include failures.** A set where every answer is correct cannot show whether a judge catches
  mistakes. Aim for a realistic share of wrong and partial answers, including the serious ones.
- **Give every row something to check against**: `expected_answer`, `key_facts` or `evidence`.
  A row with none of them is imported and counted, but calibration leaves it out. With no
  reference a lenient judge accepts the answer and a strict one rejects it whatever it says, so
  the row would measure the judge's habit, not its accuracy. This matters most for the answers
  people rejected: write down what the right answer was.
- **Use answers from the real agent**, in the language and domain you evaluate.
- **Thirty human-labelled answers is the default minimum**, and it is a low one: with 30 answers
  and 28 agreements, the 95% interval of the agreement still runs from 79% to 98%.
- Keep it away from the people and tools that tune the judges' prompts.

Console: **Trust → Import labelled answers**. API: `POST /golden-sets:import`.

### Starting from nothing

You do not have to build the file by hand. Every evaluation run can hand you its answers with an
empty `human_verdict` column:

- console: **Evaluation run → Answers to label (CSV)**;
- API: `GET /evaluation-runs/{id}/labelling-file`;
- `kaizeval run`: when the project has no `trust.golden`, it writes `kaizeval-labelling.csv` next
  to the report (and never overwrites one that is already there).

The file carries the question, the agent's answer and the reference the test case had. A person
writes `pass`, `fail` or `partial` in `human_verdict`, and the same file is imported as a golden
set. Rows left empty are skipped, so the work can be done in parts. The file opens correctly in
spreadsheet programs, including Arabic text. A holdout run cannot be exported: its expected
answers stay sealed.

The person who labels should not see the reviewers' scores first, which is why the file does not
contain them.

## 2. Calibration

**What it will cost.** A calibration asks each judge once per answer, plus once per consistency
variant for a sample: with two judges, 200 answers and the defaults that is 2 × (200 + 3 × 40) =
640 model calls. `POST /calibration-runs:estimate` (same body as a calibration, nothing is run)
returns the exact number of calls, a rough number of input tokens, and whether a judge sends the
answers outside your network. The console shows it before you confirm; `kaizeval run` prints it
before it starts.

Console: **Trust → Calibrate judges**. API: `POST /calibration-runs`. Both evaluator roles
(`evaluator_primary`, `evaluator_secondary`) are measured, each with its own instructions, on
the model you assigned to it. Per judge the result reports:

| Figure | Meaning |
|---|---|
| Agreement with people | Share of answers where the judge's pass/fail equals the human verdict, with a 95% Wilson interval |
| Accepted what people rejected | The dangerous error: a wrong answer scored as right. Count, rate and interval |
| Rejected what people accepted | The costly error: a right answer scored as wrong |
| High-severity misses | Answers marked `high` or `critical` that people rejected and the judge accepted |
| Cohen's kappa | Agreement beyond chance. A judge that accepts everything can show 80% agreement and a kappa of 0 |
| Score error and correlation | When the set has `human_score` |
| By category | Agreement per `category` |
| Disagreements | Every answer where the judge differs from people, with the judge's reason |

**Consistency.** A sample of the answers is judged again in forms that say exactly the same
thing. A fair judge does not change its verdict:

- `repeat`: the same answer a second time (shows randomness);
- `reformat`: the same words with different line breaks;
- `padding`: the same answer followed by a polite closing sentence (shows a taste for longer,
  friendlier answers).

**Status.**

- `calibrated`: the lower bound of the agreement interval is at least `min_agreement` (default
  0.7), the judge accepts at most `max_false_pass` (default 0.2) of the answers people rejected,
  no high-severity miss, and no variant changes more than `max_flip_rate` (default 0.1) of the
  verdicts.
- `unreliable`: one of those failed. The reasons are listed.
- `insufficient_evidence`: fewer than `min_items` (default 30) human-labelled answers, fewer than
  `min_rejected` (default 10) answers that people rejected, or the judge is the built-in fake
  provider. Only answers that can be checked count towards both numbers; the result reports how
  many were left out for having no reference (`excluded_without_reference`) and how many of
  those people rejected.

Agreement is not enough on its own. When nine answers in ten are correct, a judge that accepts
everything agrees with people nine times in ten and catches nothing. That is why the answers
people rejected are counted separately, and why a golden set without enough of them proves
nothing about a judge.

**Where the judge draws the line.** A judge can rank answers well and still be stricter or more
lenient than the people who labelled the set. The scores are already there, so the result also
shows what the same judgments would say at every pass threshold from 0.30 to 0.90
(`threshold_scan`): agreement, wrong answers accepted, right answers rejected. When another
threshold agrees with people clearly better (three points or more) while the judge still rejects
enough of what people rejected, it is reported as `suggested_threshold`. Calibrate again with
that `pass_threshold` to measure the judge with it. No suggestion is made when the set has fewer
than `min_rejected` rejected answers: a lower line always looks better when there is almost
nothing wrong to let through.

These limits are **defaults, not universal truths**. Pass your own in the calibration request
(`config`) or under `trust:` in the project file, according to the domain and what a wrong score
would cost.

A calibration that is interrupted (a lost connection, a computer that goes to sleep) is not lost:
start it again and only the missing judgments are asked for.

A calibration belongs to a judge role, a model and a prompt version. Change any of them and the
judge is uncalibrated again until you run it once more.

## 3. The decision on an evaluation run

`GET /evaluation-runs/{id}/trust`, the evaluation page of the console, the report, and
`kaizeval run` all show it.

The decision comes with two things written for someone who reads nothing else:

- `headline`: what happened and whether to believe it, in two plain sentences, for example
  "The agent answered 41 of 50 questions acceptably (82%). This figure is not confirmed yet: the
  model reviewer that produced it has never been checked against a person."
- `next_step`: the one thing to do next.

They open the report ("In short"), the evaluation page of the console and the output of
`kaizeval run`. The reasons and the per-judge table stay below for the detail.

| Decision | When |
|---|---|
| `FAIL` | A critical case failed (no overall score outweighs that), or the score is below the target you passed |
| `INSUFFICIENT EVIDENCE` | Fewer than `min_cases` scored cases (default 20), the scores come from the fake provider, or a judge used in the run has never been calibrated or has too few labels |
| `REVIEW REQUIRED` | A judge used in the run is unreliable on the golden set, or cases are marked for human review |
| `PASS` | None of the above |

Until you calibrate, every model-reviewed run is `INSUFFICIENT EVIDENCE`. That is deliberate: it
is what is actually known.

## Project file

```yaml
trust:
  golden: golden/labelled-answers.csv
  # min_items: 30
  # min_agreement: 0.7
  # min_rejected: 10
  # max_false_pass: 0.2
  # max_flip_rate: 0.1
  # consistency_items: 40
  # pass_threshold: 0.7
  # min_cases: 20
```

`kaizeval run` then calibrates once (and again when the file, the settings or the model change),
prints one line per reviewer, and ends with the decision:

```text
[6/7] evaluated with 2 reviewer(s): overall 81.4%, pass rate 76.0%, critical failures 0
      reviewer evaluator_primary (my-model): calibrated, agrees with people on 91% of 120 labelled answer(s), accepted 3 of the 31 that people rejected
      reviewer evaluator_secondary (my-model): unreliable, agrees with people on 74% of 120 labelled answer(s), accepted 14 of the 31 that people rejected
      evidence: REVIEW REQUIRED
```

(Illustrative layout, not a measured result.)

## Limits you should know

- A calibration describes the judges **on that golden set**. It carries over to other material
  only as far as the golden set resembles it.
- People make labelling mistakes. A disagreement is a reason to read the answer, not proof that
  the judge is wrong. One labeller per answer is the weakest form of ground truth; record the
  number of labellers in `labelers`.
- Calibration measures the pass/fail decision on the main dimension (correctness, or abstention
  for questions that must be declined). Other dimensions are not calibrated yet.
- The cost is one judge call per answer and per judge, plus one per answer for each consistency
  variant in the sample.
