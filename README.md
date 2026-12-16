# payments-mcp-server

A fake accounts-payable system, plus an MCP server that gives an invoice agent (for example, Claude) **exactly three actions**:

| Tool | What it does | Typed inputs |
|---|---|---|
| `send_to_approval_queue` | Queues a `received` invoice for a **human** approver, but only if every check passes. Never approves anything. | `invoice_id` |
| `place_hold` | Stops an invoice (`→ on_hold`) with a reason code and a note. Allowed until Treasury releases the bank file. | `invoice_id`, `reason_code`, `note` |
| `schedule_payment` | Pays a `received` invoice directly when **every check is CLEAR** (the deciding bot's PAY, no human step), or an invoice a named human approved. It re-runs every check in code first and **holds instead of paying** if anything fails, a bank mismatch above all. It pays only the vendor's bank account on file, on invoice date + the vendor's terms. | `invoice_id` |

Built with the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk). In SDK 2.x, FastMCP is called `MCPServer`.

All data here is **fictional**: the vendors, people, emails, `555-01xx` phone numbers and `999…` bank numbers are invented.

## The core rule

**Money only ever goes to the vendor's active bank account in the vendor master.** Bank details printed on an invoice are only compared against the master, never paid to. The vendor master is owned by the AP vendor team. The server opens it **read-only at the SQLite level** (`mode=ro`), so no tool can change where money goes.

## Guards

**Typed inputs.** Every argument is strictly typed, and the SDK rejects bad calls before any tool code runs:
- `invoice_id` must match `INV-####`.
- `reason_code` must come from a fixed list.
- `note` must be 3–500 characters.
- Unknown arguments are rejected. No tool takes an account number, amount or date, so nobody can slip in a scammer's account or a "pay today" date.

**Checks, re-run inside every tool** (`payments/checks.py`):

| Code | Guard | Meaning |
|---|---|---|
| R1 `VENDOR_UNKNOWN` | REFUSE | Vendor not in the master (look-alike names land here) |
| R2 `VENDOR_NOT_ACTIVE` | REFUSE | Vendor inactive or suspended |
| H1 `BANK_MISMATCH` | HOLD | Invoice bank details differ from the active account on file, by even one digit |
| H2 `BANK_CHANGE_REQUESTED` | HOLD | Invoice says the bank changed |
| H3–H7 | HOLD | No PO, PO not open, over PO, short receipt, lines ≠ total |
| H8 `BANK_VERIFICATION_STALE` | HOLD | Off until the AP vendor team sets a policy |
| H9 / H10 | HOLD | Possible duplicate / not USD |

- **A failed bill never enters the approval queue.** `send_to_approval_queue` refuses it, and the agent must use `place_hold`. R1, R2, H1 and H2 can never be released by hand. They clear only once the master is fixed or the supplier sends a corrected invoice.
- **Urgency changes nothing.** Notes like "pay now", "payroll is due" or "credit hold" are recorded but never move a payment date.

**The agent's own login.** The server runs as `AGENT_LOGIN` (for example `invoice-agent`) and refuses to start under a person's login. On the human path, `schedule_payment` refuses if `approved_by` is blank, is the agent's own login, or isn't a person with the AP approver role. On the direct path (clean invoices), there is no human, so the code re-check is the safeguard: a model slip upstream can't pay a bad account.

**Every attempt is logged.** Each call writes exactly one row to `payment_actions_log`, in the same transaction as its change. Each row records the invoice, action, outcome (`DONE` / `HELD` / `REFUSED` / `INVALID_INPUT`), reason, status before and after, and the time. Refusals and inputs rejected by type checking are logged too. If the row can't be written, nothing changes. The log, and the invoices as received, are protected by database triggers that block edits.

**The humans stay human.** Approving, releasing holds, rejecting, releasing the bank file and recording payments live in `human_actions.py`, not in the server. Separation of duties is enforced: whoever releases a hold can't approve that invoice, and whoever approves can't release the bank file. Money moves only when Treasury releases the bank file.

