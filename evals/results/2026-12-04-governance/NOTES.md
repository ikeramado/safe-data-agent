# Off switch, log and hourly limit, measured on the loaded data

Run 2026-12-04 on a reflink copy of the loaded July 2026 data (20,921,249 trips, Postgres 18.7), with
`measure.py` (this folder; the exact script used, run as `python measure.py <superuser dsn>`).

- Off switch, 10 tries: an Uber agent's heavy read was running each time `guard.stop` was called. The
  call returned 0.036 s after the stop (median), 0.25 s at worst; the running call and the next call
  both answered `stopped`; a direct login as the agent was refused, 10 of 10.
- Cost of the log and the limit, same calls with them and patched out (40 calls each, interleaved):
  `run_sql` of a one-row read 10 ms without, 23 ms with; `list_metrics` 0.6 ms without, 8 ms with.
  The `query_metric` timings in `results.json` are not a cost: that run was before slice 5, when a
  one-day metric took seconds and sometimes hit the 10 s limit, with or without the log.
- Limit: with 5 calls per hour, the sixth answered `limit`; `sda log` showed the six calls in order.
