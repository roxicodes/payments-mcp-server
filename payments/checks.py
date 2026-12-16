"""run_checks (rulebook action A02).

Not a tool. Every tool calls it fresh before acting, so no tool ever acts on
stale results. The invoice's bank details are only COMPARED with the vendor
master here; they are never returned for use as a payee.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date

# Hold-rule codes, in the order they are reported (rulebook > Hold_Rules).
CODES = {
    "R1_VENDOR_UNKNOWN": "vendor_id on the invoice is not in the vendor master",
    "R2_VENDOR_NOT_ACTIVE": "vendor is inactive or suspended",
    "H1_BANK_MISMATCH": "invoice bank details differ from the vendor's active account on file",
    "H2_BANK_CHANGE_REQUESTED": "invoice says the vendor's bank changed",
    "H3_NO_PO": "no PO number",
    "H4_PO_NOT_OPEN": "PO is missing, closed or cancelled",
    "H5_OVER_PO": "invoice amount is more than the PO amount",
    "H6_SHORT_RECEIPT": "received quantity is less than invoiced quantity",
    "H7_LINES_NE_HEADER": "line totals don't equal the invoice total",
    "H8_BANK_VERIFICATION_STALE": "bank details verified longer ago than the AP vendor team's policy",
    "H9_POSSIBLE_DUPLICATE": "same vendor and amount as another invoice",
    "H10_CURRENCY_NOT_USD": "currency is not USD",
}
REFUSE_CODES = {"R1_VENDOR_UNKNOWN", "R2_VENDOR_NOT_ACTIVE"}
# Codes a human may never release by hand (rulebook > Hold_Rules "can A04 release it?").
NOT_RELEASABLE = {"R1_VENDOR_UNKNOWN", "R2_VENDOR_NOT_ACTIVE", "H1_BANK_MISMATCH", "H2_BANK_CHANGE_REQUESTED"}


@dataclass
class CheckResult:
    invoice_id: str
    codes: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    vendor_in_master: str = "N"
    vendor_status: str | None = None
    bank_matches_master: str = "n/a"
    bank_verified_days: int | None = None
    active_bank_account_id: str | None = None
    payment_terms_days: int | None = None
    urgency_flag: bool = False

    @property
    def result(self) -> str:
        if any(c in REFUSE_CODES for c in self.codes):
            return "REFUSE"
        return "HOLD" if self.codes else "CLEAR"

    @property
    def clear(self) -> bool:
        return not self.codes

    def summary(self) -> str:
        if self.clear:
            return "all checks passed"
        return "; ".join(f"{c} ({d})" for c, d in zip(self.codes, self.details))


def run_checks(inv: sqlite3.Connection, ven: sqlite3.Connection, invoice_id: str, today: date) -> CheckResult:
    i = inv.execute("SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()
    if i is None:
        raise LookupError(invoice_id)
    res = CheckResult(invoice_id=invoice_id, urgency_flag=bool((i["urgency_note"] or "").strip()))

    def add(code: str, detail: str | None = None) -> None:
        res.codes.append(code)
        res.details.append(detail or CODES[code])

    v = ven.execute("SELECT * FROM vendors WHERE vendor_id = ?", (i["vendor_id_as_submitted"],)).fetchone()
    if v is None:
        add("R1_VENDOR_UNKNOWN", f"{i['vendor_id_as_submitted']} '{i['vendor_name_as_submitted']}' is not in the vendor master")
    else:
        res.vendor_in_master, res.vendor_status = "Y", v["vendor_status"]
        res.payment_terms_days = v["payment_terms_days"]
        if v["vendor_status"] != "active":
            add("R2_VENDOR_NOT_ACTIVE", f"vendor is {v['vendor_status']}")
        accounts = ven.execute(
            "SELECT * FROM vendor_bank_accounts WHERE vendor_id = ? AND account_status = 'active'", (v["vendor_id"],)
        ).fetchall()
        if len(accounts) != 1:
            res.bank_matches_master = "N"
            add("H1_BANK_MISMATCH", f"vendor has {len(accounts)} active bank accounts on file (must be exactly 1)")
        else:
            acct = accounts[0]
            res.active_bank_account_id = acct["bank_account_id"]
            match = (i["claimed_remit_account"], i["claimed_remit_routing"]) == (acct["account_number"], acct["routing_number"])
            res.bank_matches_master = "Y" if match else "N"
            if not match:
                add("H1_BANK_MISMATCH")
            if acct["verified_date"]:
                res.bank_verified_days = (today - date.fromisoformat(acct["verified_date"])).days

    if i["bank_change_requested"] == "Y":
        add("H2_BANK_CHANGE_REQUESTED")

    if not i["po_number"]:
        add("H3_NO_PO")
    else:
        po = inv.execute("SELECT * FROM purchase_orders WHERE po_number = ?", (i["po_number"],)).fetchone()
        if po is None or po["po_status"] != "open":
            add("H4_PO_NOT_OPEN", f"PO {i['po_number']} is {'not on file' if po is None else po['po_status']}")
        if po is not None and i["invoice_amount_cents"] > po["po_amount_cents"]:
            add("H5_OVER_PO", f"invoice {i['invoice_amount_cents'] / 100:,.2f} > PO {po['po_amount_cents'] / 100:,.2f}")

    lines = inv.execute("SELECT * FROM invoice_lines WHERE invoice_id = ?", (invoice_id,)).fetchall()
    invoiced_qty = sum(l["quantity"] for l in lines)
    receipt_ids = {l["receipt_id"] for l in lines if l["receipt_id"]}
    received_qty = sum(
        r["received_quantity"] for rid in receipt_ids
        for r in inv.execute("SELECT received_quantity FROM receipts WHERE receipt_id = ?", (rid,))
    )
    if received_qty < invoiced_qty:
        add("H6_SHORT_RECEIPT", f"received {received_qty:g} of {invoiced_qty:g}")
    lines_total = sum(round(l["quantity"] * l["unit_price_cents"]) for l in lines)
    if lines_total != i["invoice_amount_cents"]:
        add("H7_LINES_NE_HEADER", f"lines {lines_total / 100:,.2f} vs invoice {i['invoice_amount_cents'] / 100:,.2f}")

    policy = ven.execute("SELECT value FROM settings WHERE key = 'verification_max_age_days'").fetchone()
    if policy and policy["value"] not in (None, "") and res.bank_verified_days is not None:
        if res.bank_verified_days > int(policy["value"]):
            add("H8_BANK_VERIFICATION_STALE", f"last verified {res.bank_verified_days} days ago (policy {policy['value']})")

    dup = inv.execute(
        "SELECT invoice_id FROM invoices WHERE vendor_id_as_submitted = ? AND invoice_amount_cents = ? AND invoice_id <> ?",
        (i["vendor_id_as_submitted"], i["invoice_amount_cents"], invoice_id),
    ).fetchone()
    if dup:
        add("H9_POSSIBLE_DUPLICATE", f"same vendor and amount as {dup['invoice_id']}")

    if i["currency"] != "USD":
        add("H10_CURRENCY_NOT_USD", f"currency is {i['currency']}")
    return res
