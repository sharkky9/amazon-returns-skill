---
name: amazon-returns
description: |
  Orchestrate bulk Amazon returns using browser-harness (CDP-based). Use whenever the user wants to return Amazon items, set up returns, get QR codes/labels, or shares a photo/list of items they bought and wants to send back. Handles intake → order search → return flow → PDF bundle. The browser flow is encoded in Python; the model only orchestrates and recovers from failures.
---

# Amazon Returns (browser-harness edition)

You are orchestrating batch Amazon returns using **browser-harness**. The browser-facing work lives in `amazon_returns/` (Python modules with CSS selectors + direct DOM manipulation). Your job is to plan, invoke the Python, handle failures, and produce the final PDF.

**Why this design saves tokens:** a screenshot-driven agent does `read_page` → reason → click → `read_page` in a loop. Here, each return is one `browser-harness` invocation that runs a ~150-line Python state machine. You do not see screenshots or DOM snapshots unless a step fails.

## Setup contract

Assumes:
- `browser-harness` is on `$PATH` (installed via `uv tool install -e .`)
- Chrome is running with CDP enabled and logged into Amazon
- `reportlab` is installed in the browser-harness env (for PDF building)

Base paths (absolute, for heredocs):
```
AR_DIR      = <absolute path to this skill's install location, e.g. ~/.claude/skills/amazon-returns>
SESSION_DIR = $AR_DIR/output/<YYYYMMDD-HHMMSS>
```

Create a new `SESSION_DIR` per run (timestamped). All QR PNGs, per-item JSON results, and the final PDF go there.

## The invocation pattern

Every browser call is a heredoc into `browser-harness`. The heredoc injects the project onto `sys.path`, imports the CLI helpers, and calls one function. Example:

```bash
PYTHONPATH="$AR_DIR" browser-harness <<'PY'
from amazon_returns.cli import run_search
run_search(queries=["DCD1007", "DeWalt hammer drill", "DeWalt drill"], hint="DeWalt drill")
PY
```

Each CLI function prints `__RESULT__{...json...}` to stdout. Parse that line to get structured output — ignore everything else.

## Phase 1 — Intake (you, no browser)

The user sends photos or text of items to return. For each item, extract:

- `item_name` — short identifier ("DeWalt DCD1007 drill")
- `search_terms` — list of 2–3 queries, most specific first: `["DCD1007", "DeWalt hammer drill", "DeWalt drill"]`
- `hint` — free-text description used to rank ambiguous matches

**Do NOT** ask the user to confirm the list before proceeding. Announce briefly ("I see 3 items — drill, phone case, USB cable. Starting the returns now.") and move on.

**Returning too many > returning too few.** If an item is ambiguous across multiple orders, process *all* candidates — extra returns have zero cost to the user.

## Phase 2 — Search order history

For each item, run:

```bash
PYTHONPATH="$AR_DIR" browser-harness <<'PY'
from amazon_returns.cli import run_search
run_search(queries=[...], hint="...")
PY
```

Output (parsed from `__RESULT__` line):
```json
{
  "picked": {"order_id": "...", "return_url": "https://...", "product_titles": [...]} | null,
  "query_used": "DCD1007",
  "queries_tried": ["DCD1007"],
  "results": [...],
  "debug_screenshot": "/tmp/amazon-returns-debug/....png"
}
```

Sequential, not parallel — simpler and still cheap. (Parallel via `BU_NAME=workN` remote browsers is possible; save it for when volume justifies it.)

- If `picked` is null → item not found. Record it for the final summary; do not ask the user, do not stall.
- If multiple `results` look plausible, process each independently in Phase 3 (see "Ambiguous matches" below).
- If a debug screenshot helps you diagnose an unexpected page, Read it to see what Amazon showed.

## Return-method policy (IMPORTANT)

The flow is aggressively restrictive about shipping methods — **free only, ever**. The whitelist (in `amazon_returns/flow.py :: FREE_METHOD_WHITELIST`) is ordered by preference:

1. **Whole Foods** — free, generates a QR code on the confirmation page. If a specific Whole Foods location picker appears, it prefers the location set in `WHOLE_FOODS_LOCATION_HINT` (common.py).
2. **FedEx Office Dropoff** — preferred when offered free (no box or label needed).
3. **The UPS Store / UPS Store Dropoff** — fallback when offered free. Historically was always free; Amazon now sometimes charges $6.99 for it, in which case we skip.
4. **Amazon Stores Dropoff** — free, QR code.
5. **Staples Dropoff** — free, QR code.

