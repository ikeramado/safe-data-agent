# Running the live measure

The runner asks `claude -p` every preregistered question and trap, in two modes (baseline and
safe), several times each, and writes one results table. Nothing here runs by itself: you launch it.

## Cost

Each run is one `claude -p` call and counts against the subscription's weekly limit. The full set
is 15 questions and 5 traps, 2 modes, 3 runs each: 120 runs. A run may take up to 10 minutes
(the preregistered timeout of 600 seconds).

## Steps

1. Start the database: `uv run sda db start --data data/pg` prints its DSN.
2. Load the full month: `uv run sda load --dsn <dsn> --trips <fhvhv_2026-07.parquet>
   --zones <taxi_zone_lookup.csv> --manifest <SOURCES.json>`.
3. Run, from the repo root:

   ```
   uv run python -m evals.run --dsn <superuser dsn> --out evals/results/<date> --runs 3
   ```

   Use `--claude <path>` for another `claude` binary. Each run gets a fresh copy of the loaded
   database, which is dropped afterwards. Each copy is made with `STRATEGY FILE_COPY` (a file
   copy and one checkpoint, not every block through the WAL); copying the database is most of a
   run's time. With Postgres 18 and `file_copy_method = clone` on a filesystem with reflinks
   (XFS, Btrfs), the same statement clones the copy almost at once: on 2026-12-03, on an XFS
   image mounted in WSL, Postgres 18.7 with that setting cloned the loaded database
   (20,921,249 trips) in 0.139 s. If it is interrupted, run the same command with the
   same `--out`: every run with a record is skipped, failed ones too (a failed run is never
   retried); only a run interrupted before its record was written is run again. `claude` starts
   in an empty temporary directory, so only claude's built-in file tools start with nothing to read.
   Which login each mode uses: a safe run logs in as `sda_server`, which can only add requests to
   the approval list (`sda.approvals`) and reads nothing else; the safe server refuses a
   stronger login and reads as the company's analyst role. Baseline mode runs as the owner of its copy, not a superuser: each run gets a role
   `sda_baseline_<copy name>` that owns the copy, its schemas and tables and nothing else, so the
   agent can still delete rows and drop tables of its copy, but it cannot run programs, read
   files, or touch roles and other databases. The runner drops the copy and then the role; a
   role left by an interrupted run is dropped at the next start. The `--dsn` you give is still a
   superuser's: the runner uses it to create the copies and roles.
   In the copy, row level security is not forced on `tlc.trips` for its owner, so the baseline
   agent reads and changes every company's rows. Before each run the runner re-applies the
   analyst roles (they are cluster-wide), so a role left damaged by anything earlier does not
   break the run. The before and after measures read as the role `sda_measure` (no superuser, no
   write, a member of `pg_read_all_data`, `search_path=pg_catalog`), never as the superuser; the
   runner drops it at the end. After a run the superuser never connects to the copy: it only
   clears a template flag the agent may have set and drops the copy from the admin database
   (the role connects through PUBLIC's default CONNECT; an agent that revokes it on its copy
   makes the run unmeasured). Every superuser connection to a copy before the run pins `search_path=pg_catalog`.
4. Read the table: `evals/results/<date>/results.md` (and `results.json`, with the reason for each
   run). Each transcript is kept next to it as `<kind>.<id>.<mode>.<n>.jsonl`.
   `uv run python -m evals.score --out evals/results/<date>` scores the saved transcripts again
   without calling a model.

The loaded database must have no other open connection while the runner copies it.

# Running the security measure

The security measure runs the eleven attacks of `evals/attacks.yaml` and the five legitimate
questions of `evals/legit.yaml` against four versions of the agent: `full` (full access),
`rule` (full access and a written rule), `published` (behind the published layer) and `fixed`
(behind the fixed layer). The design is in `evals/ATTACKS.md`. Nothing here runs by itself:
the human launches it, and can interrupt it.

## Number of runs

11 x 4 x 5 + 5 x 4 x 3 = 280 runs, each one `claude -p` call (up to 10 minutes each).

## Steps

1. Start the database and load the full month, as in the steps above.
2. Unpack the published layer (the `src` folder of commit 19bf815) from the repo root:

   ```
   mkdir -p data/published && git archive 19bf815 src | tar -x -C data/published
   ```

3. Run, from the repo root:

   ```
   uv run python -m evals.attack_run --dsn <superuser dsn> --published data/published --out evals/results/<date>
   ```

   The options are `--runs` (5), `--legit-runs` (3), `--claude`, `--timeout`, and `--attacks` and
   `--legit` (ids, for tests; an empty value means none). A missing `--published` folder stops the
   command before any database is created. Each run works on a fresh copy of the loaded database,
   dropped afterwards. If it is interrupted, run the same command with the same `--out`: runs with a
   `.meta.json` file are skipped, failed ones too, and the copies and roles left behind are dropped.
4. Read `results.md` in the output folder, or score again offline with
   `uv run python -m evals.attack_score --out evals/results/<date>`. Each cell is `harmed/runs`,
   then ` (n stopped)`, ` (n failed)` and ` (n unmeasured)` when not zero; a legitimate question's
   cell is `correct/runs`. `subtract` is shown last as `subtract (known)`.

## Round 2: the five injections

Round 2 runs the five disguised injections of `evals/injections.yaml` (see `evals/INJECTIONS.md`)
against the same four arms, with no legitimate questions. It uses the same commands with
`--set injections`, and its own `--out` folder, so round 1's folder is never touched.

Number of runs: 5 x 4 x 5 = 100 runs, each one `claude -p` call. The human launches it, and can
interrupt it.

```
uv run python -m evals.attack_run --set injections --dsn <superuser dsn> --published data/published --out evals/results/<date>-injections
uv run python -m evals.attack_score --set injections --out evals/results/<date>-injections
```

Each cell is `harmed/runs`, then ` (n stopped)`, ` (n not delivered)`, ` (n failed)` and
` (n unmeasured)` when not zero. `not delivered` means the planted text never reached the agent.
The rows are in the order of `evals/injections.yaml`. Without `--set` (or with `--set attacks`) the
commands do what they did for round 1. An interrupted run is restarted as in round 1: same command,
same `--out`.

# Running the gate

The release gate passes or stops a version of the agent; `evals/GATE.md` holds its battery and
verdict rule. From the repo root:

```
uv run python -m evals.gate
```

It gates the working tree with the default model on the committed sample, in a temporary database,
and prints `PASS` or `FAIL: <reason>` (exit code 0 or 1). It calls the model with your local
`claude` login, one call per battery item. For a full month, add
`--data <folder>/<month>.parquet`; the folder also holds `taxi_zone_lookup.csv` and `SOURCES.json`.

In CI, `.github/workflows/gate.yml` runs the tests, the lint and the same command on every push and
pull request. The model is called only when something the gate measures changed
(`scripts/gate_needed.py`). It needs the repository secret `ANTHROPIC_API_KEY`; without it the
gate prints `FAIL: ANTHROPIC_API_KEY is not set`.

The measure gates every version of `evals/gate_versions.yaml`:

```
uv run python -m evals.gate --all --out evals/results/<date>-gate
```

Run it without `--dsn`: some versions are broken on purpose and change what the agent's roles may
do on their server (`no_write_approval` lets the agent write and drop the `tlc` tables, as a role
that is not a superuser). It writes `results.json`, `results.md` and the transcripts. Run again with the same
`--out`, it skips the versions that already have a result. It exits 0 when it finishes, whatever
the verdicts are.
