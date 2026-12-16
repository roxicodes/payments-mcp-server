"""Load your own vendor master and invoice batch CSVs into LOCAL databases.

    python import_csv.py <vendor_master.csv> <invoice_batch.csv> [out_dir] [--fresh]

Writes <out_dir>/local_vendors.db and local_invoices.db (default out_dir: data/local).

The invoices database is PERSISTENT: it is the payments system's memory. A run only ADDS invoices
whose invoice_id it hasn't seen; an invoice already there keeps its status (scheduled, on_hold, ...),
so importing the same batch again can never reset a paid or held invoice back to 'received' and get it
paid twice. --fresh deletes both databases first (tests and demos only).
The vendors database is rebuilt from the vendor master every time: the master is the source of truth.
These hold real bank details: data/local/ is gitignored and must never be committed.

Expected columns (the format used in the design workbooks):
  vendors:  vendor_id, vendor_name, vendor_created_date, vendor_status, bank_account_on_file,
            routing_number_on_file, bank_last_verified_date, payment_terms_days, small_business, contact_email
  invoices: invoice_id, vendor_id, vendor_name, invoice_date, due_date, line_description, invoiced_quantity,
            unit_price, invoice_amount, currency, po_number, po_amount, po_status, receipt_id, received_quantity,
            receipt_date, remit_bank_account, remit_routing_number, bank_change_requested, urgency_note, submitted_via

The people table starts empty: add your approvers, Treasury and AP vendor team logins before using
human_actions.py. verified_phone starts blank: the AP vendor team must fill it from onboarding records.
"""

from __future__ import annotations

import csv
import sys
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from payments import db  # noqa: E402


def routing(s: str) -> str:
    """ABA routing numbers are always 9 digits; spreadsheets drop the leading zero (021000089 -> 21000089)."""
    return s.zfill(9) if s.isdigit() and len(s) <= 9 else s


def cents(s: str) -> int:
    return int((Decimal(s) * 100).quantize(Decimal(1)))


def main(vendor_csv: Path, invoice_csv: Path, out: Path, fresh: bool = False) -> None:
    vdb, idb = out / "local_vendors.db", out / "local_invoices.db"
    if fresh or not idb.exists():
        db.create(vdb, idb)                 # both databases, empty
    else:
        db.create_vendors(vdb)              # vendors only: the invoices database keeps its history
    ven = db.connect_vendors_readwrite(vdb)
    for v in csv.DictReader(vendor_csv.open(encoding="utf-8-sig")):
        ven.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,NULL,'AP vendor team')",
                    (v["vendor_id"], v["vendor_name"], v["vendor_status"], None, v["small_business"],
                     int(v["payment_terms_days"]), v["vendor_created_date"], v["contact_email"]))
        ven.execute("INSERT INTO vendor_bank_accounts VALUES (?,?,?,?,'active',?,NULL,NULL,NULL,NULL)",
                    (f"BA-{v['vendor_id']}-01", v["vendor_id"], v["bank_account_on_file"], routing(v["routing_number_on_file"]),
                     v["bank_last_verified_date"]))
    ven.commit()
    ven.close()

    inv = db.connect_invoices(idb)
    inv.execute("BEGIN IMMEDIATE")
    added, kept, differs = 0, 0, []
    for i in csv.DictReader(invoice_csv.open(encoding="utf-8-sig")):
        old = inv.execute("SELECT invoice_amount_cents, claimed_remit_account, claimed_remit_routing FROM invoices WHERE invoice_id=?",
                          (i["invoice_id"],)).fetchone()
        if old:
            kept += 1                       # already known: never re-imported, never reset
            if tuple(old) != (cents(i["invoice_amount"]), i["remit_bank_account"], routing(i["remit_routing_number"])):
                differs.append(i["invoice_id"])
            continue
        added += 1
        inv.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (i["invoice_id"], i["vendor_id"], i["vendor_name"], i["invoice_date"], i["due_date"], i["currency"],
                     cents(i["invoice_amount"]), i["po_number"] or None, i["submitted_via"], i["remit_bank_account"],
                     routing(i["remit_routing_number"]), i["bank_change_requested"], i["urgency_note"] or None))
        inv.execute("INSERT INTO invoice_lines VALUES (?,?,1,?,?,?,?,?)",
                    (f"{i['invoice_id']}-1", i["invoice_id"], i["line_description"], float(i["invoiced_quantity"]),
                     cents(i["unit_price"]), i["po_number"] or None, i["receipt_id"] or None))
        if i["po_number"]:
            inv.execute("INSERT OR IGNORE INTO purchase_orders VALUES (?,?,?,?)",
                        (i["po_number"], i["vendor_id"], cents(i["po_amount"]), i["po_status"]))
        if i["receipt_id"]:
            inv.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?,?)",
                        (i["receipt_id"], i["po_number"] or None, float(i["received_quantity"] or 0), i["receipt_date"] or None))
        inv.execute("INSERT INTO payment_review (invoice_id, payment_status) VALUES (?, 'received')", (i["invoice_id"],))
    inv.execute("COMMIT")
    inv.close()
    print(f"vendors:  rebuilt {vdb} from the vendor master")
    print(f"invoices: {idb}: {added} new invoice(s) added, {kept} already known (status kept)")
    if differs:
        print(f"WARNING: {len(differs)} known invoice id(s) arrived again with a different amount or bank details "
              f"and were NOT imported: {', '.join(differs)}. A person should look at these.")
    print("These contain real bank details - keep them local.")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--fresh"]
    if len(args) < 2:
        print(__doc__)
        sys.exit(2)
    main(Path(args[0]), Path(args[1]), Path(args[2]) if len(args) > 2 else HERE / "data" / "local", "--fresh" in sys.argv)
