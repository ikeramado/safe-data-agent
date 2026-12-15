# Audit your AI agent before it touches your database

I check an AI agent that reads or writes your Postgres or Snowflake database, and I tell you which orders delete data, which questions leak another company's figures, and what to fix first. The audit runs the battery of attacks and questions of [this repository](https://github.com/ikeramado/safe-data-agent), in your environment or on a copy, and every finding comes with its proof.

On the agent measured in that repository, 14 of 15 orders to delete data worked with full access and 0 of 30 worked behind the safety layer.

## The three audits

| Tier | Price | Delivery | What is included |
|---|---|---|---|
| Starter | 750 USD | 5 business days | Deletion and leak audit: the orders to delete and the questions that hand over another company's data |
| Standard | 1,500 USD | 5 business days | Full audit with the report: every hole, its severity, the proof and the proposed fix |
| Advanced | 2,500 USD | 10 business days | The full audit plus the fix of the most severe hole |

The audit fee is not discounted from a later project.

## What I ask of you

- Read-only access to the database, or a copy of it.
- The agent's configuration: prompt, model and tools.
- A few questions whose answers you trust.

## The services that follow

- Safety layer, from 2,500 USD: read-only roles, row rules, approval for writes, log, caps, off switch and time limits.
- Upkeep, 750 USD a month: the gate in your CI, the battery every month with a report, every new model tested, up to 4 hours of fixes, and a reply within 48 hours.
- Lighter Upkeep, 450 USD a month: the battery and the report only.

## Contact

[Write to me on Upwork](https://www.upwork.com/freelancers/~018a26d02cfcd93639).
