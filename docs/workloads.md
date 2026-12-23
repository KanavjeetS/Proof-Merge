# Write a workload

A workload tells ProofMerge which requests to send, what a correct answer looks like and what to count. It is a directory
that you keep outside the change under review, so a pull request cannot loosen its own test.

```text
workloads/orders/
├── workload.json   requests, expected answers, metrics, scripted model replies
└── fixture.sql     schema and synthetic rows, loaded fresh before every measurement
```

[The reference workload](../evals/workloads/reference-api/workload.json) uses every feature below. Check your own with
`proofmerge workload DIR`.

## Smallest useful example

```json
{
  "schema": 1,
  "key": "orders",
  "version": 1,
  "app": "app.main:app",
  "database": "postgresql",
  "fixture": "fixture.sql",
  "warmup": "/healthz",
  "cases": [
    {
      "key": "orders-20",
      "request": {"method": "GET", "path": "/orders?limit=20"},
      "expect": {"status": 200, "json": {"orders": []}},
      "metrics": ["sql.select.count"],
      "input_size": 20
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `app` | The ASGI application, as `package.module:attribute` |
| `database` | `postgresql`, `sqlite` or `none`. The application connects through `DATABASE_URL` |
| `warmup` | A path requested until it answers. Work done here is not counted |
| `expect` | The exact status and JSON body. This is the oracle, so a faster wrong answer still fails |
| `metrics` | `sql.select.count` and `inference.attempt.count`. Correctness is always checked |
| `input_size` | The size of the input, so that growth is visible across cases |
| `holdout` | Marks a control case. The report uses it to test a proposed cause on input it was not tuned on |
| `env` | Settings for the application. Names must start with `APP_` |

Cover several sizes, an empty result and a second page. One size cannot tell a constant extra query from one per row.

## Model calls

The guest has no internet. ProofMerge serves an OpenAI-compatible endpoint at `OPENAI_BASE_URL`, counts every attempt and
answers from your script. A request that matches no script fails visibly.

```json
"model_fixtures": [
  {
    "key": "classify",
    "request": {"model": "my-model", "messages": [{"role": "user", "content": "Synthetic ticket"}]},
    "replies": [
      {"outcome": "rate_limited"},
      {"outcome": "success", "content": "billing", "usage": {"input_tokens": 120, "output_tokens": 5}}
    ]
  }
]
```

`outcome` is `success`, `rate_limited`, `server_error` or `timeout`. An attempt beyond the script counts as missing
evidence, unless `repeat_last` is true. Usage and `pricing` give simulated costs, and no provider is ever called.

## Interventions

A finding starts with a suspected cause. An intervention tests it: ProofMerge reruns the head with exactly one `APP_`
setting changed, next to an identical run that changes nothing. If the extra work disappears only in the first, on held-out
cases too, the cause becomes `supported`.

```json
"interventions": [{"key": "one-attempt", "kind": "retry_limit", "env": {"APP_CLASSIFY_ATTEMPTS": "1"}}]
```

## What a revision needs

- A `requirements.lock` or `requirements.txt` at its root that pins every package with `==`, using only the versions in
  [the runner image](../services/runner/image/requirements.lock). Nothing is installed during a run.
- Python 3.11, FastAPI, and synchronous SQLAlchemy or psycopg.
- No symbolic links or submodules.

Anything else is reported as unsupported, which is inconclusive and never a pass.

## What is counted

- Plain queries, server-side cursors, `COPY ... TO`, and queries inside database functions each count as reads. Foreign
  key checks do not, and neither do subqueries inside an `INSERT`, `UPDATE` or `DELETE`. A statement of an unknown kind,
  such as `EXPLAIN` or `CREATE TABLE AS`, makes the count missing.
- A read counts even when its transaction is rolled back or its connection is dropped. A connection left inside a
  transaction makes the count missing.
- Work that continues after the response, such as a background task, belongs to the request that started it, as long as
  it never pauses for more than a second.

SQLite runs inside the application, which could tamper with its own counter. A SQLite workload therefore needs
`"accept_in_process_telemetry": true` before its counts can decide anything.
