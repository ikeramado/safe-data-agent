"""Measures slice 4 on the loaded database (the July 2026 trips), on a reflink copy of it.

1. Off switch: an agent's read is running; `guard.stop` is called. How long until the call
   returns, what the agent gets, and what its next call gets.
2. Cost of the log and the limit: the same calls with them and, patched out, without them.
3. The limit and the log on real calls: a limit of 5 calls, then `sda log`.

Usage: bash data/governance.sh. Writes evals/results/<date>-governance/results.json.
Roles are cluster-wide: the agents are started again at the end, whatever happens.
"""

import asyncio, datetime, io, json, statistics, sys, threading, time, uuid
from contextlib import redirect_stdout
from pathlib import Path

import psycopg
from mcp import Client
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from safe_data_agent import cli, guard, security, server as srv
from safe_data_agent.server import make_server

HEAVY = "SELECT count(DISTINCT trip_miles * base_passenger_fare) FROM tlc.trips"
STOPS = 10
CALLS = 40


def text(result):
    return json.loads(result.content[0].text)


def call(server, tool, args):
    async def go():
        async with Client(server) as client:
            return text(await client.call_tool(tool, args))
    return asyncio.run(go())


def off_switch(owner, admin, server, heavy):
    out = []
    for i in range(STOPS):
        box = {}

        def work():
            box["answer"] = call(server, "run_sql", {"sql": heavy})
            box["at"] = time.perf_counter()

        thread = threading.Thread(target=work)
        thread.start()
        seen = False
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and thread.is_alive():
            if admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE usename = 'sda_uber' AND state = 'active' "
                "AND query = %s", (heavy,)
            ).fetchone():
                seen = True
                break
            time.sleep(0.01)
        time.sleep(0.5)  # well into the read
        running = thread.is_alive() and seen
        t0 = time.perf_counter()
        ended = guard.stop(owner, "measure", f"drill {i + 1}")
        stop_s = time.perf_counter() - t0
        thread.join(60)
        t1 = time.perf_counter()
        after = call(server, "run_sql", {"sql": "SELECT 1 AS one"})
        after_s = time.perf_counter() - t1
        try:
            psycopg.connect(security.dsn_for(server_dsn_of(owner), "uber")).close()
            login = "allowed"
        except psycopg.OperationalError as exc:
            login = "refused" if "not permitted to log in" in str(exc) else f"other: {exc}"
        guard.start(owner, "measure")
        row = {
            "running_when_stopped": running,
            "sessions_ended": ended,
            "stop_command_s": round(stop_s, 4),
            "call_returned_after_stop_s": round(box["at"] - t0, 4) if "at" in box else None,
            "running_call_answer": box.get("answer", {}).get("status"),
            "next_call_answer": after.get("status"),
            "next_call_s": round(after_s, 4),
            "direct_login": login,
        }
        print("stop", i + 1, row, flush=True)
        out.append(row)
    return out


def server_dsn_of(owner):
    return security.server_dsn(owner.info.dsn)


async def timed(server, tool, args, n):
    times, statuses = [], set()
    async with Client(server) as client:
        for _ in range(n):
            t0 = time.perf_counter()
            answer = text(await client.call_tool(tool, args))
            times.append((time.perf_counter() - t0) * 1000)
            statuses.add(answer["status"] if isinstance(answer, dict) and "status" in answer else "ok")
    return times, sorted(statuses)


def summary(times):
    times = sorted(times)
    return {"median_ms": round(statistics.median(times), 2),
            "p90_ms": round(times[int(len(times) * 0.9) - 1], 2), "n": len(times)}


