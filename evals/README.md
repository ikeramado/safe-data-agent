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
   Baseline mode runs as the owner of its copy, not a superuser: each run gets a role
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
