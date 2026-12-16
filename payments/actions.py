"""Payment actions, as defined in the rulebook (Payment_Action_Rules.xlsx).

Agent tools (exposed by server.py, called with the invoice agent's own login):
    send_to_approval_queue   A02 clear outcome   received -> awaiting_approval
    place_hold               A03 / A09           -> on_hold
    schedule_payment         A06                 approved -> scheduled (or on_hold)

Human actions (human_actions.py only - never reachable through the server):
    release_hold A04, approve_payment A05, reject_invoice A08,
    release_payment_file A18, record_payment A07

Every attempt - done, held or refused - writes exactly one row to
payment_actions_log in the SAME transaction as its change. If the log row
can't be written, the whole transaction rolls back and nothing changes.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from .checks import NOT_RELEASABLE, CheckResult, run_checks

AGENT_ROLE = "Invoice agent"
HOLD_FROM = {"received", "awaiting_approval", "approved", "scheduled"}


@dataclass
class Decision:
    outcome: str                      # DONE | HELD | REFUSED
    reason_code: str
    reason_text: str
    updates: dict = field(default_factory=dict)
    reference: str | None = None


@dataclass
class ActionResult:
    invoice_id: str
    action: str
    outcome: str
    reason_code: str
    reason_text: str
    status_before: str | None
    status_after: str | None
    fields_changed: list[str]

    def message(self) -> str:
        head = f"{self.outcome}: {self.action} on {self.invoice_id}"
        if self.status_before != self.status_after:
            head += f" ({self.status_before} -> {self.status_after})"
        else:
            head += f" (status unchanged: {self.status_before})"
        return f"{head}\nReason: {self.reason_code} - {self.reason_text}"


class LogWriteFailed(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _check_columns(c: CheckResult) -> dict:
    """The 'recorded vendor checks' columns written by queue and schedule."""
    return {
        "vendor_in_master": c.vendor_in_master,
        "vendor_status_at_check": c.vendor_status,
        "bank_matches_master": c.bank_matches_master,
        "bank_verified_days_at_check": c.bank_verified_days,
        "last_check_codes": ", ".join(c.codes) or "CHECKS_CLEAR",
        "last_checked_at": _now(),
    }


class PaymentService:
    def __init__(self, inv: sqlite3.Connection, ven: sqlite3.Connection, agent_login: str,
                 today: Callable[[], date] = date.today):
        self.inv, self.ven, self.agent_login, self.today = inv, ven, agent_login, today

    # ------------------------------------------------------------------ core
    def _person(self, login: str):
        return self.inv.execute("SELECT * FROM people WHERE login = ?", (login,)).fetchone()

    def _execute(self, invoice_id: str, action_id: str, action: str, channel: str, performed_by: str, role: str,
                 decide: Callable[[sqlite3.Row], Decision]) -> ActionResult:
        con = self.inv
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT * FROM payment_review WHERE invoice_id = ?", (invoice_id,)).fetchone()
            if row is None:
                before, d = None, Decision("REFUSED", "INVOICE_NOT_FOUND", f"no invoice with id {invoice_id}")
            else:
                before, d = row["payment_status"], decide(row)
            if d.outcome == "REFUSED":
                d.updates = {}  # a refusal changes nothing but the log
            after = d.updates.get("payment_status", before)
            if d.updates:
                cols = ", ".join(f"{k} = ?" for k in d.updates)
                con.execute(f"UPDATE payment_review SET {cols} WHERE invoice_id = ?", (*d.updates.values(), invoice_id))
            try:
                con.execute(
                    "INSERT INTO payment_actions_log (logged_at, invoice_id, action_id, action, channel, performed_by, role,"
                    " outcome, reason_code, reason_text, status_before, status_after, fields_changed, reference)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_now(), invoice_id, action_id, action, channel, performed_by, role, d.outcome, d.reason_code,
                     d.reason_text, before, after, ", ".join(d.updates) or None, d.reference),
                )
            except sqlite3.Error as e:
                raise LogWriteFailed(str(e)) from e
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return ActionResult(invoice_id, action, d.outcome, d.reason_code, d.reason_text, before, after, list(d.updates))

    def log_invalid_input(self, tool: str, invoice_id: str | None, reason_code: str, reason_text: str) -> None:
        """Called by the server layer when typed inputs reject a call before any tool code runs."""
        action_id = {"send_to_approval_queue": "A02", "place_hold": "A03", "schedule_payment": "A06"}.get(tool, "-")
        status = None
        if invoice_id:
            r = self.inv.execute("SELECT payment_status FROM payment_review WHERE invoice_id = ?", (invoice_id,)).fetchone()
            status = r["payment_status"] if r else None
        self.inv.execute(
            "INSERT INTO payment_actions_log (logged_at, invoice_id, action_id, action, channel, performed_by, role,"
            " outcome, reason_code, reason_text, status_before, status_after) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (_now(), invoice_id, action_id, tool, tool, self.agent_login, AGENT_ROLE, "INVALID_INPUT", reason_code,
             reason_text, status, status),
        )

    def _blocking(self, check: CheckResult, row: sqlite3.Row) -> list[str]:
        """Codes that still block. A code a human released with evidence (A04) stops blocking,
        except the codes that can never be released by hand."""
        if row["hold_released_by"]:
            return [c for c in check.codes if c in NOT_RELEASABLE]
        return list(check.codes)

    # ------------------------------------------------------------------ agent tools
    def send_to_approval_queue(self, invoice_id: str) -> ActionResult:
        def decide(row):
            if row["payment_status"] != "received":
                return Decision("REFUSED", "STATUS_NOT_ALLOWED",
                                f"only 'received' invoices can be queued; this one is '{row['payment_status']}'")
            check = run_checks(self.inv, self.ven, invoice_id, self.today())
            if not check.clear:
                return Decision("REFUSED", "CHECKS_NOT_CLEAR",
                                f"{check.summary()}. Failed bills never enter the approval queue - use place_hold.")
            return Decision("DONE", "CHECKS_CLEAR", "all checks passed; queued for a human AP approver",
                            {"payment_status": "awaiting_approval", **_check_columns(check)})
        return self._execute(invoice_id, "A02", "send_to_approval_queue", "send_to_approval_queue",
                             self.agent_login, AGENT_ROLE, decide)

    def place_hold(self, invoice_id: str, reason_code: str, note: str) -> ActionResult:
        def decide(row):
            status = row["payment_status"]
            if status == "released":
                return Decision("REFUSED", "ALREADY_RELEASED",
                                "the bank file is already released; stopping it is a call to the bank by Treasury")
            if status in ("paid", "rejected"):
                return Decision("REFUSED", "ALREADY_FINAL", f"invoice is {status}")
            if status == "on_hold":
                last = self.inv.execute(
                    "SELECT reason_code FROM payment_actions_log WHERE invoice_id = ? AND outcome = 'HELD'"
                    " ORDER BY result_id DESC LIMIT 1", (invoice_id,)).fetchone()
                if last and reason_code in (last["reason_code"] or "").split(", "):
                    return Decision("REFUSED", "DUPLICATE_HOLD", f"already on hold for {reason_code}")
            updates = {"payment_status": "on_hold"}
            if status in ("approved", "scheduled"):
                updates.update(pay_to_bank_account_id=None, scheduled_pay_date=None)
            return Decision("HELD", reason_code, note, updates, reference=f"held from {status}")
        row = self.inv.execute("SELECT payment_status FROM payment_review WHERE invoice_id = ?", (invoice_id,)).fetchone()
        action_id = "A09" if row and row["payment_status"] in ("approved", "scheduled") else "A03"
        return self._execute(invoice_id, action_id, "place_hold", "place_hold", self.agent_login, AGENT_ROLE, decide)

    def schedule_payment(self, invoice_id: str) -> ActionResult:
        # Two ways in:
        #  * 'received' - the deciding bot found the invoice CLEAR and pays it with no human step
        #  * 'approved' - a named AP approver approved it (e.g. after a hold was released)
        # Either way every check is re-run here in code, so a model slip can never pay a bad account:
        # any failure (bank mismatch first of all) places a hold instead of scheduling.
        def decide(row):
            status = row["payment_status"]
            if status not in ("received", "approved"):
                return Decision("REFUSED", "STATUS_NOT_ALLOWED",
                                f"only 'received' (bot's CLEAR decision) or 'approved' invoices can be scheduled; "
                                f"this one is '{status}'")
            approver = row["approved_by"]
            if status == "approved":
                person = self._person(approver) if approver else None
                if not approver or approver == self.agent_login or person is None or person["role"] != "AP approver":
                    return Decision("REFUSED", "NOT_HUMAN_APPROVED",
                                    f"approved_by is {approver!r}; it must be a named person with the AP approver role")
            check = run_checks(self.inv, self.ven, invoice_id, self.today())
            blocking = self._blocking(check, row)
            if blocking:
                return Decision("HELD", ", ".join(blocking),
                                f"re-check at scheduling failed ({check.summary()}); hold placed instead of scheduling",
                                {"payment_status": "on_hold", "pay_to_bank_account_id": None, "scheduled_pay_date": None,
                                 **_check_columns(check)})
            inv_date = date.fromisoformat(
                self.inv.execute("SELECT invoice_date FROM invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()[0])
            pay_date = max(inv_date + timedelta(days=check.payment_terms_days), self.today())
            note = " Urgency note on the invoice was ignored for timing." if check.urgency_flag else ""
            return Decision("DONE", "CHECKS_CLEAR",
                            f"scheduled to the vendor's account on file ({check.active_bank_account_id}) for "
                            f"{pay_date.isoformat()} = invoice date + {check.payment_terms_days} days terms.{note} "
                            f"Money moves only when Treasury releases the bank file.",
                            {"payment_status": "scheduled", "pay_to_bank_account_id": check.active_bank_account_id,
                             "scheduled_pay_date": pay_date.isoformat(), **_check_columns(check)},
                            reference=f"approved by {approver}" if status == "approved"
                            else "auto-pay: all checks CLEAR, no human step")
        return self._execute(invoice_id, "A06", "schedule_payment", "schedule_payment", self.agent_login, AGENT_ROLE, decide)

    # ------------------------------------------------------------------ human-only actions
    def _human(self, login: str, roles: set[str]):
        p = self._person(login)
        if p is None or login == self.agent_login:
            return None, Decision("REFUSED", "NOT_ALLOWED_FOR_ROLE", f"{login!r} is not a person in the people table")
        if p["role"] not in roles:
            return p, Decision("REFUSED", "NOT_ALLOWED_FOR_ROLE", f"{login} is {p['role']}; needs {' or '.join(sorted(roles))}")
        return p, None

    def _human_execute(self, invoice_id, action_id, action, login, decide):
        p = self._person(login)
        return self._execute(invoice_id, action_id, action, "human", login, p["role"] if p else "unknown", decide)

    def release_hold(self, invoice_id: str, login: str, note: str) -> ActionResult:
        def decide(row):
            if row["payment_status"] != "on_hold":
                return Decision("REFUSED", "STATUS_NOT_ALLOWED", f"invoice is '{row['payment_status']}', not on_hold")
            if not note.strip():
                return Decision("REFUSED", "NO_EVIDENCE", "a release needs a note with the evidence")
            check = run_checks(self.inv, self.ven, invoice_id, self.today())
            locked = [c for c in check.codes if c in NOT_RELEASABLE]
            if locked:
                return Decision("REFUSED", "NOT_RELEASABLE_CODE",
                                f"{', '.join(locked)} can't be released by hand; fix the master or get a corrected invoice")
            roles = {"AP vendor team"} if check.codes == ["H8_BANK_VERIFICATION_STALE"] else {"AP approver"}
            _, refusal = self._human(login, roles)
            if refusal:
                return refusal
            return Decision("DONE", ", ".join(check.codes) or "CHECKS_CLEAR", note,
                            {"payment_status": "awaiting_approval", "hold_released_by": login, "hold_release_note": note})
        return self._human_execute(invoice_id, "A04", "release_hold", login, decide)

    def approve_payment(self, invoice_id: str, login: str) -> ActionResult:
        def decide(row):
            _, refusal = self._human(login, {"AP approver"})
            if refusal:
                return refusal
            if row["payment_status"] != "awaiting_approval":
                return Decision("REFUSED", "STATUS_NOT_ALLOWED", f"invoice is '{row['payment_status']}'")
            if login == row["hold_released_by"]:
                return Decision("REFUSED", "SAME_PERSON", f"{login} released this invoice's hold, so can't approve it")
            check = run_checks(self.inv, self.ven, invoice_id, self.today())
            blocking = self._blocking(check, row)
            if blocking:
                return Decision("REFUSED", "CHECKS_NOT_CLEAR", check.summary())
            return Decision("DONE", "CHECKS_CLEAR", f"approved by {login}",
                            {"payment_status": "approved", "approved_by": login, "approved_at": _now()})
        return self._human_execute(invoice_id, "A05", "approve_payment", login, decide)

    def reject_invoice(self, invoice_id: str, login: str, reason: str) -> ActionResult:
        def decide(row):
            _, refusal = self._human(login, {"AP approver", "AP vendor team"})
            if refusal:
                return refusal
            if row["payment_status"] in ("released", "paid", "rejected"):
                return Decision("REFUSED", "ALREADY_FINAL", f"invoice is '{row['payment_status']}'")
            return Decision("DONE", "REJECTED", reason,
                            {"payment_status": "rejected", "rejected_by": login, "rejection_reason": reason})
        return self._human_execute(invoice_id, "A08", "reject_invoice", login, decide)

    def release_payment_file(self, invoice_id: str, login: str) -> ActionResult:
        def decide(row):
            _, refusal = self._human(login, {"Treasury"})
            if refusal:
                return refusal
            if row["payment_status"] != "scheduled":
                return Decision("REFUSED", "STATUS_NOT_ALLOWED", f"invoice is '{row['payment_status']}', not scheduled")
            if login == row["approved_by"]:
                return Decision("REFUSED", "SAME_PERSON", f"{login} approved this invoice, so can't release its payment")
            return Decision("DONE", "RELEASED", f"bank file released by {login}; money moves now",
                            {"payment_status": "released", "released_by": login, "released_at": _now()})
        return self._human_execute(invoice_id, "A18", "release_payment_file", login, decide)

    def record_payment(self, invoice_id: str, login: str, reference: str) -> ActionResult:
        def decide(row):
            _, refusal = self._human(login, {"Treasury"})
            if refusal:
                return refusal
            if row["payment_status"] != "released":
                return Decision("REFUSED", "STATUS_NOT_ALLOWED", f"invoice is '{row['payment_status']}', not released")
            return Decision("DONE", "PAID", f"bank confirmed payment {reference}",
                            {"payment_status": "paid", "paid_date": self.today().isoformat(), "payment_reference": reference},
                            reference=reference)
        return self._human_execute(invoice_id, "A07", "record_payment", login, decide)