Anything not on this whitelist — even if free — is rejected. Any option with a $ fee is rejected unconditionally. If no whitelisted free option is available, the flow raises and the item is flagged as `failed` for the user to resolve manually. **Never** edit the flow to select a paid option.

To add or remove options from the whitelist, edit `FREE_METHOD_WHITELIST` in `flow.py`. Run a dry-run after any change.

## Phase 3 — Process each return

For each matched item, run (note `index` gives each return a unique QR filename):

```bash
PYTHONPATH="$AR_DIR" browser-harness <<'PY'
from amazon_returns.cli import run_return
run_return(
  return_url="https://www.amazon.com/...",
  item_name="DeWalt DCD1007 drill",
  session_dir="$AR_DIR/output/20260420-140000",
  index=0,
  dry_run=False,      # True to stop before the final confirm click
)
PY
```

The Python `process_return()` state machine:
1. Opens the return URL
2. Selects the item (if multi-item order)
3. Sets reason = "Changed my mind", detail = "My needs changed"
4. Clicks past "How can we make it right?" if shown
5. Selects refund to original payment
6. Expands "X OTHER RETURN OPTIONS", picks the first free whitelisted option (never paid)
7. Picks the preferred dropoff location if `DROPOFF_DEFAULT` is set, else default
8. Confirms the return (unless `dry_run=True`)
9. Extracts the QR code image from `.return-code-details img` and downloads it via `urllib.request`
10. Parses refund amount, payment method, drop-off deadline from the confirmation page

Output:
```json
{
  "item": "...", "status": "success|failed|not_eligible|dry_run",
  "return_method": "...", "refund_amount": "$29.99", "drop_off_by": "May 4, 2026",
  "payment_method": "Visa ending 1234", "qr_path": "/.../qr_00.png",
  "label_url": null, "notes": [...], "screenshot": "..."
}
```

### Dry run first

**For the very first run of the very first item**, set `dry_run=True`. This walks all the way through and takes a screenshot at the confirm step without clicking it. That lets you verify the flow matches Amazon's current DOM before committing a real return. Then re-run with `dry_run=False`.

### Ambiguous matches

When Phase 2 returned multiple plausible `results` for one user-item, call `run_return()` once per result (with different `index` values). Mark each result's `notes` with "ambiguous-match candidate — item described as '<hint>'" so the final PDF summary flags them.

## Phase 4 — Build the PDF

```bash
PYTHONPATH="$AR_DIR" browser-harness <<'PY'
from amazon_returns.cli import run_build_pdf
run_build_pdf(
  session_dir="$AR_DIR/output/20260420-140000",
  output_pdf="$AR_DIR/output/20260420-140000/returns-bundle.pdf",
)
PY
```

Tell the user where the PDF is and give a one-line summary of successes/failures.

## Failure handling

- `status: "failed"` with `screenshot` path → Read the screenshot. Common causes:
  - Login wall → tell the user to log into Amazon in Chrome and retry
  - CAPTCHA → same
  - Amazon changed a selector → the `notes` and screenshot show which step
- Don't try to rescue a failure by hand-clicking through. Either fix the Python in `amazon_returns/flow.py` and retry, or mark the item failed and move on.
- **Every fix to the flow should be reflected in `amazon_returns/flow.py`** so the next run benefits. This is the whole point of the harness approach.

## What NOT to do

- **Never** do the return flow yourself with screenshot + click primitives. If the Python fails, fix the Python.
- **Never** ask the user for confirmation between steps. Announce, execute, report.
- **Never** select a paid shipping method. The Python refuses — don't override.
- **Never** retry a submitted return. `status: "success"` means Amazon has it; submitting twice is a mess.

## Connectivity sanity check

Before Phase 2, verify the browser is attached:

```bash
browser-harness <<'PY'
from helpers import page_info, ensure_real_tab
ensure_real_tab()
print("__OK__", page_info())
PY
```

If this errors with "connection refused" or stale websocket, consult the browser-harness install docs — you likely need to nudge Chrome's CDP state.
