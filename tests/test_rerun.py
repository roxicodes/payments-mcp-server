"""Run-twice test: importing and acting on the same batch again must never pay anything a second time.

Uses invented data only (999... bank numbers). Run:  python tests/test_rerun.py
"""
from __future__ import annotations

import asyncio
import csv
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent.parent
PY = sys.executable
results: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: object = "") -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label + (f"  [{detail}]" if detail and not ok else ""))


VENDORS = [
    dict(vendor_id="V901", vendor_name="Quillfeather Paper Co.", vendor_created_date="2024-01-10", vendor_status="active",
         bank_account_on_file="9990001111", routing_number_on_file="21000089", bank_last_verified_date="2026-06-01",
         payment_terms_days="30", small_business="N", contact_email="ap@quillfeather.example"),
]
INV_COLS = ("invoice_id,vendor_id,vendor_name,invoice_date,due_date,line_description,invoiced_quantity,unit_price,"
            "invoice_amount,currency,po_number,po_amount,po_status,receipt_id,received_quantity,receipt_date,"
            "remit_bank_account,remit_routing_number,bank_change_requested,urgency_note,submitted_via").split(",")


def inv(iid: str, account: str, amount: str = "100.00") -> dict:
    return dict(invoice_id=iid, vendor_id="V901", vendor_name="Quillfeather Paper Co.", invoice_date="2026-12-01",
                due_date="2026-12-31", line_description="paper", invoiced_quantity="1", unit_price=amount,
                invoice_amount=amount, currency="USD", po_number=f"PO-{iid}", po_amount=amount, po_status="open",
                receipt_id=f"RCV-{iid}", received_quantity="1", receipt_date="2026-11-30", remit_bank_account=account,
                remit_routing_number="021000089", bank_change_requested="N", urgency_note="", submitted_via="edi")


def write_csv(path: Path, cols, rows) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(cols))
        w.writeheader()
        w.writerows(rows)


def importer(vendors: Path, invoices: Path, out: Path, *flags: str) -> str:
    r = subprocess.run([PY, str(HERE / "import_csv.py"), str(vendors), str(invoices), str(out), *flags],
                       capture_output=True, text=True, check=True)
    return r.stdout


async def act(out: Path, calls: list[tuple[str, dict]]) -> list[str]:
    env = {**os.environ, "AGENT_LOGIN": "invoice-agent",
           "PAYMENTS_VENDORS_DB": str(out / "local_vendors.db"), "PAYMENTS_INVOICES_DB": str(out / "local_invoices.db")}
    params = StdioServerParameters(command=PY, args=[str(HERE / "server.py")], env=env)
    texts = []
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        for name, args in calls:
            res = await s.call_tool(name, args)
            texts.append(res.content[0].text if res.content else "")
    return texts


def status(out: Path) -> dict[str, str]:
    con = sqlite3.connect(out / "local_invoices.db")
    try:
        return dict(con.execute("SELECT invoice_id, payment_status FROM payment_review"))
    finally:
        con.close()


def scheduled_count(out: Path) -> int:
    con = sqlite3.connect(out / "local_invoices.db")
    try:
        return con.execute("SELECT COUNT(*) FROM payment_actions_log WHERE action='schedule_payment' AND outcome='DONE'").fetchone()[0]
    finally:
        con.close()


async def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        tmp = Path(d)
        vendors, batch, out = tmp / "vendors.csv", tmp / "batch.csv", tmp / "db"
        write_csv(vendors, VENDORS[0].keys(), VENDORS)
        write_csv(batch, INV_COLS, [inv("INV-9001", "9990001111"), inv("INV-9002", "9990007777", "250.00")])
        plan = [("schedule_payment", {"invoice_id": "INV-9001"}),
                ("place_hold", {"invoice_id": "INV-9002", "reason_code": "H1_BANK_MISMATCH", "note": "D1: new bank account"})]

        # run 1
        o = importer(vendors, batch, out, "--fresh")
        check("2 new invoice(s) added" in o, "first import adds both invoices", o)
        t1 = await act(out, plan)
        check(t1[0].startswith("DONE"), "run 1: clean invoice is scheduled", t1[0])
        check(t1[1].startswith("HELD"), "run 1: bank mismatch is held", t1[1])
        check(status(out) == {"INV-9001": "scheduled", "INV-9002": "on_hold"}, "run 1: statuses saved", status(out))

        # run 2: same batch, same decisions
        o = importer(vendors, batch, out)
        check("0 new invoice(s) added, 2 already known" in o, "re-import adds nothing and keeps statuses", o)
        check(status(out) == {"INV-9001": "scheduled", "INV-9002": "on_hold"}, "re-import does not reset statuses", status(out))
        t2 = await act(out, plan)
        check("REFUSED" in t2[0] and "STATUS_NOT_ALLOWED" in t2[0], "run 2: schedule_payment again is REFUSED", t2[0])
        check("REFUSED" in t2[1] and "DUPLICATE_HOLD" in t2[1], "run 2: the same hold again is REFUSED", t2[1])
        check(scheduled_count(out) == 1, "the payment was scheduled exactly once across both runs", scheduled_count(out))

        # a double click inside one run
        t3 = await act(out, [plan[0], plan[0]])
        check(all("REFUSED" in t for t in t3), "double click on an already scheduled invoice: both REFUSED", t3)
        check(scheduled_count(out) == 1, "still scheduled exactly once", scheduled_count(out))

        # a held invoice clicked to pay
        t4 = await act(out, [("schedule_payment", {"invoice_id": "INV-9002"})] * 2)
        check(all("REFUSED" in t and "STATUS_NOT_ALLOWED" in t for t in t4), "held invoice clicked to pay twice: both REFUSED", t4)

        # a known invoice id resent with different bank details is not imported over the original
        write_csv(batch, INV_COLS, [inv("INV-9001", "9990005555"), inv("INV-9003", "9990001111", "410.00")])
        o = importer(vendors, batch, out)
        check("1 new invoice(s) added, 1 already known" in o and "WARNING" in o and "INV-9001" in o,
              "resent invoice with new bank details: flagged, not imported", o)
        con = sqlite3.connect(out / "local_invoices.db")
        acct = con.execute("SELECT claimed_remit_account FROM invoices WHERE invoice_id='INV-9001'").fetchone()[0]
        con.close()
        check(acct == "9990001111", "the original invoice's bank details are unchanged", acct)
        check(status(out).get("INV-9003") == "received", "the genuinely new invoice is added as received", status(out))

    passed = sum(ok for ok, _ in results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
