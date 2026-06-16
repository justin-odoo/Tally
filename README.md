Middleware: Tally → Odoo Sync (No Odoo addon)

Overview
- Browser-based local service that pulls from TallyPrime (Gateway 9000), validates/maps, and pushes to Odoo via JSON‑RPC.
- No Odoo module required; metadata is logged to chatter. Local SQLite stores GUID↔Odoo mappings and checkpoints.

Features
- Config UI: set Tally URL and Odoo credentials; encrypted local config; proxy and SSL verify toggles.
- Connection tests for Tally and Odoo.
- Manual syncs (idempotent via SQLite mappings):
	- Masters: Products (Stock Items), Partners, Pricelists, Locations (Godowns), Analytic Accounts (Cost Centres)
	- Commercial Docs: Sales Orders, Purchase Orders
	- Accounting: Invoices, Credit Notes, Debit Notes, Vendor Bills
	- Inventory Logistics: Delivery Notes, Receipt Notes
	- Treasury/GL: Receipts (Customer Inbound), Payments (Vendor Outbound), Journals (GL Entries)
- JSON‑RPC wrapper for Odoo and XML fetch from Tally (Gateway 9000) with robust parsing.
- Licensing hooks (Keygen-ready) with a placeholder validator.

Note
- The Sales sync endpoint now fetches Tally "Sales Order" vouchers and creates/updates Odoo Sales Orders. Customer invoices continue to sync from Tally "Sales" vouchers via the Invoices endpoint.
- When syncing Customer Invoices, if a Tally Sales voucher carries an Order Reference that matches the Odoo Sale Order field `x_studio_tally_order_no`, the app will: confirm the matching Sale Order, create the invoice from it, and auto-post the invoice. If no match is found, the invoice is created directly on `account.move` from the Tally lines.

Run (dev)
1) Install Python 3.11+
2) Create/activate a virtualenv (optional but recommended)
3) Install deps:
	- PowerShell
	  - `python -m pip install -r requirements.txt`
4) Start the app (either option):
	- Using the runner (binds to port 8077): `python run.py`
	- Or via uvicorn (explicit port): `uvicorn app.main:app --port 8077 --reload`
5) Open http://localhost:8077

Build (packaging outline)
- Windows EXE: PyInstaller `pyinstaller --onefile --name tally_odoo_mw run.py`
- Windows Service: wrap EXE with NSSM or create a service via `sc create` calling the EXE. (Provide service script later.)
- Linux systemd: create a unit file pointing to the binary; enable with `systemctl enable --now`.

Configuration & Storage
- Config is stored at `middleware/.data/config.json.enc` (Fernet-encrypted). A symmetric key is stored at `middleware/.data/secret.key` with 600 permissions.
- SQLite DB at `middleware/.data/state.db` stores mappings and checkpoints.

Security Notes
- Use HTTPS for Odoo if available. Credentials are encrypted at rest; avoid sharing the `.data` directory.

Licensing
- Hooks are provided in `app/licensing.py`. Integrate Keygen and enforce monthly/yearly SKUs with device binding.

Roadmap
- Add scheduler coverage for new entities (pickings, payments, journals) and realtime delta pulls.
- Chart of Accounts import and Ledger→Account mapping UI for 100% deterministic journal imports.
- Auto-update, richer UI with logs and dead-letter triage.

Manual Sync Endpoints (POST)
- /api/sync/products
- /api/sync/partners
- /api/sync/sales
- /api/sync/purchases
- /api/sync/pricelists
- /api/sync/invoices
- /api/sync/credit_notes
- /api/sync/debit_notes
- /api/sync/vendor_bills
- /api/sync/locations
- /api/sync/analytics
- /api/sync/delivery_notes
- /api/sync/receipt_notes
- /api/sync/receipts
- /api/sync/payments
- /api/sync/journals

Usage
1) Go to the UI (http://localhost:8077) and enter Tally URL (e.g., http://localhost:9000) and Odoo credentials; Save.
2) Test connections with the buttons.
3) Click the manual sync buttons for the data you want to import.
4) If something can’t be resolved, it’s recorded as a dead letter; fetch via GET /api/deadletters or check the UI (future enhancement).

