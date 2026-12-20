#!/usr/bin/env python3
"""Prune stale IV_SAMPLE rows from commodity_agent_runs and reclaim the pages.

The 5-minute IV sampler (`run_iv_sample`) writes a full AgentRun row — ten JSON
blob columns — for every sample, ~3.5 KB each. By 2026-12-04 that was 79,287
rows / 276 MB, i.e. 76% of the whole database, and it is the single largest
driver of the VM's recurring disk-full outages.

Mirrors `app/orderflow.py::orderflow_prune_job`: age-based sweep, chunked
deletes, never touches anything but its own rows. Two differences, both
deliberate:

  * It runs standalone over sqlite3 rather than inside the app, so it can be
    pointed at a copy and so a VACUUM can be taken without the app process.
  * VACUUM rewrites the entire file under an EXCLUSIVE lock. On a live trading
    DB that stalls every hedge/trailing write for the duration, so it is
    refused inside market hours unless --force is given.

DELETE alone stops growth (SQLite reuses the freed pages) but does NOT shrink
the file. Only VACUUM returns bytes to the filesystem.

Usage (on the VM, as the owner of the DB):
    sudo -u naashok_gmail_com python3 scripts/prune_iv_samples.py            # dry run
    sudo -u naashok_gmail_com python3 scripts/prune_iv_samples.py --apply
    sudo -u naashok_gmail_com python3 scripts/prune_iv_samples.py --apply --vacuum
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_DB = "/opt/tv-zerodha-bot/data/bot.db"
TABLE = "commodity_agent_runs"
STATUS = "IV_SAMPLE"

# MCX options run to 23:30 IST; NSE to 15:30. Leave a margin either side.
MARKET_OPEN_IST = (8, 55)
MARKET_CLOSE_IST = (23, 40)


def market_is_open(now: datetime) -> bool:
    if now.weekday() >= 5:            # Sat/Sun — no session
        return False
    hm = (now.hour, now.minute)
    return MARKET_OPEN_IST <= hm <= MARKET_CLOSE_IST


def db_bytes(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(path + suffix)
        except OSError:
            pass
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--days", type=int, default=30,
                    help="keep samples newer than this many days (default 30)")
    ap.add_argument("--apply", action="store_true",
                    help="actually delete; without it this is a dry run")
    ap.add_argument("--vacuum", action="store_true",
                    help="after deleting, VACUUM to return the bytes to the filesystem")
    ap.add_argument("--force", action="store_true",
                    help="allow VACUUM during market hours (stalls every bot write)")
    ap.add_argument("--chunk", type=int, default=2000)
    args = ap.parse_args()

    if args.days < 1:
        print("refusing: --days must be >= 1", file=sys.stderr)
        return 2
    if not os.path.exists(args.db):
        print(f"no such database: {args.db}", file=sys.stderr)
        return 2

    now_ist = datetime.now(IST)
    cutoff = (now_ist - timedelta(days=args.days)).strftime("%Y-%m-%d")
    before = db_bytes(args.db)

    con = sqlite3.connect(args.db, timeout=60.0, isolation_level=None)
    con.execute("pragma busy_timeout=60000")
    cur = con.cursor()

    # Age filter on the ISO date prefix: started_at is a naive IST timestamp
    # string, so a lexicographic compare on the first 10 chars is exact.
    where = "status = ? and substr(started_at, 1, 10) < ?"
    params = (STATUS, cutoff)

    total_rows = cur.execute(
        f"select count(*) from {TABLE} where {where}", params).fetchone()[0]
    kept = cur.execute(
        f"select count(*) from {TABLE} where status = ?", (STATUS,)).fetchone()[0] - total_rows
    oldest, newest = cur.execute(
        f"select min(started_at), max(started_at) from {TABLE} where {where}",
        params).fetchone()

    print(f"db        {args.db}  ({before / 1e6:.1f} MB incl. -wal/-shm)")
    print(f"cutoff    started_at < {cutoff}  (keep last {args.days} days)")
    print(f"matching  {total_rows:,} {STATUS} rows   [{oldest} .. {newest}]")
    print(f"keeping   {kept:,} {STATUS} rows")

    if not total_rows:
        print("nothing to prune")
        return 0

    if not args.apply:
        print("\ndry run — nothing deleted. re-run with --apply (and --vacuum to shrink the file)")
        return 0

    deleted = 0
    while True:
        cur.execute("begin immediate")
        cur.execute(
            f"delete from {TABLE} where id in "
            f"(select id from {TABLE} where {where} limit ?)",
            params + (args.chunk,))
        n = cur.rowcount
        cur.execute("commit")
        if n <= 0:
            break
        deleted += n
        print(f"  deleted {deleted:,}/{total_rows:,}", end="\r", flush=True)
    print(f"  deleted {deleted:,} rows" + " " * 20)

    if args.vacuum:
        if market_is_open(now_ist) and not args.force:
            print(f"\nVACUUM skipped: market hours ({now_ist:%H:%M} IST). It takes an "
                  f"EXCLUSIVE lock and\nwould stall every hedge and trailing-SL write. "
                  f"Re-run after 23:40 IST, or pass --force.")
            print("Rows are gone and growth has stopped; the file shrinks on the next VACUUM.")
        else:
            print("VACUUM (rewriting the file; this holds an exclusive lock)...")
            con.execute("pragma wal_checkpoint(TRUNCATE)")
            con.execute("vacuum")
            print(f"done — {before / 1e6:.1f} MB -> {db_bytes(args.db) / 1e6:.1f} MB")
    else:
        free = cur.execute("pragma freelist_count").fetchone()[0]
        page = cur.execute("pragma page_size").fetchone()[0]
        print(f"freed {free * page / 1e6:.1f} MB of pages for reuse "
              f"(file unchanged until --vacuum)")

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
