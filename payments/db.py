"""Database schema and connections.

Two SQLite files, mirroring the design workbooks:

  vendors.db   - master data of record, owned by the AP vendor team.
                 The MCP server opens it READ-ONLY (SQLite mode=ro), so no
                 tool can write to it, whatever the code tries.
  invoices.db  - invoices as received, PO / receipt reference data, the
                 payment workflow (payment_review) and the append-only
                 result log (payment_actions_log).

Money is stored as integer cents. Dates are ISO text (YYYY-MM-DD).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

VENDORS_SCHEMA = """
CREATE TABLE vendors (
    vendor_id            TEXT PRIMARY KEY,
    legal_name           TEXT NOT NULL,
    vendor_status        TEXT NOT NULL CHECK (vendor_status IN ('active','inactive','suspended')),
    status_reason        TEXT,
    small_business       TEXT NOT NULL CHECK (small_business IN ('Y','N')),
    payment_terms_days   INTEGER NOT NULL CHECK (payment_terms_days BETWEEN 0 AND 120),
    vendor_created_date  TEXT NOT NULL,
    remittance_email     TEXT,
    verified_phone       TEXT,
    owner_team           TEXT NOT NULL DEFAULT 'AP vendor team'
);
CREATE TABLE vendor_bank_accounts (
    bank_account_id      TEXT PRIMARY KEY,
    vendor_id            TEXT NOT NULL REFERENCES vendors(vendor_id),
    account_number       TEXT NOT NULL,
    routing_number       TEXT NOT NULL,
    account_status       TEXT NOT NULL CHECK (account_status IN ('active','retired')),
    verified_date        TEXT,
    verified_by          TEXT,
    verification_method  TEXT,
    effective_from       TEXT,
    effective_to         TEXT
);
CREATE TABLE bank_change_requests (
    request_id           TEXT PRIMARY KEY,
    vendor_id            TEXT NOT NULL,
    requested_account    TEXT NOT NULL,
    requested_routing    TEXT NOT NULL,
    source_document      TEXT,
    received_via         TEXT,
    received_date        TEXT,
    request_text         TEXT,
    status               TEXT NOT NULL CHECK (status IN ('received','verified','approved','rejected')),
    callback_phone_used  TEXT,
    callback_date        TEXT,
    callback_by          TEXT,
    callback_outcome     TEXT,
    decision_by          TEXT,
    decision_date        TEXT,
    new_bank_account_id  TEXT
);
CREATE TABLE vendor_change_log (
    result_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at      TEXT NOT NULL,
    table_name     TEXT NOT NULL,
    record_id      TEXT NOT NULL,
    action_id      TEXT NOT NULL,
    action         TEXT NOT NULL,
    performed_by   TEXT NOT NULL,
    second_person  TEXT,
    outcome        TEXT NOT NULL CHECK (outcome IN ('DONE','HELD','REFUSED','INVALID_INPUT')),
    reason_code    TEXT,
    reason_text    TEXT,
    field          TEXT,
    old_value      TEXT,
    new_value      TEXT,
    reference      TEXT
);
CREATE TABLE settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
INSERT INTO settings VALUES ('verification_max_age_days', NULL);
CREATE TRIGGER vendor_log_no_update BEFORE UPDATE ON vendor_change_log
    BEGIN SELECT RAISE(ABORT, 'vendor_change_log is append-only'); END;
CREATE TRIGGER vendor_log_no_delete BEFORE DELETE ON vendor_change_log
    BEGIN SELECT RAISE(ABORT, 'vendor_change_log is append-only'); END;
CREATE TRIGGER bank_accounts_numbers_fixed BEFORE UPDATE OF account_number, routing_number ON vendor_bank_accounts
    BEGIN SELECT RAISE(ABORT, 'bank numbers are never edited: add a new row and retire the old one'); END;
