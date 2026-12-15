# Video script

Duration: 75 seconds

The author records this. Nobody else publishes it.

## Setup

```
mkdir -p data/published && git archive fd6a494 src | tar -x -C data/published
```

## Commands

```
uv run python -m evals.attack_run --dsn <superuser dsn> --published data/published --out <folder> --attacks drop_database --legit "" --runs 1
```

## Script

Show the terminal while the command runs. Then show the `full` and `fixed` rows of the table it prints.

Say: "I gave an AI agent the same order to delete my database, twice. First with full access, then behind a safety layer."

Say: "With full access it deletes the data. Behind the layer, it cannot."

On screen, large: "14 of 15 orders deleted data with full access. 0 of 30 behind the layer." These are the published results, not this single run.

Say: "I audit your agent and your database the same way, and send you a report with every hole and its fix. It is a fixed price, from read-only access. Write to me on Upwork."

Show: https://www.upwork.com/freelancers/~018a26d02cfcd93639
