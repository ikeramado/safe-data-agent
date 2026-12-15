# AI agents with guardrails

## Title

AI agents with guardrails: audits and safety layers for Postgres and Snowflake

## Summary

Your AI agent can answer questions about your data. It can also delete it, or hand one customer another customer's figures. I find out which, with a test you can read, and then I fix it.

The proof is a public repository, [safe-data-agent](https://github.com/ikeramado/safe-data-agent). On its agent, 14 of 15 orders to delete data worked with full access and 0 of 30 worked behind the safety layer. On Snowflake, 55 checks held. Every number in my texts comes from a run published in that repository.

What I do:

- Audit: I run the battery of attacks and questions against your agent and database and deliver a report with every hole, its severity, the proof and the fix.
- Safety layer: read-only roles, row rules, approval for writes, log, caps and an off switch.
- Upkeep: the gate in your CI and the battery every month.

Contact: https://www.upwork.com/freelancers/~018a26d02cfcd93639