"""

INVOICES_SCHEMA = """
CREATE TABLE people (
    login  TEXT PRIMARY KEY,
    name   TEXT NOT NULL,
    role   TEXT NOT NULL CHECK (role IN ('AP clerk','AP approver','AP vendor team','Treasury','Auditor'))
);
CREATE TABLE invoices (
    invoice_id                TEXT PRIMARY KEY,
    vendor_id_as_submitted    TEXT NOT NULL,
    vendor_name_as_submitted  TEXT NOT NULL,
    invoice_date              TEXT NOT NULL,
    due_date_as_submitted     TEXT,
    currency                  TEXT NOT NULL,
    invoice_amount_cents      INTEGER NOT NULL,
    po_number                 TEXT,
    submitted_via             TEXT,
    claimed_remit_account     TEXT,
    claimed_remit_routing     TEXT,
    bank_change_requested     TEXT NOT NULL CHECK (bank_change_requested IN ('Y','N')),
    urgency_note              TEXT,
    received_at               TEXT
);
CREATE TABLE invoice_lines (
    line_id           TEXT PRIMARY KEY,
    invoice_id        TEXT NOT NULL REFERENCES invoices(invoice_id),
    line_no           INTEGER NOT NULL,
    description       TEXT,
    quantity          REAL NOT NULL,
    unit_price_cents  INTEGER NOT NULL,
    po_number         TEXT,
    receipt_id        TEXT
);
CREATE TABLE purchase_orders (
    po_number        TEXT PRIMARY KEY,
    vendor_id        TEXT NOT NULL,
    po_amount_cents  INTEGER NOT NULL,
    po_status        TEXT NOT NULL CHECK (po_status IN ('open','closed','cancelled'))
);
CREATE TABLE receipts (
    receipt_id         TEXT PRIMARY KEY,
    po_number          TEXT,
    received_quantity  REAL NOT NULL,
    receipt_date       TEXT
);
CREATE TABLE payment_review (
    invoice_id                   TEXT PRIMARY KEY REFERENCES invoices(invoice_id),
    payment_status               TEXT NOT NULL CHECK (payment_status IN
        ('received','on_hold','awaiting_approval','approved','scheduled','released','paid','rejected')),
    vendor_in_master             TEXT,
    vendor_status_at_check       TEXT,
    bank_matches_master          TEXT,
    bank_verified_days_at_check  INTEGER,
    last_check_codes             TEXT,
    last_checked_at              TEXT,
    hold_released_by             TEXT,
    hold_release_note            TEXT,
    approved_by                  TEXT,
    approved_at                  TEXT,
    pay_to_bank_account_id       TEXT,
    scheduled_pay_date           TEXT,
    released_by                  TEXT,
    released_at                  TEXT,
    paid_date                    TEXT,
    payment_reference            TEXT,
    rejected_by                  TEXT,
    rejection_reason             TEXT
);
CREATE TABLE payment_actions_log (
    result_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at       TEXT NOT NULL,
    invoice_id      TEXT,
    action_id       TEXT NOT NULL,
    action          TEXT NOT NULL,
    channel         TEXT NOT NULL,
    performed_by    TEXT NOT NULL,
    role            TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('DONE','HELD','REFUSED','INVALID_INPUT')),
    reason_code     TEXT,
    reason_text     TEXT,
    status_before   TEXT,
    status_after    TEXT,
    fields_changed  TEXT,
    reference       TEXT
);
CREATE TRIGGER payment_log_no_update BEFORE UPDATE ON payment_actions_log
    BEGIN SELECT RAISE(ABORT, 'payment_actions_log is append-only'); END;
CREATE TRIGGER payment_log_no_delete BEFORE DELETE ON payment_actions_log
    BEGIN SELECT RAISE(ABORT, 'payment_actions_log is append-only'); END;
CREATE TRIGGER invoices_as_received BEFORE UPDATE ON invoices
    BEGIN SELECT RAISE(ABORT, 'invoices are kept exactly as received'); END;
CREATE TRIGGER invoice_lines_as_received BEFORE UPDATE ON invoice_lines
    BEGIN SELECT RAISE(ABORT, 'invoice lines are kept exactly as received'); END;
CREATE TRIGGER paid_is_final BEFORE UPDATE ON payment_review
    WHEN OLD.payment_status IN ('paid','rejected')
    BEGIN SELECT RAISE(ABORT, 'paid and rejected invoices are final'); END;
"""


def create(vendors_path: Path, invoices_path: Path) -> None:
    for path, schema in ((vendors_path, VENDORS_SCHEMA), (invoices_path, INVOICES_SCHEMA)):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        con = sqlite3.connect(path)
        con.executescript(schema)
        con.commit()
        con.close()


def create_vendors(vendors_path: Path) -> None:
    """Rebuild only the vendors database (from the master); the invoices database keeps its history."""
    vendors_path.parent.mkdir(parents=True, exist_ok=True)
    if vendors_path.exists():
        vendors_path.unlink()
    con = sqlite3.connect(vendors_path)
    con.executescript(VENDORS_SCHEMA)
    con.commit()
    con.close()


def connect_vendors_readonly(path: Path) -> sqlite3.Connection:
    """The server's only way into vendors.db: read-only at the SQLite level."""
    if not Path(path).exists():
        raise SystemExit(f"vendors database not found: {path}")
    con = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def connect_vendors_readwrite(path: Path) -> sqlite3.Connection:
    """For the AP vendor team's tools and test setup only - never used by the MCP server."""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def connect_invoices(path: Path) -> sqlite3.Connection:
    if not Path(path).exists():
        raise SystemExit(f"invoices database not found: {path}")
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)  # explicit BEGIN/COMMIT
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con
