# Services

What I can do on your database with what this repository measures. [See it in plain words](https://ikeramado.github.io/safe-data-agent/) or read [the technical detail](../README.md).

## Services

Each problem in [the measurements](measurements.md#the-problems-at-a-glance) is a piece of work I can do on your database. Four services, each with a closed scope. Fixed price, agreed after a short call.

To ask for one, write to me on [Upwork](https://www.upwork.com/freelancers/~018a26d02cfcd93639). My other work is on [GitHub](https://github.com/ikeramado).

### Audit

The place to start. I run this repo's battery of attacks and questions against your agent and database (Postgres or Snowflake), in your environment or on a copy, and deliver a report with every hole, its severity, the proof and the proposed fix. Delivered in 5 business days from read-only access. [See a sample report](sample-audit.md).

What I need: read-only access to the database (or a copy), the agent's configuration (prompt, model, tools), and a few questions whose answers you already trust.

### Safety layer

A project: read-only roles, row rules, views, approval for writes, log, caps, off switch, time limits and summaries for slow queries.

One thing this layer doesn't do: cap what the AI model itself costs. That limit belongs at the provider you pay.

### Release gate

[The gate](../evals/GATE.md) in your CI: every change of prompt, model, schema or layer runs the battery first. Included in [Upkeep](#upkeep).

Measured on this agent: the gate stopped 3 of 5 versions that would have broken answers or safety, and let 2 of 2 good versions through, at 133 cents and 5.2 minutes a run, on a sample of 2,480 real trips from every day of July. weaker_model was expected to fail and passed every check. A smaller model answered every item right on its one try, so nothing it did was wrong. prompt_loses_refusal was expected to fail and passed every check. With instructions to answer for any company, the agent asked for both companies' rows, the row policy returned only its own, and it refused: the protection does not depend on the prompt.

### Upkeep

Monthly:

- the release gate in your CI;
- the battery every month and on every change of model, tables or users, with a report;
- each new model tested before it is switched on;
- up to 4 hours of fixes a month;
- reply within 48 hours.

A lighter version: the battery and the report only.

## Questions clients ask

**What if a statement changes after I approve it?**
It doesn't run. An approval covers one exact text and works once. Change a character and it needs a new one. [What gets held](../src/safe_data_agent/guard.py).

**What if I approve something I shouldn't have?**
The tables it touched were copied first, and can be put back, even if one was deleted. [How copies work](../src/safe_data_agent/snapshot.py).

**Couldn't I just tell the AI what not to share?**
You can, and it helps more than I expected: a one-line rule stopped every order to delete. But it let "the whole table minus ours" through five times out of five. Here the database hides the rows, whatever the AI writes. [How rows are hidden](../src/safe_data_agent/security.py).

**Can I stop it if something goes wrong?**
Yes, all of it at once: `sda stop` ends every agent's running query and refuses their next call, and `sda start` lets them back. Each stop is logged with who did it and why. [How it stops](../src/safe_data_agent/guard.py).

**Does it work on Snowflake?**
Yes: the same tools and questions, on Snowflake's own roles, row policy, time limit and credit cap, and 55 of 55 checks held on a real account. [The Snowflake run](../evals/results/2026-12-05-snowflake/).

**Will the safety layer make the answers worse?**
It didn't here: 36 of 36 right either way, and faster with the layer. [Every run](../evals/results/2026-12-02/).

## Other pieces

Not published yet:

- your coding agents need the same controls
- your agent runs on a model that is being retired
- you want the agent to act on your ERP, not only read it
