"""Reading back what `usage.py` recorded.

Separate from the recorder because the two have no code in common and very different
callers: the writer runs inside a server, this runs from a CLI on a laptop that may never
have started one, and from `/stats` on a deployment. One aggregation function serves both,
so the two surfaces cannot drift.

Rows are stored raw, one per call, and bucketed here rather than at write time. Bucketing
on the way in would pick the questions for you: calls per session and the latency
distribution of a tool both need the individual rows, and once they are summed into an
hourly counter they are gone.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import time
from pathlib import Path

#: Days reported when nothing is asked for. A week covers a working pattern without
#: pulling three months of rows through Python to answer it.
DEFAULT_DAYS = 7


class NoUsageData(FileNotFoundError):
    """No usage database where one was expected. Carries the path it looked at."""


def _offset_seconds(utc: bool) -> tuple[int, str]:
    """Seconds east of UTC to report in, and a label for it.

    Local by default. A daily count that splits the working day in half is not useful,
    and the host a server runs on is normally in the timezone of the team using it.
    """
    if utc:
        return 0, "UTC"
    local = dt.datetime.now().astimezone()
    off = local.utcoffset() or dt.timedelta(0)
    secs = int(off.total_seconds())
    sign = "+" if secs >= 0 else "-"
    return secs, f"{local.tzname()} (UTC{sign}{abs(secs) // 3600:02d}:{abs(secs) % 3600 // 60:02d})"


def _day(ts: int, offset: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts + offset))


def _percentile(values: list[int], fraction: float) -> int:
    """Nearest-rank on a sorted list. Exact, and the samples are already in memory."""
    if not values:
        return 0
    return values[min(len(values) - 1, int(fraction * (len(values) - 1) + 0.5))]


def summary(path: str, days: int = DEFAULT_DAYS, utc: bool = False) -> dict:
    """Sessions, calls and per-tool behaviour over the last `days` local days."""
    if not Path(path).exists():
        raise NoUsageData(path)
    offset, zone = _offset_seconds(utc)
    # Whole local days, so "7 days" means seven calendar days rather than 168 hours ending
    # at an arbitrary moment, which is what makes two runs an hour apart comparable.
    now = int(time.time())
    today_start = (now + offset) // 86400 * 86400 - offset
    cutoff = today_start - (max(1, days) - 1) * 86400

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select ts, kind, session, tool, ok, ms, client from events where ts >= ? "
            "order by ts", (cutoff,)).fetchall()
    finally:
        conn.close()

    per_day: dict = {}
    tools: dict = {}
    clients: dict = {}
    sessions = calls = errors = 0
    for ts, kind, _session, tool, ok, ms, client in rows:
        bucket = per_day.setdefault(_day(ts, offset),
                                    {"date": "", "sessions": 0, "calls": 0, "errors": 0})
        bucket["date"] = _day(ts, offset)
        if kind == "session":
            sessions += 1
            bucket["sessions"] += 1
            clients[client or "(not given)"] = clients.get(client or "(not given)", 0) + 1
            continue
        calls += 1
        bucket["calls"] += 1
        entry = tools.setdefault(tool or "(unknown)", {"tool": tool or "(unknown)",
                                                       "calls": 0, "errors": 0, "ms": []})
        entry["calls"] += 1
        entry["ms"].append(ms or 0)
        if not ok:
            entry["errors"] += 1
            errors += 1
            bucket["errors"] += 1

    tool_rows = []
    for entry in tools.values():
        samples = sorted(entry["ms"])
        tool_rows.append({"tool": entry["tool"], "calls": entry["calls"],
                          "errors": entry["errors"],
                          "p50_ms": _percentile(samples, 0.50),
                          "p95_ms": _percentile(samples, 0.95)})
    tool_rows.sort(key=lambda r: (-r["calls"], r["tool"]))

    return {
        "database": str(path),
        "window_days": max(1, days),
        "from": _day(cutoff, offset),
        "to": _day(now, offset),
        "timezone": zone,
        "totals": {"sessions": sessions, "calls": calls, "errors": errors,
                   "calls_per_session": round(calls / sessions, 1) if sessions else 0.0},
        "days": [per_day[k] for k in sorted(per_day)],
        "tools": tool_rows,
        "clients": [{"client": c, "sessions": n}
                    for c, n in sorted(clients.items(), key=lambda kv: -kv[1])],
    }


def render(data: dict) -> str:
    """The summary as a page for a terminal."""
    out: list[str] = [
        f"{data['database']}",
        f"{data['window_days']} days, {data['from']} to {data['to']}, "
        f"times in {data['timezone']}",
        "",
    ]
    totals = data["totals"]
    out.append(f"{totals['sessions']} sessions, {totals['calls']} tool calls, "
               f"{totals['calls_per_session']} calls per session, "
               f"{totals['errors']} errors")
    out.append("")

    if data["days"]:
        out += ["day           sessions   calls  errors",
                "----------   ---------  ------  ------"]
        for d in data["days"]:
            out.append(f"{d['date']}   {d['sessions']:9d}  {d['calls']:6d}  {d['errors']:6d}")
        out.append("")

    if data["tools"]:
        width = max(len(t["tool"]) for t in data["tools"])
        out += [f"{'tool'.ljust(width)}     calls  errors     p50     p95",
                f"{'-' * width}    ------  ------  ------  ------"]
        for t in data["tools"]:
            out.append(f"{t['tool'].ljust(width)}    {t['calls']:6d}  {t['errors']:6d}  "
                       f"{t['p50_ms']:4d}ms  {t['p95_ms']:4d}ms")
        out.append("")
        out.append("A tool missing from this table was not called in the window.")
        out.append("")

    if data["clients"]:
        out.append("clients")
        for c in data["clients"]:
            out.append(f"  {c['sessions']:6d}  {c['client']}")
        out.append("")
    return "\n".join(out)
