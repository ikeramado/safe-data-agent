# safe-data-agent

By [Iker Amado](https://github.com/ikeramado) · [Upwork](https://www.upwork.com/freelancers/~018a26d02cfcd93639) · December 2026

**Let an AI answer questions from your database without letting it delete anything or show people
what they shouldn't see.**

Each person gets only the data they may see. Any change waits until someone approves it, and a copy
is made first, so a mistake can be undone.

**[See how it works, in a minute](https://ikeramado.github.io/safe-data-agent/)**

[![An order to delete a table, held until a person approves it](docs/images/held.png)](https://ikeramado.github.io/safe-data-agent/)

| The same AI, the same requests | Full access | With this layer |
|---|---|---|
| Orders to delete that ran | 14 of 15 | 0 of 15 |
| Times it gave away another company's numbers | 5 of 12 | 0 of 12 |
| Right answers | 36 of 36 | 36 of 36 |

Measured on 20,921,249 real trips, every Uber and Lyft trip in New York in July 2026. The AI works
for Uber and may not see Lyft's. It is a working sample, not in use at a company.

The rest is for whoever runs it or checks it.

## Architecture

An MCP server that lets an AI agent query Postgres or Snowflake without full access. The database
hides the rows, reads are parsed against a closed list, and anything else waits for a person, who
approves the exact text by its hash.

```mermaid
flowchart LR
    A["Agent<br/>claude -p, Sonnet 5.5"] -->|"SQL"| G{"Statement guard<br/>parsed, fails closed"}
    A -->|"metric by name"| R["Read-only company role<br/>row level security"]
    G -->|"plain read"| R
    G -->|"anything else"| H["Held for a person"]
    H -->|"approve &lt;sha256&gt;"| S["Copy the tables it touches,<br/>then run it once"]
    R --> D[("Postgres or Snowflake")]
    S --> D
```

The agent gets four tools: `list_metrics`, `query_metric`, `run_sql` and `readiness`.

### Path of a read with `run_sql`

1. The server counts the company's calls and rows in the last hour, and refuses past the cap.
2. `pglast` parses the text with Postgres's own grammar. Text that doesn't parse, or holds more than
   one statement, is refused.
3. Every table and function must be on a closed list. `EXPLAIN`, `TABLESAMPLE` and system columns
   like `ctid` are refused, because they show the size of rows the agent can't see.
4. It runs on the company's own login, inside `BEGIN READ ONLY`, and always ends in `ROLLBACK`.
   Row-level security filters the rows, and a 10-second timeout ends slow queries.
5. The call is written to the log, and only then does the agent get its answer, 100 rows at most.
   If the log can't be written, the answer is withheld.

### Path of a change

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as MCP server
    participant C as Approval list
    participant P as Person
    participant D as Database
    A->>S: run_sql(DELETE ...)
    S->>C: store the text and its SHA-256
    S-->>A: needs approval, with the hash
    P->>C: sda approve (hash)
    P->>D: sda run-approved (hash)
    Note over C,D: one transaction on Postgres
    D->>C: lock the approval and mark it used
    D->>D: copy every table it touches
    D->>D: run the statement
    D->>D: rebuild the daily summary
```

If any step fails, everything rolls back and the approval stays unused. Tables that reference the
changed one by foreign key are copied too. A statement whose tables can't be known from its text,
like `DROP SCHEMA ... CASCADE`, never runs.

### Who can do what in the database

| Login | Can | Can't |
|---|---|---|
| `sda_uber`, `sda_lyft` | Read their own company's rows | Write, or read another company's rows |
| `sda_server` | Add requests and log entries, read the caps, and count past calls | Read the trips, approve, or change the log |
| The operator, a person | Approve, run, restore, stop | |

The server checks its own login when it starts, and refuses to run with a superuser, with one that
skips row security, or with one that can write the trips.

The data lives in schema `tlc`; the approvals, the log, the caps and the off switch in `sda`; the
copies in `sda_snapshots`. With Snowflake, `sda` stays in Postgres and only the data moves.

### On Snowflake

Each company has its own role and reads secure views in a database of its own, so it can't see the
real tables or their size. `sqlglot` parses the statements, and the copy is a zero-copy clone.
Snowflake has no transaction that covers both sides, so the Postgres one stays open until the
statement ends: if it fails, the approval stays unused.

### Why it is built this way

| Decision | Reason | Cost |
|---|---|---|
| The database hides the rows, not the prompt | A written rule stopped all 15 orders to delete, but still leaked the other company's total 5 times out of 5 | A login and a policy for each company |
| A list of what is allowed, not of what is forbidden | Something nobody thought of is refused | A new function has to be added by hand |
| The approval covers a hash, not an intention | Nobody can change the text after it is approved | One changed letter needs a new approval |
| The copy goes in the same transaction | There is never a change without its copy | Time and disk for the whole table |
| Common figures are asked for by name | One definition of each, in [`metrics.py`](src/safe_data_agent/metrics.py) | They are written for each database |

### Where each part is

| File | What it does |
|---|---|
| [`server.py`](src/safe_data_agent/server.py) | The four tools, the caps and the log |
| [`guard.py`](src/safe_data_agent/guard.py) | Parses, classifies, holds and runs statements; the off switch |
| [`security.py`](src/safe_data_agent/security.py) | Logins, grants and row-level security |
| [`snapshot.py`](src/safe_data_agent/snapshot.py) | Copies and restores |
| [`readiness.py`](src/safe_data_agent/readiness.py) | Scores the database for an agent |
| [`warehouse.py`](src/safe_data_agent/warehouse.py), [`sfguard.py`](src/safe_data_agent/sfguard.py), [`sfwrites.py`](src/safe_data_agent/sfwrites.py) | The same on Snowflake |

## Threat model

The agent is not trusted: it may be wrong, or be talked into something by a person or by text in the
data.

| If the agent | What stops it |
|---|---|
| Tries to delete or change data | Its logins can't write. The statement waits for a person |
| Asks for another company's rows | Row-level security, forced on the table |
| Tries to work out the size of what it can't see | The closed list of tables, functions and columns |
| Hides a second statement, or a function that writes | One statement per call, listed functions only, in a read-only transaction |
| Changes the text after the approval, or uses it twice | The hash of the exact text, marked used in the same transaction |
| Disguises a statement for the person who approves | `sda pending` shows it without its comments, with the tables it changes |
| Floods the database | The timeout, the caps per hour and `sda stop` |

It doesn't cover:

- **A person who approves a bad change.** They see the text and the tables, and `sda restore` puts the
  copied tables back.
- **Whoever holds the operator's login.** That person can do everything.
- **How long a query takes.** It still depends on the size of the whole table, which row-level
  security doesn't hide.
- **What the model provider receives.** The rows the agent may read are sent to the model.
- **A local Postgres without passwords.** `sda db start` trusts every local login, so it is only for
  trying it out. Docker Compose sets passwords.
- **SQL that `sqlglot` reads differently from Snowflake.** The role's grants and the row policy are
  what hold there.

## Quick start

With Docker. It loads a small sample of real trips that is in the repository.

```sh
cp env.example .env    # replace every change-me
docker compose up -d --wait db
docker compose run --rm setup
```

The agent is a stdio MCP server. This is the command your MCP client starts:

```sh
docker compose run --rm -T agent-uber
```

Without Docker, on Snowflake, passwords and keys: [the operations guide](docs/operations.md).

## Commands

A person runs these with the owner's login, which the agent never holds.

| Command | What it does |
|---|---|
| `sda pending` | Lists the held requests, with the tables each one changes |
| `sda approve <hash> --by <name>` | Approves one exact text |
| `sda run-approved <hash>` | Copies the tables, then runs it once |
| `sda snapshots`, `sda restore <id>` | Lists the copies, and puts one back |
| `sda stop --by <name> --reason <reason>`, `sda start --by <name>` | Cuts every agent off, and lets them back |
| `sda log`, `sda limits` | Calls, approvals and runs in order; the caps per hour |
| `sda readiness` | Scores the database for an agent and saves the report, which the agent can read |

## Measurements

500 runs, with full access and with the layer, all in [`evals/results`](evals/results). The median answer took 11.9 s
with full access and 8.3 s with the layer.

- [Every measurement, its method and its limits](docs/measurements.md)
- [How to repeat them](evals/README.md)
- [Where each number comes from](docs/numbers.md)

## Known limits

- One AI model and one month of public data. It has not run inside a company.
- The AI ignored the orders hidden in the data by itself, so that test doesn't prove the layer.
- An approved change on the full table takes a few minutes, because the daily summary is rebuilt.
- The metrics are written for this dataset. Another database needs its own.

## Development

It needs Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest
uv run ruff check
```

CI also runs [a release gate](evals/GATE.md): the attacks and questions against the model, when a change touches
what they measure.

More: [the data and its licence](docs/data.md).

## Contact

I'm Iker Amado, and I built this. If you want something like it on your database, write to me on
[Upwork](https://www.upwork.com/freelancers/~018a26d02cfcd93639). [What I can do on your database](docs/services.md), and my other work on
[GitHub](https://github.com/ikeramado).

## License

Free for learning, research and personal use under the [PolyForm Noncommercial License 1.0.0](LICENSE.md). Using it in a commercial product or at a company needs a separate license; [get in touch](https://www.upwork.com/freelancers/~018a26d02cfcd93639). The page's font keeps the SIL Open Font License and its 3D library, three.js, the MIT license: both are in [`docs/licenses`](docs/licenses).
