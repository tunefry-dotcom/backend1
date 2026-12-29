"""One-time repair: payouts marked paid while the pre-75c22c2 code was live.

That code never added a paid amount to artist_balances.total_withdrawn, so the
next recompute_balance() (e.g. a royalty upload) hands the paid money back as
available. The fix was committed 2026-12-08 but only deployed 2026-12-16 17:59
IST, after that day's payouts had been marked paid.

Touches artist_balances only, one row per allow-listed artist:
  total_withdrawn   += the missing paid amount
  available_balance  = max(0, total_earned - new total_withdrawn)

Every artist is pinned to the state diagnosed on 2026-12-29 and skipped if it
has moved, so re-running is a no-op. Deliberately left out until the owner
confirms what was sent: ayubhussain1st@gmail.com, roshanekkacreation@gmail.com
(recorded payout exceeds the balance they had left).

Dry-run by default; --live writes after backing up every row to
backup_repair_paid_withdrawals_<ts>.csv. Run from the backend1 directory.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal as D

TOL = D("0.01")

# email -> (total_withdrawn before the repair, paid amount missing from it)
EXPECTED: dict[str, tuple[D, D]] = {
    "iamtenk9@gmail.com": (D("15907.36"), D("2521.73")),
    "anuragchurasiya29@gmail.com": (D("0"), D("2559.02")),
    "luckyben199@gmail.com": (D("7036.74"), D("3656.32")),
    "manishareal1801@gmail.com": (D("8040.16"), D("2142.54")),
    "muhzorrofficial@gmail.com": (D("0"), D("2767.39")),
    "shavanchauhan34@gmail.com": (D("0"), D("2123.62")),
    "theoutlaw566@gmail.com": (D("3000.00"), D("1500.90")),
    "trilochansingh480@icloud.com": (D("7201.64"), D("6160.26")),
    "varunkhinder05@gmail.com": (D("1802.70"), D("2149.95")),
}


def _env() -> dict[str, str]:
    env: dict[str, str] = {}
    with open(".env", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = _env()
BASE = ENV["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
KEY = ENV["SUPABASE_SERVICE_ROLE_KEY"]


def _req(method: str, table: str, params: dict, body: dict | None = None) -> list[dict]:
    req = urllib.request.Request(
        BASE + table + "?" + urllib.parse.urlencode(params),
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"apikey": KEY, "Authorization": "Bearer " + KEY,
                 "Content-Type": "application/json", "Prefer": "return=representation"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        # Decimal, not float: the old value is reused verbatim as a write filter.
        return json.loads(r.read() or b"[]", parse_float=D, parse_int=D)


def plan_for(email: str) -> dict | None:
    want_withdrawn, want_paid = EXPECTED[email]
    rows = _req("GET", "artist_balances", {"select": "*", "user_email": f"eq.{email}"})
    if len(rows) != 1:
        print(f"SKIP {email}: {len(rows)} balance rows")
        return None
    row = rows[0]
    earned, withdrawn = row["total_earned"], row["total_withdrawn"]
    if abs(withdrawn - want_withdrawn) > TOL:
        print(f"SKIP {email}: withdrawn is {withdrawn:.2f}, expected {want_withdrawn} (already repaired?)")
        return None

    reqs = _req("GET", "withdrawal_requests", {"select": "amount,status", "user_email": f"eq.{email}"})
    if any(r["status"] == "pending" for r in reqs):
        print(f"SKIP {email}: has a pending request - needs a manual look")
        return None
    paid = [r["amount"] for r in reqs if r["status"] == "paid" and abs(r["amount"] - want_paid) <= TOL]
    if len(paid) != 1:
        print(f"SKIP {email}: {len(paid)} paid requests of {want_paid}")
        return None

    new_withdrawn = withdrawn + paid[0]
    if new_withdrawn > earned + TOL:
        print(f"SKIP {email}: withdrawn {new_withdrawn:.2f} would exceed earned {earned:.2f}")
        return None
    available = max(D(0), earned - new_withdrawn)
    print(f"{email:32} earned {earned:>9.2f} | withdrawn {withdrawn:>9.2f} -> {new_withdrawn:>9.2f}"
          f" | available {row['available_balance']:>8.2f} -> {available:>8.2f}")
    return {"email": email, "row": row, "withdrawn": new_withdrawn, "available": available}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="write (default: dry run)")
    live = ap.parse_args().live

    plans = [p for p in map(plan_for, EXPECTED) if p]
    print(f"\n{len(plans)} of {len(EXPECTED)} artists to repair")
    if not live or not plans:
        print("Nothing written.")
        return 0

    ts = datetime.now(timezone.utc)
    backup = f"backup_repair_paid_withdrawals_{ts:%Y%m%d_%H%M%S}.csv"
    with open(backup, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["email", "artist_balances_json"])
        w.writerows([p["email"], json.dumps(p["row"], default=str)] for p in plans)
    print(f"Backup: {backup}")

    failed = 0
    for p in plans:
        # Filtering on both old values makes this a compare-and-swap against admin actions.
        done = _req("PATCH", "artist_balances", {
            "user_email": f"eq.{p['email']}",
            "total_withdrawn": f"eq.{p['row']['total_withdrawn']}",
            "total_earned": f"eq.{p['row']['total_earned']}",
        }, {
            "total_withdrawn": str(p["withdrawn"]),
            "available_balance": str(p["available"]),
            "last_updated": ts.isoformat(),
        })
        ok = len(done) == 1
        failed += not ok
        print(("OK   " if ok else "NOT WRITTEN (row changed meanwhile) ") + p["email"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