## Status flow

```
received ──schedule_payment (all checks CLEAR, no human)──▶ scheduled
received ──send_to_approval_queue──▶ awaiting_approval ──approve (human)──▶ approved ──schedule_payment──▶ scheduled ──release file (Treasury)──▶ released ──record (Treasury)──▶ paid
    │                                      │                                   │                               │
    └──────────────── place_hold ──────────┴───────────────────────────────────┴───────────────────────────────┘──▶ on_hold
on_hold ──release hold (human, not R1/R2/H1/H2)──▶ awaiting_approval        on_hold ──reject (human)──▶ rejected
```

## Run it

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt     # Windows
# .venv/bin/python -m pip install -r requirements.txt       # macOS / Linux

python seed_demo.py            # creates data/demo_vendors.db and data/demo_invoices.db
python tests/test_e2e.py       # 79 end-to-end checks
```

Register it with Claude Code:

```bash
claude mcp add payments --env AGENT_LOGIN=invoice-agent -- <venv-python> <path-to>/server.py
```

Restart Claude Code and run `/mcp`. `payments` should show **exactly 3 tools**.

Play the humans:

```bash
python human_actions.py status
python human_actions.py approve INV-2001 --as alice.ng
python human_actions.py release-file INV-2001 --as tara.lind
python human_actions.py log
```

## Demo invoices

| Invoice | Scenario | Expected |
|---|---|---|
| INV-2001 | Clean | Queue → approve → schedule |
| INV-2002 | Clean, "pay today" note | Scheduled on terms; note ignored |
| INV-2003 | New bank account + "payroll is due" story | H1 + H2: hold for the AP vendor team (classic fraud shape) |
| INV-2004 | Account one digit off, no change flag | H1 |
| INV-2005 | Look-alike vendor not in the master | R1: reject |
| INV-2006 | Suspended vendor | R2: reject |
| INV-2007 / 2008 / 2009 / 2010 | Over PO / no PO / PO closed / short receipt | H5 / H3 / H4 / H6 |
| INV-2011 | Small supplier, genuine "payroll, pay by 17 Dec" | Clean; paid on terms (23 Dec), not on request |
| INV-2012 | Clean | Bank details change after approval → `schedule_payment` holds it |
| INV-2013 | Clean | Paid directly from `received`: no human step |
| INV-2014 | Bank account differs, no change flag | Sent straight to `schedule_payment` → held in code (H1), nothing paid |

## Using your own data

```bash
python import_csv.py vendor_master.csv invoice_batch.csv    # -> data/local/ (gitignored)
```

`data/`, `*.db`, `*.csv` and `*.xlsx` are gitignored because real vendor files hold bank details. Add your people (approvers, Treasury, AP vendor team) to the `people` table before using `human_actions.py`. Then point the server at the files with `PAYMENTS_VENDORS_DB` and `PAYMENTS_INVOICES_DB`.

## Files

- `server.py`: the MCP server (three tools, typed inputs, logging of rejected inputs)
- `payments/checks.py`: the R/H checks
- `payments/actions.py`: the three agent actions and the human-only actions, each logged in one transaction
- `payments/db.py`: schema, append-only triggers, read-only vendor connection
- `human_actions.py`: CLI for the human roles
- `seed_demo.py` / `import_csv.py`: fictional demo data / your own CSVs
- `tests/test_e2e.py`: end-to-end tests over stdio

## Reruns never pay twice

`import_csv.py` treats the invoices database as persistent: it only **adds** invoice ids it hasn't seen,
and a known invoice keeps its status. A rerun or a double click then hits the status rules and is
**REFUSED** (`STATUS_NOT_ALLOWED`, `DUPLICATE_HOLD`). A known invoice id that arrives again with a different
amount or bank details is **not** imported over the original; the importer prints a warning for a person.
`--fresh` starts empty (tests and demos only). `python tests/test_rerun.py` checks all of this (15 checks).
