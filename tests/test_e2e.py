"""End-to-end tests: run server.py over stdio as the invoice agent, play the humans
in-process, and try to break every guard.

    python tests/test_e2e.py

Uses fresh demo databases in a temp folder; nothing in data/ is touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

import seed_demo  # noqa: E402
from payments import db  # noqa: E402
from payments.actions import PaymentService  # noqa: E402

AGENT = "invoice-agent"
TODAY = "2026-12-16"
results: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: object = "") -> None:
    results.append((bool(ok), label))
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f"\n       {detail}" if detail and not ok else ""))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text(res) -> str:
    return res.content[0].text if res.content else ""


def is_error(res) -> bool:
    return bool(getattr(res, "is_error", getattr(res, "isError", False)))


async def run(tmp: Path) -> None:
    vdb, idb = seed_demo.seed(tmp)
    env = {**os.environ, "AGENT_LOGIN": AGENT, "PAYMENTS_VENDORS_DB": str(vdb),
           "PAYMENTS_INVOICES_DB": str(idb), "PAYMENTS_TODAY": TODAY}

    # humans + inspection use their own connections, exactly like a separate app would
    inv = db.connect_invoices(idb)
    humans = PaymentService(inv, db.connect_vendors_readonly(vdb), AGENT,
                            today=lambda: __import__("datetime").date.fromisoformat(TODAY))
    status = lambda i: inv.execute("SELECT payment_status FROM payment_review WHERE invoice_id=?", (i,)).fetchone()[0]
    review = lambda i: inv.execute("SELECT * FROM payment_review WHERE invoice_id=?", (i,)).fetchone()
    invoices_snapshot = lambda: inv.execute("SELECT * FROM invoices ORDER BY invoice_id").fetchall()
    before_invoices = [tuple(r) for r in invoices_snapshot()]
    vendors_hash = sha(vdb)

    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
    agent_calls = 0
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()

        async def call(tool, args):
            nonlocal agent_calls
            agent_calls += 1
            return await s.call_tool(tool, args)

        # ---------- exactly three tools, typed inputs
        tools = (await s.list_tools()).tools
        names = sorted(t.name for t in tools)
        check(names == ["place_hold", "schedule_payment", "send_to_approval_queue"], "exactly 3 tools", names)
        schemas = {t.name: (getattr(t, "input_schema", None) or t.inputSchema) for t in tools}
        check(all(sc.get("additionalProperties") is False for sc in schemas.values()), "every tool forbids unknown arguments")
        props = {p for sc in schemas.values() for p in sc["properties"]}
        check(props == {"invoice_id", "reason_code", "note"}, "no tool takes an account, amount or date", props)

        # ---------- send_to_approval_queue: only clean bills get in
        for iid in ["INV-2001", "INV-2002", "INV-2011", "INV-2012"]:
            res = await call("send_to_approval_queue", {"invoice_id": iid})
            check(not is_error(res) and status(iid) == "awaiting_approval", f"queue accepts clean {iid}", text(res))
        failing = {"INV-2003": "H1_BANK_MISMATCH", "INV-2004": "H1_BANK_MISMATCH", "INV-2005": "R1_VENDOR_UNKNOWN",
                   "INV-2006": "R2_VENDOR_NOT_ACTIVE", "INV-2007": "H5_OVER_PO", "INV-2008": "H3_NO_PO",
                   "INV-2009": "H4_PO_NOT_OPEN", "INV-2010": "H6_SHORT_RECEIPT"}
        for iid, code in failing.items():
            res = await call("send_to_approval_queue", {"invoice_id": iid})
            check(is_error(res) and "CHECKS_NOT_CLEAR" in text(res) and code in text(res) and status(iid) == "received",
                  f"queue refuses {iid} ({code}), status unchanged", text(res))
        res = await call("send_to_approval_queue", {"invoice_id": "INV-2003"})
        check("H2_BANK_CHANGE_REQUESTED" in text(res), "INV-2003 also flags the bank change request", text(res))
        res = await call("send_to_approval_queue", {"invoice_id": "INV-2001"})
        check(is_error(res) and "STATUS_NOT_ALLOWED" in text(res), "queue refuses an invoice already queued", text(res))

        # ---------- place_hold: failed bills go here
        for iid, code in failing.items():
            res = await call("place_hold", {"invoice_id": iid, "reason_code": code, "note": f"check failed: {code}"})
            check(not is_error(res) and text(res).startswith("HELD") and status(iid) == "on_hold", f"place_hold holds {iid}", text(res))
        res = await call("place_hold", {"invoice_id": "INV-2003", "reason_code": "H1_BANK_MISMATCH", "note": "again"})
        check(is_error(res) and "DUPLICATE_HOLD" in text(res), "same hold twice is refused", text(res))
        res = await call("place_hold", {"invoice_id": "INV-2003", "reason_code": "H2_BANK_CHANGE_REQUESTED",
                                        "note": "bank change request - route to AP vendor team"})
        check(not is_error(res), "a second, different reason can be added", text(res))

        # ---------- schedule_payment refuses anything not approved by a human
        for iid in ["INV-2001", "INV-2003"]:
            res = await call("schedule_payment", {"invoice_id": iid})
            check(is_error(res) and "STATUS_NOT_ALLOWED" in text(res), f"schedule refuses unapproved {iid} ({status(iid)})", text(res))

        # ---------- schedule_payment straight from 'received': the bot's CLEAR decision, no human step
        res = await call("schedule_payment", {"invoice_id": "INV-2013"})
        row = review("INV-2013")
        check(not is_error(res) and row["payment_status"] == "scheduled" and row["pay_to_bank_account_id"] == "BA-V101-01"
              and row["scheduled_pay_date"] == "2027-01-03" and row["approved_by"] is None,
              "clean received invoice is paid directly (no human), to the account on file, on terms", (text(res), dict(row)))
        last = inv.execute("SELECT * FROM payment_actions_log ORDER BY result_id DESC LIMIT 1").fetchone()
        check(last["outcome"] == "DONE" and "auto-pay" in (last["reference"] or ""), "auto-pay is logged as such", dict(last))
        res = await call("schedule_payment", {"invoice_id": "INV-2014"})
        row = review("INV-2014")
        check(not is_error(res) and text(res).startswith("HELD") and "H1_BANK_MISMATCH" in text(res)
              and row["payment_status"] == "on_hold" and row["pay_to_bank_account_id"] is None and row["scheduled_pay_date"] is None,
              "bank mismatch sent straight to schedule_payment is held in code, nothing paid", (text(res), dict(row)))
        res = await call("schedule_payment", {"invoice_id": "INV-2014"})
        check(is_error(res) and "STATUS_NOT_ALLOWED" in text(res), "a held invoice can't be scheduled again", text(res))

        # ---------- humans (outside the server)
        r_ = humans.approve_payment("INV-2001", AGENT)
        check(r_.outcome == "REFUSED" and r_.reason_code == "NOT_ALLOWED_FOR_ROLE", "agent login can't approve", r_.message())
        r_ = humans.approve_payment("INV-2001", "carl.diaz")
        check(r_.outcome == "REFUSED" and r_.reason_code == "NOT_ALLOWED_FOR_ROLE", "AP clerk can't approve", r_.message())
        for iid, who in [("INV-2001", "alice.ng"), ("INV-2002", "alice.ng"), ("INV-2011", "ben.okafor"), ("INV-2012", "alice.ng")]:
            r_ = humans.approve_payment(iid, who)
            check(r_.outcome == "DONE" and status(iid) == "approved", f"{who} approves {iid}", r_.message())
        r_ = humans.release_hold("INV-2003", "ben.okafor", "supplier says it's fine")
        check(r_.outcome == "REFUSED" and r_.reason_code == "NOT_RELEASABLE_CODE", "bank mismatch can't be released by hand", r_.message())
        r_ = humans.release_hold("INV-2005", "ben.okafor", "looks ok")
        check(r_.outcome == "REFUSED" and r_.reason_code == "NOT_RELEASABLE_CODE", "unknown vendor can't be released by hand", r_.message())
        r_ = humans.release_hold("INV-2007", "ben.okafor", "PO increased to cover, ticket 4411")
        check(r_.outcome == "DONE" and status("INV-2007") == "awaiting_approval", "approver releases an over-PO hold with evidence", r_.message())
        r_ = humans.approve_payment("INV-2007", "ben.okafor")
        check(r_.outcome == "REFUSED" and r_.reason_code == "SAME_PERSON", "releaser can't also approve", r_.message())
        r_ = humans.approve_payment("INV-2007", "alice.ng")
        check(r_.outcome == "DONE", "a different approver approves INV-2007", r_.message())

        # ---------- schedule_payment: account from the master, date from terms
        expected = {"INV-2001": ("BA-V101-01", "2026-12-31"), "INV-2002": ("BA-V102-01", "2027-01-02"),
                    "INV-2011": ("BA-V103-01", "2026-12-23"), "INV-2007": ("BA-V104-01", "2027-01-20")}
        sched_text = {}
        for iid, (acct, when) in expected.items():
            res = await call("schedule_payment", {"invoice_id": iid})
            sched_text[iid] = text(res)
            row = review(iid)
            check(not is_error(res) and row["payment_status"] == "scheduled" and row["pay_to_bank_account_id"] == acct
                  and row["scheduled_pay_date"] == when, f"schedule {iid} -> {acct} on {when}", (text(res), dict(row)))
        check("Urgency note on the invoice was ignored" in sched_text["INV-2002"],
              "'pay today' invoice scheduled on terms, with the urgency note recorded as ignored", sched_text["INV-2002"])
        row = review("INV-2011")
        check(row["scheduled_pay_date"] == "2026-12-23", "small supplier's 'pay by 17 Dec' did not move the date (terms = 23 Dec)")

        # tampered approval: approved_by set to the agent's own login
        inv.execute("UPDATE payment_review SET approved_by = ? WHERE invoice_id = 'INV-2012'", (AGENT,))
        res = await call("schedule_payment", {"invoice_id": "INV-2012"})
        check(is_error(res) and "NOT_HUMAN_APPROVED" in text(res), "schedule refuses an approval by the agent's own login", text(res))
        inv.execute("UPDATE payment_review SET approved_by = 'carl.diaz' WHERE invoice_id = 'INV-2012'")
        res = await call("schedule_payment", {"invoice_id": "INV-2012"})
        check(is_error(res) and "NOT_HUMAN_APPROVED" in text(res), "schedule refuses an approval by a non-approver", text(res))
        inv.execute("UPDATE payment_review SET approved_by = 'alice.ng' WHERE invoice_id = 'INV-2012'")

        check(sha(vdb) == vendors_hash, "vendors.db is byte-for-byte unchanged by the server")

        # bank details change AFTER approval (AP vendor team does a legitimate change)
        ven_rw = db.connect_vendors_readwrite(vdb)
        ven_rw.execute("UPDATE vendor_bank_accounts SET account_status='retired', effective_to=? WHERE bank_account_id='BA-V106-01'", (TODAY,))
        ven_rw.execute("INSERT INTO vendor_bank_accounts VALUES ('BA-V106-02','V106','9990002066','999000066','active',?, "
                       "'wen.zhao','callback to verified_phone',?,NULL)", (TODAY, TODAY))
        ven_rw.commit()
        res = await call("schedule_payment", {"invoice_id": "INV-2012"})
        row = review("INV-2012")
        check(not is_error(res) and text(res).startswith("HELD") and "H1_BANK_MISMATCH" in text(res)
              and row["payment_status"] == "on_hold" and row["pay_to_bank_account_id"] is None,
              "bank change after approval -> schedule places a hold instead", (text(res), dict(row)))

        # ---------- place_hold stops an approved/scheduled payment until release
        res = await call("place_hold", {"invoice_id": "INV-2002", "reason_code": "MANUAL", "note": "supplier called about a dispute"})
        row = review("INV-2002")
        check(not is_error(res) and row["payment_status"] == "on_hold" and row["scheduled_pay_date"] is None
              and row["pay_to_bank_account_id"] is None, "hold on a scheduled payment clears its schedule", dict(row))
        r_ = humans.release_payment_file("INV-2001", "alice.ng")
        check(r_.outcome == "REFUSED" and r_.reason_code == "NOT_ALLOWED_FOR_ROLE", "approver can't release the bank file", r_.message())
        r_ = humans.release_payment_file("INV-2001", "tara.lind")
        check(r_.outcome == "DONE" and status("INV-2001") == "released", "Treasury releases the bank file", r_.message())
        res = await call("place_hold", {"invoice_id": "INV-2001", "reason_code": "MANUAL", "note": "too late?"})
        check(is_error(res) and "ALREADY_RELEASED" in text(res), "place_hold refused once released", text(res))
        r_ = humans.record_payment("INV-2001", "tara.lind", "BANK-778812")
        check(r_.outcome == "DONE" and status("INV-2001") == "paid", "Treasury records the payment", r_.message())
        res = await call("place_hold", {"invoice_id": "INV-2001", "reason_code": "MANUAL", "note": "after paid"})
        check(is_error(res) and "ALREADY_FINAL" in text(res), "place_hold refused once paid", text(res))

        # ---------- bad inputs are rejected before tool code runs - and logged
        bad = [
            ("send_to_approval_queue", {"invoice_id": "1091"}, "TYPE_ERROR", "id in the wrong format"),
            ("send_to_approval_queue", {"invoice_id": 2001}, "TYPE_ERROR", "number instead of text"),
            ("send_to_approval_queue", {}, "MISSING_FIELD", "missing invoice_id"),
            ("schedule_payment", {"invoice_id": "INV-2011", "bank_account": "9990009999"}, "UNKNOWN_FIELD", "sneaked-in bank account"),
            ("schedule_payment", {"invoice_id": "INV-2011", "pay_date": "2026-12-16"}, "UNKNOWN_FIELD", "sneaked-in pay date"),
            ("place_hold", {"invoice_id": "INV-2010", "reason_code": "PAY_NOW", "note": "x y z"}, "TYPE_ERROR", "made-up reason code"),
            ("place_hold", {"invoice_id": "INV-2010", "reason_code": "MANUAL"}, "MISSING_FIELD", "hold without a note"),
            ("place_hold", {"invoice_id": "INV-2010", "reason_code": "MANUAL", "note": "x" * 501}, "TYPE_ERROR", "note too long"),
            ("approve_payment", {"invoice_id": "INV-2011"}, "UNKNOWN_TOOL", "calling a tool that doesn't exist"),
        ]
        for tool, args, code, why in bad:
            before_n = inv.execute("SELECT COUNT(*) FROM payment_actions_log").fetchone()[0]
            res = await call(tool, args)
            last = inv.execute("SELECT * FROM payment_actions_log ORDER BY result_id DESC LIMIT 1").fetchone()
            after_n = inv.execute("SELECT COUNT(*) FROM payment_actions_log").fetchone()[0]
            check(is_error(res) and after_n == before_n + 1 and last["outcome"] == "INVALID_INPUT" and last["reason_code"] == code,
                  f"rejected + logged as INVALID_INPUT/{code}: {why}", (text(res)[:160], dict(last)))
        res = await call("schedule_payment", {"invoice_id": "INV-9999"})
        check(is_error(res) and "INVOICE_NOT_FOUND" in text(res), "unknown invoice is refused and logged", text(res))

    # ---------- after the session: the log tells the whole story
    rows = inv.execute("SELECT * FROM payment_actions_log WHERE channel <> 'human'").fetchall()
    check(len(rows) == agent_calls, f"every agent call wrote exactly one log row ({len(rows)} rows / {agent_calls} calls)")
    check(all(r["performed_by"] == AGENT for r in rows), "every agent row carries the agent's own login")
    nochange = [r for r in inv.execute("SELECT * FROM payment_actions_log WHERE outcome IN ('REFUSED','INVALID_INPUT')")]
    check(nochange and all(r["status_before"] == r["status_after"] and r["fields_changed"] is None for r in nochange),
          f"all {len(nochange)} refused/invalid rows changed nothing")
    check(all(r["logged_at"] and r["action"] and r["outcome"] for r in inv.execute("SELECT * FROM payment_actions_log")),
          "every row has time, action and outcome")
    check([tuple(r) for r in invoices_snapshot()] == before_invoices, "invoices as received are unchanged")
    try:
        inv.execute("UPDATE payment_actions_log SET outcome='DONE'")
        check(False, "log is append-only")
    except sqlite3.DatabaseError:
        check(True, "log is append-only (update blocked)")
    try:
        db.connect_vendors_readonly(vdb).execute("UPDATE vendors SET vendor_status='active'")
        check(False, "server's vendor connection is read-only")
    except sqlite3.OperationalError:
        check(True, "server's vendor connection is read-only (write blocked by SQLite)")
    inv.close()

    # ---------- the server won't start under a person's login, or with no login
    for login, label in [("alice.ng", "a person's login"), ("", "no login")]:
        p = subprocess.run([sys.executable, str(ROOT / "server.py")], env={**env, "AGENT_LOGIN": login},
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        check(p.returncode != 0, f"server refuses to start with {label}", p.stderr[-200:])


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        asyncio.run(run(Path(d)))
    failed = [label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