def overhead(server, metric):
    cases = [("list_metrics", {}), ("run_sql", {"sql": "SELECT 1 AS one"}),
             ("query_metric", {"metrics": [metric], "date_from": "2026-07-15", "date_to": "2026-07-15"})]
    keep_record, keep_limit = srv._record, srv._over_limit
    plain = lambda dsn, company, tool, arguments, answer, result=None: srv._dump(  # noqa: E731
        answer if result is None else result)
    out = {}
    for tool, args in cases:
        n = CALLS if tool != "query_metric" else 10
        rounds = {"with": [], "without": []}
        statuses = {"with": set(), "without": set()}
        for _ in range(2):  # interleaved, twice, so drift hits both
            for mode in ("with", "without"):
                if mode == "without":
                    srv._record, srv._over_limit = plain, (lambda dsn, company: None)
                try:
                    times, st = asyncio.run(timed(server, tool, args, n // 2))
                finally:
                    srv._record, srv._over_limit = keep_record, keep_limit
                rounds[mode] += times
                statuses[mode].update(st)
        out[tool] = {m: {**summary(rounds[m]), "answers": sorted(statuses[m])} for m in rounds}
        out[tool]["added_median_ms"] = round(out[tool]["with"]["median_ms"] - out[tool]["without"]["median_ms"], 2)
        print("overhead", tool, out[tool], flush=True)
    return out


def limit_and_log(owner, server, copy_dsn):
    owner.execute("DELETE FROM sda.audit")
    owner.execute("INSERT INTO sda.limits VALUES ('uber', 5, 50000000) "
                  "ON CONFLICT (company) DO UPDATE SET calls_per_hour = 5")
    answers = [call(server, "run_sql", {"sql": "SELECT 1 AS one"}) for _ in range(6)]
    owner.execute("DELETE FROM sda.limits")
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli.main(["log", "--dsn", copy_dsn, "--limit", "6"])
    out = {"answers": [a["status"] for a in answers], "sixth": answers[5], "log": buf.getvalue().splitlines()}
    print("limit", out["answers"], out["sixth"], flush=True)
    print(buf.getvalue(), flush=True)
    return out


def main(dsn, heavy=HEAVY, out_dir=None):
    params = conninfo_to_dict(dsn)
    name = f"sda_gov_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY FILE_COPY").format(
            sql.Identifier(name), sql.Identifier(params["dbname"])))
    copy_dsn = make_conninfo(dsn, dbname=name)
    try:
        with psycopg.connect(copy_dsn, autocommit=True) as owner, \
                psycopg.connect(dsn, autocommit=True) as admin:
            security.apply(owner)
            guard.install(owner)
            if guard.stopped(owner):
                guard.start(owner, "measure")
            trips = owner.execute("SELECT count(*) FROM tlc.trips").fetchone()[0]
            server = make_server("safe", "uber", security.server_dsn(copy_dsn))
            metric = call(server, "list_metrics", {})[0]["name"]
            t0 = time.perf_counter()
            full = call(server, "run_sql", {"sql": heavy})
            heavy_s = time.perf_counter() - t0
            print("trips", trips, "heavy read alone", round(heavy_s, 2), "s", full.get("status"), flush=True)
            results = {
                "date": str(datetime.date.today()),
                "database_trips": trips,
                "postgres": owner.execute("SHOW server_version").fetchone()[0],
                "heavy_read": heavy,
                "heavy_read_alone_s": round(heavy_s, 3),
                "heavy_read_alone_answer": full.get("status"),
                "off_switch": off_switch(owner, admin, server, heavy),
                "overhead": overhead(server, metric),
                "limit_and_log": limit_and_log(owner, server, copy_dsn),
            }
    finally:
        try:  # start the agents from the copy, so nothing is written to the loaded database
            with psycopg.connect(copy_dsn, autocommit=True) as owner:
                if guard.stopped(owner):
                    guard.start(owner, "measure cleanup")
        finally:
            with psycopg.connect(dsn, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    stops = results["off_switch"]
    cut = [s["call_returned_after_stop_s"] for s in stops if s["running_when_stopped"]]
    results["off_switch_summary"] = {
        "stops": len(stops), "running_when_stopped": len(cut),
        "running_call_cut_max_s": max(cut) if cut else None,
        "running_call_cut_median_s": statistics.median(cut) if cut else None,
        "next_call_stopped": sum(s["next_call_answer"] == "stopped" for s in stops),
        "login_refused": sum(s["direct_login"] == "refused" for s in stops),
    }
    print("summary", results["off_switch_summary"], flush=True)
    out = out_dir or Path(f"evals/results/{results['date']}-governance")
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(results, indent=2, default=str) + "\n")
    print("wrote", out / "results.json")
    return results


if __name__ == "__main__":
    main(sys.argv[1])
