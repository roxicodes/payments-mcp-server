"""Human-only payment actions. NOT part of the MCP server - the agent can't reach these.

    python human_actions.py status                                   # every invoice and its status
    python human_actions.py log [INV-2001]                           # the result log
    python human_actions.py approve      INV-2001 --as alice.ng
    python human_actions.py release-hold INV-2007 --as ben.okafor --note "PO increased, ticket 4411"
    python human_actions.py reject       INV-2005 --as vic.moreno --reason "Vendor not in master; look-alike name"
    python human_actions.py release-file INV-2001 --as tara.lind
    python human_actions.py record-paid  INV-2001 --as tara.lind --ref BANK-778812

--as is the person acting. Roles and separation of duties are enforced from the people table,
and every attempt (including refusals) is logged. Databases: PAYMENTS_VENDORS_DB / PAYMENTS_INVOICES_DB
(default: the demo databases in data/).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from payments import db  # noqa: E402
from payments.actions import PaymentService  # noqa: E402


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["status", "log", "approve", "release-hold", "reject", "release-file", "record-paid"])
    p.add_argument("invoice_id", nargs="?")
    p.add_argument("--as", dest="login")
    p.add_argument("--note", default="")
    p.add_argument("--reason", default="")
    p.add_argument("--ref", default="")
    a = p.parse_args(argv)

    vdb = Path(os.environ.get("PAYMENTS_VENDORS_DB", HERE / "data" / "demo_vendors.db"))
    idb = Path(os.environ.get("PAYMENTS_INVOICES_DB", HERE / "data" / "demo_invoices.db"))
    inv, ven = db.connect_invoices(idb), db.connect_vendors_readonly(vdb)
    svc = PaymentService(inv, ven, agent_login=os.environ.get("AGENT_LOGIN", "invoice-agent"))

    if a.command == "status":
        for r in inv.execute("SELECT r.invoice_id, r.payment_status, i.vendor_name_as_submitted, i.invoice_amount_cents,"
                             " r.last_check_codes, r.scheduled_pay_date FROM payment_review r JOIN invoices i USING (invoice_id)"
                             " ORDER BY r.invoice_id"):
            print(f"{r[0]}  {r[1]:<18} {r[2]:<32} {r[3] / 100:>12,.2f}  {r[4] or '':<40} {r[5] or ''}")
        return 0
    if a.command == "log":
        q, args = "SELECT * FROM payment_actions_log", ()
        if a.invoice_id:
            q, args = q + " WHERE invoice_id = ?", (a.invoice_id,)
        for r in inv.execute(q + " ORDER BY result_id", args):
            print(f"{r['result_id']:>4} {r['logged_at']} {r['invoice_id'] or '-':<9} {r['action']:<22} {r['performed_by']:<14} "
                  f"{r['outcome']:<13} {r['reason_code'] or '':<28} {r['status_before']} -> {r['status_after']}")
        return 0

    if not a.invoice_id or not a.login:
        p.error("this command needs an invoice id and --as <login>")
    result = {
        "approve": lambda: svc.approve_payment(a.invoice_id, a.login),
        "release-hold": lambda: svc.release_hold(a.invoice_id, a.login, a.note),
        "reject": lambda: svc.reject_invoice(a.invoice_id, a.login, a.reason or "no reason given"),
        "release-file": lambda: svc.release_payment_file(a.invoice_id, a.login),
        "record-paid": lambda: svc.record_payment(a.invoice_id, a.login, a.ref or "no reference"),
    }[a.command]()
    print(result.message())
    return 1 if result.outcome == "REFUSED" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
