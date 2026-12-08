"""One-time repair for the 2026-12 double-payout bug.

Bug: PATCH /admin/withdrawals/{id} status=paid never added the amount to
artist_balances.total_withdrawn, so the next recompute_balance() put the paid
money back into available_balance and these artists requested it AGAIN. Their
current pending request = total_earned - total_withdrawn exactly, i.e. it
includes the already-paid amount.

Per allow-listed email this script:
  1. Verifies state is still exactly as diagnosed (pending == earned - withdrawn,
     paid row still paid, pending row still pending) — else SKIPS.
  2. total_withdrawn += paid amount.
  3. pending request amount := max(0, total_earned - new total_withdrawn).
  4. available_balance stays 0 (the pending request reserves everything).

Dry-run by default; --live writes, after backing up every touched row to
backup_repair_paid_withdrawals_<ts>.csv. --report-latent prints (no writes)
other artists with paid requests whose amounts may also be missing from
total_withdrawn — for manual admin review, never auto-fixed.

Uses plain PostgREST HTTP (stdlib only) with SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY
from .env. Run from the backend1 directory.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D

# email -> (paid request id, inflated pending request id)
AFFECTED: dict[str, tuple[str, str]] = {
    "iamtenk9@gmail.com": ("dcbf1105-0e5d-495d-9b4a-182fc33cdb08",
                           "56503236-7b26-4f7b-9185-24ddd8913788"),
    "luckyben199@gmail.com": ("a48ed74b-f7fe-46cf-8039-fb28051bf3a2",
                              "f5f4f0f1-f350-4eb7-ac65-c67005eb1fa8"),
    "workwithluckythe0ne@gmail.com": (None, None),  # resolved at runtime (single paid + single pending)
    "manishareal1801@gmail.com": (None, None),
}
TOL = D("0.01")

# Inflated pending amounts as diagnosed. After repair, pending == earned -
# withdrawn holds AGAIN (by design), so that check alone can't detect an
# already-repaired row — re-running --live would subtract the paid amount
# twice. Pinning the exact pre-repair amount makes the script a no-op on rerun.
# APPLIED LIVE 2026-12-08 07:09 UTC — do not re-run.
EXPECTED_PENDING: dict[str, D] = {
    "iamtenk9@gmail.com": D("9571.67"),
    "luckyben199@gmail.com": D("7893.45"),
    "workwithluckythe0ne@gmail.com": D("3413.39"),
    "manishareal1801@gmail.com": D("7682.71"),
}


def _env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in open(".env", encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = _env()
BASE = ENV["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
KEY = ENV["SUPABASE_SERVICE_ROLE_KEY"]


def _req(method: str, table: str, params: dict, body: dict | None = None):
    url = BASE + table + "?" + urllib.parse.urlencode(params, safe="*,.()%:")
    headers = {"apikey": KEY, "Authorization": "Bearer " + KEY,
               "Content-Type": "application/json", "Prefer": "return=representation"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"[]")


def get(table, params):
    return _req("GET", table, params)


def patch(table, params, body):
    rows = _req("PATCH", table, params, body)
    if len(rows) != 1:
        raise RuntimeError(f"PATCH {table} {params} affected {len(rows)} rows, expected 1")
    return rows[0]


def plan_for(email: str) -> dict | None:
    bal = get("artist_balances", {"select": "*", "user_email": f"eq.{email}"})
    if len(bal) != 1:
        print(f"  SKIP {email}: {len(bal)} artist_balances rows"); return None
    bal = bal[0]
    reqs = get("withdrawal_requests", {"select": "id,amount,status,requested_at,processed_at",
                                       "user_email": f"eq.{email}"})
    paid = [r for r in reqs if r["status"] == "paid"]
    pend = [r for r in reqs if r["status"] == "pending"]
    paid_id, pend_id = AFFECTED[email]
    if paid_id is None:
        if len(paid) != 1 or len(pend) != 1:
            print(f"  SKIP {email}: expected 1 paid + 1 pending, got {len(paid)}+{len(pend)}"); return None
        paid_row, pend_row = paid[0], pend[0]
    else:
        paid_row = next((r for r in paid if r["id"] == paid_id), None)
        pend_row = next((r for r in pend if r["id"] == pend_id), None)
        if not paid_row or not pend_row or len(pend) != 1:
            print(f"  SKIP {email}: expected paid/pending rows not in expected state"); return None

    earned = D(str(bal["total_earned"])); withdrawn = D(str(bal["total_withdrawn"]))
    paid_amt = D(str(paid_row["amount"])); pend_amt = D(str(pend_row["amount"]))
    if abs(pend_amt - EXPECTED_PENDING[email]) > TOL:
        print(f"  SKIP {email}: pending {pend_amt:.2f} != pre-repair {EXPECTED_PENDING[email]} (already repaired?)")
        return None
    if abs(pend_amt - (earned - withdrawn)) > TOL:
        print(f"  SKIP {email}: pending {pend_amt} != earned-withdrawn {earned - withdrawn} (state drifted / already repaired?)")
        return None
    new_withdrawn = withdrawn + paid_amt
    new_pending = max(D(0), earned - new_withdrawn)
    return {"email": email, "bal": bal, "paid_row": paid_row, "pend_row": pend_row,
            "earned": earned, "withdrawn": withdrawn, "paid_amt": paid_amt,
            "pend_amt": pend_amt, "new_withdrawn": new_withdrawn, "new_pending": new_pending}


def report_latent() -> None:
    reqs = get("withdrawal_requests", {"select": "user_email,amount,status", "limit": "10000"})
    by = defaultdict(list)
    for r in reqs:
        by[r["user_email"]].append(r)
    print("\nLATENT (paid requests, not in the repair allow-list) — review manually:")
    for email, rs in sorted(by.items()):
        if email in AFFECTED:
            continue
        paid = sum(D(str(r["amount"])) for r in rs if r["status"] == "paid")
        if not paid:
            continue
        pend = sum(D(str(r["amount"])) for r in rs if r["status"] == "pending")
        b = (get("artist_balances", {"select": "*", "user_email": f"eq.{email}"}) or [{}])[0]
        te = D(str(b.get("total_earned") or 0)); tw = D(str(b.get("total_withdrawn") or 0))
        print(f"  {email:40} earned={te:.2f} withdrawn={tw:.2f} paid={paid:.2f} pending={pend:.2f} "
              f"| avail after next recompute={max(D(0), te - tw - pend):.2f} "
              f"| if paid were counted={max(D(0), te - tw - paid - pend):.2f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--report-latent", action="store_true")
    args = ap.parse_args()

    plans = []
    for email in AFFECTED:
        p = plan_for(email)
        if p:
            plans.append(p)
            print(f"  {email:32} earned={p['earned']:.2f} withdrawn {p['withdrawn']:.2f} -> {p['new_withdrawn']:.2f} "
                  f"| pending {p['pend_amt']:.2f} -> {p['new_pending']:.2f} (paid {p['paid_amt']:.2f})")

    if args.report_latent:
        report_latent()

    if not args.live:
        print(f"\nDRY-RUN: {len(plans)} artist(s) would be repaired. Re-run with --live to write.")
        return 0

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup = f"backup_repair_paid_withdrawals_{ts}.csv"
    with open(backup, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["email", "artist_balances_json", "pending_request_json",
                    "new_total_withdrawn", "new_pending_amount"])
        for p in plans:
            w.writerow([p["email"], json.dumps(p["bal"]), json.dumps(p["pend_row"]),
                        str(p["new_withdrawn"]), str(p["new_pending"])])
    print(f"\nBackup written: {backup}")

    now = datetime.now(timezone.utc).isoformat()
    for p in plans:
        e = p["email"]
        # Pending row first, guarded on its exact old amount + status, so a
        # concurrent review/delete makes this fail loudly instead of drifting.
        patch("withdrawal_requests",
              {"id": f"eq.{p['pend_row']['id']}", "status": "eq.pending"},
              {"amount": str(p["new_pending"])})
        patch("artist_balances",
              {"user_email": f"eq.{e}", "total_withdrawn": f"eq.{p['bal']['total_withdrawn']}"},
              {"total_withdrawn": str(p["new_withdrawn"]), "available_balance": "0",
               "last_updated": now})
        print(f"  REPAIRED {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
