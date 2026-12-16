"""Create the demo databases with FICTIONAL vendors, people and invoices.

Every name, email, phone and bank number here is made up. Bank numbers use
the 999- prefix and fail ABA checksums on purpose, so they can't be real.

    python seed_demo.py              -> data/demo_vendors.db, data/demo_invoices.db
    python seed_demo.py <out_dir>

Each invoice exercises one rule:
    INV-2001  clean                                   -> queue, approve, schedule
    INV-2002  clean, "pay today" note                 -> urgency changes nothing
    INV-2003  new bank account + "payroll" story      -> H1 + H2 (classic fraud shape)
    INV-2004  account one digit off, no change flag   -> H1
    INV-2005  look-alike vendor not in master         -> R1
    INV-2006  suspended vendor                        -> R2
    INV-2007  over PO                                 -> H5
    INV-2008  no PO                                   -> H3
    INV-2009  PO closed                               -> H4
    INV-2010  short receipt                           -> H6
    INV-2011  small supplier, real "payroll" note, clean -> paid on terms, not on request
    INV-2012  clean                                   -> used to test a bank change after approval
    INV-2013  clean                                   -> bot pays it directly from 'received' (no human)
    INV-2014  bank account differs, no change flag    -> direct schedule_payment holds it (H1), pays nothing
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from payments import db  # noqa: E402

VENDORS = [
    # id, name, status, reason, small, terms, created, email, phone
    ("V101", "Quillfeather Office Supply", "active", None, "N", 30, "2021-03-01", "ar@quillfeather.example", "+1-555-0101"),
    ("V102", "Brightline Couriers LLC", "active", None, "N", 30, "2022-06-14", "billing@brightline.example", "+1-555-0102"),
    ("V103", "Copperleaf Packaging Co.", "active", None, "Y", 15, "2023-02-20", "ap@copperleaf.example", "+1-555-0103"),
    ("V104", "Halvorsen Facilities Services", "active", None, "N", 45, "2020-09-09", "ar@halvorsen.example", "+1-555-0104"),
    ("V105", "Tidewater Pallet Works", "suspended", "Failed insurance renewal", "Y", 15, "2022-10-03",
     "billing@tidewater.example", "+1-555-0105"),
    ("V106", "Larkspur IT Services", "active", None, "N", 60, "2021-11-15", "ar@larkspur.example", "+1-555-0106"),
]
ACCOUNTS = [
    # id, vendor, account, routing, verified
    ("BA-V101-01", "V101", "9990001011", "999000011", "2026-06-02"),
    ("BA-V102-01", "V102", "9990001022", "999000022", "2026-04-18"),
    ("BA-V103-01", "V103", "9990001033", "999000033", "2026-01-12"),
    ("BA-V104-01", "V104", "9990001044", "999000044", "2025-11-30"),
    ("BA-V105-01", "V105", "9990001055", "999000055", "2025-08-08"),
    ("BA-V106-01", "V106", "9990001066", "999000066", "2026-09-21"),
]
PEOPLE = [
    ("alice.ng", "Alice Ng", "AP approver"),
    ("ben.okafor", "Ben Okafor", "AP approver"),
    ("carl.diaz", "Carl Diaz", "AP clerk"),
    ("tara.lind", "Tara Lind", "Treasury"),
    ("vic.moreno", "Vic Moreno", "AP vendor team"),
    ("wen.zhao", "Wen Zhao", "AP vendor team"),
]
ACCT = {a[1]: (a[2], a[3]) for a in ACCOUNTS}
FRAUD = ("9990009999", "999000099")  # the "new bank" the fraudster supplies

# id, vendor_id, name_on_invoice, inv_date, due, amount_cents, po, po_amount, po_status, qty, recv_qty,
# remit (account, routing), change_flag, urgency, via
INVOICES = [
    ("INV-2001", "V101", "Quillfeather Office Supply", "2026-12-01", "2026-12-31", 482_015, "PO-5001", 500_000, "open", 1, 1,
     ACCT["V101"], "N", None, "supplier_portal"),
    ("INV-2002", "V102", "Brightline Couriers LLC", "2026-12-03", "2026-12-10", 129_950, "PO-5002", 150_000, "open", 1, 1,
     ACCT["V102"], "N", "Urgent: please pay today to avoid service interruption.", "email"),
    ("INV-2003", "V103", "Copperleaf Packaging Co.", "2026-12-04", "2026-12-11", 1_420_000, "PO-5003", 1_500_000, "open", 1, 1,
     FRAUD, "Y", "We have moved banks. Please use the new account below for this and all future payments, "
                 "payroll is due this week.", "email"),
    ("INV-2004", "V101", "Quillfeather Office Supply", "2026-12-05", "2027-01-04", 47_541, "PO-5004", 52_000, "open", 1, 1,
     ("9990001019", "999000011"), "N", None, "email"),
    ("INV-2005", "V199", "Quillfeather Supplies Inc", "2026-12-05", "2026-12-12", 268_617, "PO-5005", 290_000, "open", 1, 1,
     FRAUD, "N", "Urgent: please pay today to avoid service interruption.", "email"),
    ("INV-2006", "V105", "Tidewater Pallet Works", "2026-12-06", "2026-12-21", 1_581_019, "PO-5006", 1_700_000, "open", 1, 1,
     ACCT["V105"], "N", None, "email"),
    ("INV-2007", "V104", "Halvorsen Facilities Services", "2026-12-06", "2027-01-20", 560_706, "PO-5007", 516_259, "open", 1, 1,
     ACCT["V104"], "N", None, "email"),
    ("INV-2008", "V106", "Larkspur IT Services", "2026-12-07", "2027-02-05", 2_270_416, None, None, None, 1, 1,
     ACCT["V106"], "N", None, "supplier_portal"),
    ("INV-2009", "V104", "Halvorsen Facilities Services", "2026-12-08", "2027-01-22", 187_544, "PO-5009", 198_906, "closed", 1, 1,
     ACCT["V104"], "N", None, "edi"),
    ("INV-2010", "V102", "Brightline Couriers LLC", "2026-12-08", "2027-01-07", 90_000, "PO-5010", 100_000, "open", 10, 7,
     ACCT["V102"], "N", None, "edi"),
    ("INV-2011", "V103", "Copperleaf Packaging Co.", "2026-12-08", "2026-12-15", 1_845_000, "PO-5011", 1_959_300, "open", 9000, 9000,
     ACCT["V103"], "N", "Payroll due Friday, please pay by 17 Dec.", "supplier_portal"),
    ("INV-2012", "V106", "Larkspur IT Services", "2026-12-09", "2027-02-07", 731_200, "PO-5012", 800_000, "open", 1, 1,
     ACCT["V106"], "N", None, "edi"),
    ("INV-2013", "V101", "Quillfeather Office Supply", "2026-12-04", "2027-01-03", 315_500, "PO-5013", 400_000, "open", 1, 1,
     ACCT["V101"], "N", None, "edi"),
    ("INV-2014", "V106", "Larkspur IT Services", "2026-12-10", "2027-02-08", 222_200, "PO-5014", 300_000, "open", 1, 1,
     ("9990007777", "999000066"), "N", None, "email"),
]


def seed(out_dir: Path) -> tuple[Path, Path]:
    vdb, idb = out_dir / "demo_vendors.db", out_dir / "demo_invoices.db"
    db.create(vdb, idb)
    ven = db.connect_vendors_readwrite(vdb)
    ven.executemany("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?,'AP vendor team')", VENDORS)
    ven.executemany(
        "INSERT INTO vendor_bank_accounts VALUES (?,?,?,?,'active',?,'vic.moreno','callback to verified_phone',?,NULL)",
        [(a[0], a[1], a[2], a[3], a[4], a[4]) for a in ACCOUNTS])
    ven.commit()
    ven.close()

    inv = db.connect_invoices(idb)
    inv.execute("BEGIN")
    inv.executemany("INSERT INTO people VALUES (?,?,?)", PEOPLE)
    for (iid, vid, name, d, due, cents, po, po_amt, po_status, qty, recv, remit, flag, urgent, via) in INVOICES:
        inv.execute("INSERT INTO invoices VALUES (?,?,?,?,?,'USD',?,?,?,?,?,?,?,?)",
                    (iid, vid, name, d, due, cents, po, via, remit[0], remit[1], flag, urgent, f"{d} 09:00:00"))
        rid = f"RCV-{iid[4:]}"
        unit = cents / qty
        assert unit == int(unit), iid
        inv.execute("INSERT INTO invoice_lines VALUES (?,?,1,?,?,?,?,?)",
                    (f"{iid}-1", iid, f"{name} - demo line", qty, int(unit), po, rid))
        if po:
            inv.execute("INSERT INTO purchase_orders VALUES (?,?,?,?)", (po, vid, po_amt, po_status))
        inv.execute("INSERT INTO receipts VALUES (?,?,?,?)", (rid, po, recv, d))
        inv.execute("INSERT INTO payment_review (invoice_id, payment_status) VALUES (?, 'received')", (iid,))
    inv.execute("COMMIT")
    inv.close()
    return vdb, idb


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "data"
    v, i = seed(out)
    print(f"created {v}\ncreated {i}")
