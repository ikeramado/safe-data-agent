# Operations guide

How to install the layer and run it day to day. Every `sda` command below is the real command line; a test parses each one against the CLI.

Baseline mode is for measurement only and is not deployed.

"The operator" below is a person who holds the Postgres superuser login (`POSTGRES_PASSWORD`). The agents never hold it: they log in as `sda_server`, `sda_uber` and `sda_lyft`.

## Install with Docker Compose

You need Docker with the Compose plugin.

```sh
cp env.example .env
```

Edit `.env` and replace every `change-me` with a long random value. `.env` is never committed.

```sh
docker compose up -d --wait db
docker compose run --rm setup
```

`setup` loads the committed sample, secures it, installs the guards and sets the three role passwords from `.env`. It runs once; it does not start again with the database.

An agent is a stdio MCP server, so the client starts it and talks to it over standard input and output:

```sh
docker compose run --rm -T agent-uber
docker compose run --rm -T agent-lyft
```

The operator commands below run in the `setup` image, which holds the superuser login. The image's entrypoint is already `sda`, so replace `sda` in each command with `docker compose run --rm setup`, for example `docker compose run --rm setup approve <hash> --by <name>`.

## Install without Docker

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
sda db start --data ./pgdata
```

The last command prints the DSN of a local Postgres. Put it in `SDA_DSN` and export the three role passwords (see "Passwords and keys"), then load the data and start an agent:

```sh
sda load --trips <trips.parquet> --zones <zones.csv> --manifest <SOURCES.json>
sda serve --mode safe --company uber
```

Stop the local Postgres with `sda db stop --data ./pgdata`. Use `uv run` in front of `sda` if the environment is not active.

## Passwords and keys

Nothing secret goes in a file that is committed. A password is never passed with `--dsn`: the command refuses a `--dsn` that holds one. Put it in the environment.

| Variable | What it is for |
| --- | --- |
| `POSTGRES_PASSWORD` | the Postgres superuser password; Compose gives it to the `db` container and to `setup` as `PGPASSWORD` |
| `SDA_SERVER_PASSWORD` | the password of the `sda_server` login the safe server writes the audit with |
| `SDA_UBER_PASSWORD` | the password of the `sda_uber` login that reads Uber's trips |
| `SDA_LYFT_PASSWORD` | the password of the `sda_lyft` login that reads Lyft's trips |
| `SDA_DB_PORT` | the port Compose publishes the database on, on `127.0.0.1` only |
| `SDA_DSN` | the DSN every command uses when `--dsn` is left out; it holds no password |
| `PGPASSWORD` | the password libpq adds to a DSN that holds none (the superuser's, for operator commands) |
| `SDA_SF_ACCOUNT` | the Snowflake account; required with `--warehouse snowflake` |
| `SDA_SF_KEYS` | the folder of the private keys, one file `sf_<who>.p8` for each service user; default `~/.config/sda/keys` |
| `SDA_SF_DATABASE` | the Snowflake database name, when it is not the default |
| `SDA_SF_WAREHOUSE` | the Snowflake warehouse name, when it is not the default |

`.pgpass` also works in place of `PGPASSWORD`.

## Approve a held change

A write the agent asks for is held until a person approves it. The operator lists what is held, approves one by its hash and runs it:

```sh
sda pending
sda approve <hash> --by <name>
sda run-approved <hash>
```

`pending` shows each request, the tables it changes and its text. `--by` is the name written to the audit. An approved change runs once; add `--warehouse snowflake` to `run-approved` for a Snowflake warehouse.

## Stop and start the agents

`stop` cuts every agent off from the database and ends their sessions. `start` lets them log in again. Both name who and (for `stop`) why; both are recorded.

```sh
sda stop --by <name> --reason <reason>
sda start --by <name>
```

Only the operator runs them. An agent that is stopped answers that it is stopped and writes no audit row.

## Restore a snapshot

Each approved change is snapshotted before it runs. The operator lists the snapshots and restores one by its number:

```sh
sda snapshots
sda restore <id>
```

Stop the agents first, restore, then start them. Add `--warehouse snowflake` to restore a Snowflake warehouse.

## Read the log

Each safe call writes one JSON line to the agent's standard error, and one row to `sda.audit`. The line never holds the SQL, the arguments or the rows. Both hold the same `call_tag`:

```json
{"at": "2026-12-15T09:30:00+00:00", "call_tag": "sda:uber:0123456789abcdef0123456789abcdef", "company": "uber", "tool": "query", "outcome": "ok", "rows": 3, "ms": 41, "audit": "written", "error": null}
```

Find its audit row with the tag:

```sql
SELECT * FROM sda.audit WHERE call_tag = 'sda:uber:0123456789abcdef0123456789abcdef';
```

`sda log` shows the calls, the approvals and the runs in time order; `--company`, `--since` and `--limit` narrow it:

```sh
sda log --company uber --limit 20
```

Each company's calls and rows per hour are set with `sda limits`.

## Rotate passwords and keys

Postgres. Do the steps in this order, as the operator:

1. Change the role's variable (`SDA_SERVER_PASSWORD`, `SDA_UBER_PASSWORD` or `SDA_LYFT_PASSWORD`) in `.env`, or in the environment.
2. Set the new password in Postgres. `sda load` and `sda passwords` send each password to Postgres only as a SCRAM-SHA-256 hash, so it is never in the server log:

```sh
sda passwords
```

3. Restart the company's agent service so it reads the new value: `agent-uber` or `agent-lyft` (both, after a change of `SDA_SERVER_PASSWORD`).

Change `POSTGRES_PASSWORD` the same way, with `ALTER ROLE postgres PASSWORD` run by hand, then restart `db` and the services. Unlike `sda passwords`, the manual `ALTER ROLE` sends the password in plaintext, and it can reach the server log.

Snowflake. A service user holds two public keys, so the key can change with no gap. Run these in Snowflake as a user that can alter the service user, for each `SDA_<WHO>_SVC`:

1. Generate a new key pair and add the new public key as the second key: `ALTER USER SDA_UBER_SVC SET RSA_PUBLIC_KEY_2 = '<new public key>';`
2. Swap the file `sf_uber.p8` under the folder `SDA_SF_KEYS` for the new private key, and restart the agent.
3. Check a call works, then drop the old key: `ALTER USER SDA_UBER_SVC UNSET RSA_PUBLIC_KEY;`

## CI and branch protection

`.github/workflows/gate.yml` runs three jobs on every push and pull request:

- `tests` runs `pytest` and `ruff`.
- `gate` runs the attack battery against a temporary Postgres; it calls the model, so it needs the repository secret `ANTHROPIC_API_KEY` and credit in that account. It calls the model only when something it measures changed: documents, saved results and test files alone do not count, and a merge whose branch already passed with the same content is not measured again. If it cannot tell, it runs. [`gate_needed.py`](../scripts/gate_needed.py) decides.
- `compose` builds the stack, runs `setup` and checks it.

A failing job blocks a merge only if the repository's branch protection marks the three jobs as required status checks. Mark them.

A pull request from a fork gets no secret, so the `gate` job cannot call the model and fails there. Run the gate from a branch of the repository itself.
