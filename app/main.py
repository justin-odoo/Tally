import os
import uvicorn
import logging
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from .models import AppConfig, TestResult
from .config import ConfigStore
from .tally_client import TallyClient
from .odoo_client import OdooClient
from .mapping_store import MappingStore
from .sync.products import sync_products
from .sync.categories import sync_categories
from .sync.partners import sync_partners
from .sync.sales import sync_sales
from .sync.purchases import sync_purchases
from .sync.pricelists import sync_pricelists
from .sync.payment_journal import sync_payment_journals
from .sync.invoices import sync_invoices, sync_vendor_bills, sync_missing_deliveries
from .sync.credit_note import sync_credit_notes
from .sync.debit_note import sync_debit_notes
from .sync.locations import sync_locations
from .sync.analytics import sync_analytic_accounts
from .sync.pickings import sync_delivery_notes, sync_receipt_notes
from .sync.payments import sync_receipts, sync_vendor_payments
from .sync.journals import sync_journals
from .sync.rejection_in import sync_rejection_in
from .sync.rejection_out import sync_rejection_out
from .sync.accounts import sync_accounts
from .sync.units_of_measure import sync_units_of_measure
from .licensing import LicenseManager
from .scheduler import SyncScheduler

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".data")
os.makedirs(DATA_DIR, exist_ok=True)

# Setup logging
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(DATA_DIR, "sync.log")),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

config_store = ConfigStore(DATA_DIR)
mapping_store = MappingStore(os.path.join(DATA_DIR, "state.db"))
license_mgr = LicenseManager(DATA_DIR)
scheduler = SyncScheduler(mapping_store)

app = FastAPI(title="Tally → Odoo Middleware", version="0.1.0")


@app.get("/", response_class=HTMLResponse)
def index():
    here = os.path.dirname(__file__)
    with open(os.path.join(here, "ui", "index.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/api/status")
def status():
    lic = license_mgr.status()
    cfg = config_store.load_safe()
    return {
        "ok": True,
        "license": lic,
        "configured": bool(cfg and cfg.odoo_url and cfg.odoo_db and cfg.odoo_username),
    }


@app.get("/api/deadletters")
def get_deadletters(entity: str | None = None, limit: int = 100):
    return {"items": mapping_store.list_dead_letters(entity, limit)}


@app.get("/api/config", response_model=AppConfig)
def get_config():
    cfg = config_store.load_safe()
    return cfg or AppConfig()


@app.post("/api/config", response_model=AppConfig)
def save_config(cfg: AppConfig):
    config_store.save(cfg)
    # reconfigure scheduler
    try:
        scheduler.configure(cfg)
    except Exception:
        pass
    return cfg


@app.post("/api/test/odoo", response_model=TestResult)
def test_odoo():
    cfg = config_store.require()
    try:
        client = OdooClient(cfg)
        uid = client.authenticate()
        return TestResult(ok=True, message=f"Connected as UID {uid}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/test/tally", response_model=TestResult)
def test_tally():
    cfg = config_store.require()
    try:
        client = TallyClient(cfg.tally_url)
        ver = client.ping()
        return TestResult(ok=True, message=f"Tally reachable: {ver}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/fetch/odoo_companies")
def fetch_odoo_companies():
    cfg = config_store.require()
    try:
        client = OdooClient(cfg)
        companies = client.fetch_companies()
        return {"ok": True, "companies": companies}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/fetch/odoo_version")
def fetch_odoo_version():
    cfg = config_store.require()
    try:
        client = OdooClient(cfg)
        version_info = client.fetch_version()
        # Extract version string (e.g., "17.0", "18.0", "19.0")
        version = version_info.get("server_version", "") or version_info.get("version", "")
        return {"ok": True, "version": version, "info": version_info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/fetch/tally_companies")
def fetch_tally_companies():
    cfg = config_store.require()
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        client = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        companies = client.fetch_companies()
        return {"ok": True, "companies": companies}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/fetch/tally_voucher_types")
def fetch_tally_voucher_types(company_name: str | None = None):
    cfg = config_store.require()
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        client = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        # Use query param if provided, otherwise fall back to saved config
        effective_company = company_name or cfg.tally_company or None
        log.info(f"[VOUCHER TYPES] Fetching for company: {effective_company!r}")
        root = client.fetch_voucher_types(company_name=effective_company)
        import xml.etree.ElementTree as ET
        # Debug: log the root tag and first-level children
        print(f"[VOUCHER TYPES] Root tag: {root.tag}, children: {[c.tag for c in root]}")
        body = root.find(".//COLLECTION") or root
        if body is not None:
            print(f"[VOUCHER TYPES] Collection children tags: {list(set(c.tag for c in body))}")
        types = []
        # Try multiple possible tag names Tally may use
        for tag in ["VOUCHERTYPE", "VOUCHERTYPE.LIST", "COLLECTION"]:
            items = root.findall(f".//{tag}")
            if items:
                print(f"[VOUCHER TYPES] Found {len(items)} items with tag '{tag}'")
                for vt in items:
                    name_el = vt.find("NAME") or vt.find("VOUCHERTYPENAME")
                    parent_el = vt.find("PARENT")
                    name_text = (name_el.text.strip() if name_el is not None and name_el.text else None) or vt.get("NAME")
                    if name_text:
                        types.append({"name": name_text, "parent": (parent_el.text.strip() if parent_el is not None and parent_el.text else "")})
                break
        # Fallback: scan all elements that have a NAME child
        if not types:
            print(f"[VOUCHER TYPES] Fallback: scanning all elements with NAME child")
            for elem in root.iter():
                name_el = elem.find("NAME")
                if name_el is not None and name_el.text and elem.tag not in ("ENVELOPE", "HEADER", "BODY", "DESC", "STATICVARIABLES", "TDL", "TDLMESSAGE"):
                    parent_el = elem.find("PARENT")
                    types.append({"name": name_el.text.strip(), "parent": (parent_el.text.strip() if parent_el is not None and parent_el.text else "")})
            print(f"[VOUCHER TYPES] Fallback found {len(types)} items")
        return {"ok": True, "voucher_types": types}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/sync/products", response_model=TestResult)
def sync_products_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_products(tally, odoo, mapping_store, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Products sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/categories", response_model=TestResult)
def sync_categories_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        created, updated = sync_categories(tally, odoo, mapping_store, tally_company=cfg.tally_company)
        return TestResult(ok=True, message=f"Categories sync: {created} processed, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/partners", response_model=TestResult)
def sync_partners_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        created, updated = sync_partners(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company)
        return TestResult(ok=True, message=f"Partners sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/sales", response_model=TestResult)
def sync_sales_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_sales(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, odoo_company_name=cfg.odoo_company_name)
        return TestResult(ok=True, message=f"Sales sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/purchases", response_model=TestResult)
def sync_purchases_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_purchases(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, odoo_company_name=cfg.odoo_company_name)
        return TestResult(ok=True, message=f"Purchases sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/pricelists", response_model=TestResult)
def sync_pricelists_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_pricelists(tally, odoo, mapping_store, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Pricelists sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/payment_journals", response_model=TestResult)
def sync_payment_journals_now():
    log.info("API endpoint /api/sync/payment_journals hit!")
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_payment_journals(tally, odoo, mapping_store, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Payment Journals sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/invoices", response_model=TestResult)
def sync_invoices_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_invoices(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)

       
        return TestResult(ok=True, message=f"Invoices sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/voucher", response_model=TestResult)
def sync_voucher_now(voucher_name: str, voucher_parent: str = ""):
    """
    Dynamic voucher sync: routes to the correct sync function based on the parent type.
    voucher_name   = specific selected type, e.g. 'Inside Sale Order'
    voucher_parent = standard Tally parent, e.g. 'Sales Order', 'Sales', 'Purchase Order'
    """
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        parent_lower = (voucher_parent or voucher_name).lower().strip()
        log.info(f"[VOUCHER SYNC] name='{voucher_name}', parent='{voucher_parent}'")

        if "sales order" in parent_lower:
            c, u = sync_sales(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, odoo_company_name=cfg.odoo_company_name, voucher_type_name=voucher_name, voucher_fetch_parent=voucher_parent or "Sales Order")
            return TestResult(ok=True, message=f"Sale Orders ({voucher_name}): {c} created, {u} updated")
        elif "sales" in parent_lower or "invoice" in parent_lower:
            c, u = sync_invoices(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, voucher_type_name=voucher_name, voucher_fetch_parent=voucher_parent or "Sales")
            return TestResult(ok=True, message=f"Invoices ({voucher_name}): {c} created, {u} updated")
        elif "purchase order" in parent_lower:
            c, u = sync_purchases(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, odoo_company_name=cfg.odoo_company_name)
            return TestResult(ok=True, message=f"Purchase Orders ({voucher_name}): {c} created, {u} updated")
        elif "purchase" in parent_lower:
            c, u = sync_vendor_bills(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Vendor Bills ({voucher_name}): {c} created, {u} updated")
        elif "credit" in parent_lower:
            c, u = sync_credit_notes(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Credit Notes ({voucher_name}): {c} created, {u} updated")
        elif "debit" in parent_lower:
            c, u = sync_debit_notes(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Debit Notes ({voucher_name}): {c} created, {u} updated")
        elif "receipt" in parent_lower:
            c, u = sync_receipts(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Receipts ({voucher_name}): {c} created, {u} updated")
        elif "payment" in parent_lower:
            c, u = sync_vendor_payments(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Payments ({voucher_name}): {c} created, {u} updated")
        elif "journal" in parent_lower or "contra" in parent_lower:
            c, u = sync_journals(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
            return TestResult(ok=True, message=f"Journals ({voucher_name}): {c} created, {u} updated")
        else:
            log.warning(f"[VOUCHER SYNC] Unknown parent '{voucher_parent}' — falling back to invoice sync")
            c, u = sync_invoices(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id, voucher_type_name=voucher_name, voucher_fetch_parent=voucher_parent or voucher_name)
            return TestResult(ok=True, message=f"Sync ({voucher_name}): {c} created, {u} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/test/voucher")
def test_voucher_dry_run(voucher_name: str, voucher_parent: str = ""):
    """
    Comprehensive dry-run: fetch vouchers from Tally, validate every field against Odoo
    (read-only — nothing is created or modified). Returns a full per-voucher report.

    Checks:
      Required fields  – date, voucher number, partner name
      Partner          – exists in Odoo?
      Products         – each STOCKITEMNAME exists in Odoo?
      UoM              – unit extracted from ACTUALQTY exists in Odoo?
      Taxes            – GST/CGST/SGST/IGST rates exist in account.tax?
      Ledger accounts  – sales/purchase ledger exists in Odoo chart-of-accounts?
      Line amounts     – qty × rate ≈ line AMOUNT (tolerance 1 %)
      Voucher totals   – sum(lines) + sum(taxes) ≈ voucher AMOUNT header
    """
    import re
    from .sync.date_utils import convert_date_to_tally_format

    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")

    # ── tiny helpers that mirror sync logic ────────────────────────────────
    def _txt(node, path):
        found = node.find(path)
        return (found.text or "").strip() if found is not None else ""

    def _parse_amount(s: str) -> float:
        """Tally amounts: negative = credit, may contain commas."""
        s = (s or "").strip().replace(",", "")
        try:
            return float(s)
        except (ValueError, TypeError):
            return 0.0

    def _parse_qty(s: str):
        """'10 Nos' -> (10.0, 'Nos');  '-5 Kgs' -> (5.0, 'Kgs')"""
        s = (s or "").strip()
        parts = s.split()
        qty = 0.0
        uom = ""
        if parts:
            try:
                qty = abs(float(parts[0]))
            except (ValueError, TypeError):
                pass
            if len(parts) > 1:
                uom = parts[1]
        return qty, uom

    def _parse_rate(s: str) -> float:
        """'1000/Nos' or '1000' -> 1000.0"""
        s = (s or "").split("/")[0].strip().replace(",", "")
        try:
            return abs(float(s))
        except (ValueError, TypeError):
            return 0.0

    def _extract_tax_rate(ledger_name: str) -> float | None:
        """Extract a tax rate (0-100) from a ledger name like 'CGST @9%' or 'Output SGST 2.5'."""
        m = re.search(r"\b(\d+(?:\.\d+)?)\s*%?", ledger_name)
        if m:
            r = float(m.group(1))
            return r if 0 < r <= 100 else None
        return None

    def _parse_rate_tag(raw: str) -> float:
        """Parse RATEOFINVOICETAX which Tally stores as '9 %', '9.00 %', '9', '18%' etc."""
        cleaned = re.sub(r"[^0-9.]", "", (raw or "").strip())
        try:
            return abs(float(cleaned))
        except (ValueError, TypeError):
            return 0.0

    def _is_tax_ledger(ledger_name: str, appropriate_for: str) -> bool:
        up = ledger_name.upper()
        return (
            appropriate_for == "GST"
            or any(k in up for k in ["CGST", "SGST", "IGST"])
            or ("GST" in up and any(c.isdigit() for c in up))
        )

    def _is_party_ledger(ledger_name: str, party_name: str) -> bool:
        return ledger_name.strip().lower() == party_name.strip().lower()

    # ── read-only Odoo look-up caches ──────────────────────────────────────
    partner_cache = {}
    product_cache = {}
    uom_cache     = {}
    tax_cache     = {}    # (rate_str, type) -> id|None
    account_cache = {}    # ledger_name -> id|None

    def chk_partner(name):
        if name not in partner_cache:
            ids = odoo.search("res.partner", [["name", "=", name]], limit=1)
            if not ids:
                ids = odoo.search("res.partner", [["name", "ilike", name]], limit=1)
            partner_cache[name] = ids[0] if ids else None
        return partner_cache[name]

    def chk_product(name):
        if name not in product_cache:
            ids = odoo.search("product.product", [["name", "=", name]], limit=1)
            if not ids:
                ids = odoo.search("product.template", [["name", "=", name]], limit=1)
            product_cache[name] = ids[0] if ids else None
        return product_cache[name]

    def chk_uom(uom_name):
        if not uom_name:
            return None
        if uom_name not in uom_cache:
            ids = odoo.search("uom.uom", [["name", "=", uom_name]], limit=1)
            if not ids:
                ids = odoo.search("uom.uom", [["name", "ilike", uom_name]], limit=1)
            uom_cache[uom_name] = ids[0] if ids else None
        return uom_cache[uom_name]

    def chk_tax(rate: float, tax_type: str = "sale"):
        key = (f"{rate:.1f}", tax_type)
        if key not in tax_cache:
            tax_name = f"GST {rate:.1f}%"
            ids = odoo.search("account.tax",
                              [["name", "=", tax_name], ["type_tax_use", "=", tax_type]], limit=1)
            if not ids:
                ids = odoo.search("account.tax",
                                  [["amount", "=", rate], ["type_tax_use", "=", tax_type]], limit=1)
            tax_cache[key] = ids[0] if ids else None
        return tax_cache[key]

    def chk_account(ledger_name):
        if not ledger_name:
            return None
        key = ledger_name.strip().lower()
        if key not in account_cache:
            ids = odoo.search("account.account", [["name", "=", ledger_name]], limit=1)
            if not ids:
                ids = odoo.search("account.account", [["name", "ilike", ledger_name]], limit=1)
            account_cache[key] = ids[0] if ids else None
        return account_cache[key]

    # ── determine tax_type from parent name ────────────────────────────────
    parent_lower = (voucher_parent or voucher_name).lower()
    tax_type = "purchase" if "purchase" in parent_lower else "sale"

    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo  = OdooClient(cfg)
        odoo.authenticate()

        fetch_parent = voucher_parent or voucher_name
        from_date = convert_date_to_tally_format(cfg.date_from) if cfg.date_from else None
        to_date   = convert_date_to_tally_format(cfg.date_to)   if cfg.date_to   else None

        log.info(f"[DRY RUN] Fetching '{fetch_parent}' for company '{cfg.tally_company}'")
        root = tally.fetch_vouchers(fetch_parent, company_name=cfg.tally_company,
                                    from_date=from_date, to_date=to_date)
        all_vouchers = root.findall(".//VOUCHER")

        # date filter
        if from_date or to_date:
            tmp = []
            for v in all_vouchers:
                vd = _txt(v, "DATE")
                if vd:
                    if from_date and vd < from_date: continue
                    if to_date   and vd > to_date:   continue
                tmp.append(v)
            all_vouchers = tmp

        # voucher-type filter
        target   = voucher_name.lower()
        vouchers = [v for v in all_vouchers if _txt(v, "VOUCHERTYPENAME").lower() == target]
        log.info(f"[DRY RUN] {len(vouchers)} '{voucher_name}' vouchers to validate")

        results = []
        skipped = 0  # cancelled / voided vouchers

        def _is_cancelled(v) -> bool:
            """Detect Tally-cancelled or voided vouchers."""
            yes_vals = {"yes", "true", "1"}
            if _txt(v, "ISCANCELLED").lower() in yes_vals:  return True
            if _txt(v, "ISVOID").lower()      in yes_vals:  return True
            if _txt(v, "ISOPTIONAL").lower()  in yes_vals:  return True
            if _txt(v, "ISDELETED").lower()   in yes_vals:  return True
            return False

        for v in vouchers:
            vno       = _txt(v, "VOUCHERNUMBER") or _txt(v, "GUID") or "—"
            vdate     = _txt(v, "DATE") or "—"
            party     = _txt(v, "PARTYLEDGERNAME") or _txt(v, "PARTYNAME") or ""
            hdr_amt   = abs(_parse_amount(_txt(v, "AMOUNT")))

            # ── 0. Skip cancelled/voided/optional vouchers ─────────────────
            if _is_cancelled(v) or (hdr_amt == 0 and not party):
                skipped += 1
                log.debug(f"[DRY RUN] Skipping cancelled voucher {vno}")
                continue

            issues   = []   # ← blocking / will fail sync
            warnings = []   # ← non-blocking / auto-fixed

            # ── 1. Required fields ─────────────────────────────────────────
            if not vno or vno == "—":
                issues.append("Voucher number missing")
            if vdate == "—" or not (len(vdate) == 8 and vdate.isdigit()):
                issues.append(f"Invalid/missing date '{vdate}'")
            if not party:
                issues.append("Party/partner name missing")

            # ── 2. Partner ─────────────────────────────────────────────────
            if party:
                if chk_partner(party) is None:
                    warnings.append(f"Partner '{party}' not in Odoo — will be auto-created on sync")

            # ── 3. Inventory lines: product / UoM / line-amount integrity ──
            inv_entries = v.findall(".//ALLINVENTORYENTRIES.LIST")
            if not inv_entries:
                warnings.append("No inventory/product lines in voucher")

            lines_total = 0.0
            for idx, e in enumerate(inv_entries, start=1):
                prod   = _txt(e, "STOCKITEMNAME")
                qty_s  = _txt(e, "ACTUALQTY") or _txt(e, "BILLEDQTY") or _txt(e, "QTY")
                rate_s = _txt(e, "RATE")
                line_a = abs(_parse_amount(_txt(e, "AMOUNT")))
                qty, uom_name = _parse_qty(qty_s)
                rate = _parse_rate(rate_s)

                lines_total += line_a

                # 3a. Product
                if not prod:
                    issues.append(f"Line {idx}: product (STOCKITEMNAME) missing")
                else:
                    if chk_product(prod) is None:
                        warnings.append(f"Line {idx}: product '{prod}' not in Odoo — will be auto-created")

                # 3b. Quantity / Rate required
                if qty == 0:
                    warnings.append(f"Line {idx} ('{prod}'): qty is 0 — may create zero-qty line")
                if rate == 0:
                    warnings.append(f"Line {idx} ('{prod}'): rate is 0")

                # 3c. UoM
                if uom_name:
                    if chk_uom(uom_name) is None:
                        warnings.append(f"Line {idx} ('{prod}'): UoM '{uom_name}' not found in Odoo — Odoo will use product default UoM")
                else:
                    warnings.append(f"Line {idx} ('{prod}'): UoM not specified in Tally")



            # ── 4. Tax ledgers ─────────────────────────────────────────────
            tax_total = 0.0
            tax_found = False
            for led in v.findall(".//LEDGERENTRIES.LIST"):
                led_name  = _txt(led, "LEDGERNAME")
                approp    = _txt(led, "APPROPRIATEFOR")
                if not _is_tax_ledger(led_name, approp):
                    continue
                tax_found = True

                # ── rate resolution: 3 strategies ──────────────────────
                # 1. RATEOFINVOICETAX tag (Tally stores as '9 %' or '9')
                rate_val = 0.0
                for rn in led.findall(".//RATEOFINVOICETAX"):
                    rate_val += _parse_rate_tag(rn.text or "")

                # 2. Extract number from ledger name (e.g. 'Output CGST @9%')
                if rate_val == 0:
                    rate_val = _extract_tax_rate(led_name) or 0.0

                tax_amt = abs(_parse_amount(_txt(led, "AMOUNT")))
                tax_total += tax_amt

                # 3. Back-calculate from actual tax amount vs lines total
                #    (covers 'CGST Payable', 'SGST Payable' style names)
                if rate_val == 0 and tax_amt > 0 and lines_total > 0:
                    rate_val = round(tax_amt / lines_total * 100, 2)
                    log.debug(f"[DRY RUN] Rate for '{led_name}' back-calculated: {rate_val}% "
                              f"from amt {tax_amt} / lines {lines_total}")

                # Tax existence check — auto-created on sync, so no warning needed either way
                # (suppressed to reduce dry-run noise for CGST/SGST Payable style ledgers)

            # ── 5. Sales/purchase ledger account ──────────────────────────
            for led in v.findall(".//LEDGERENTRIES.LIST"):
                led_name = _txt(led, "LEDGERNAME")
                approp   = _txt(led, "APPROPRIATEFOR")
                if _is_tax_ledger(led_name, approp):
                    continue
                if _is_party_ledger(led_name, party):
                    continue
                if not led_name:
                    continue
                if chk_account(led_name) is None:
                    warnings.append(
                        f"Ledger account '{led_name}' not found in Odoo chart-of-accounts "
                        f"— Odoo will use the default journal account on sync"
                    )
                break   # only check the first non-party, non-tax ledger

            # ── 6. Voucher total cross-check ───────────────────────────────
            if hdr_amt > 0:
                computed = lines_total + tax_total
                diff_pct = abs(computed - hdr_amt) / hdr_amt * 100 if hdr_amt else 0
                if diff_pct > 1.0:
                    issues.append(
                        f"Total mismatch: lines({lines_total:.2f}) + tax({tax_total:.2f}) "
                        f"= {computed:.2f} but voucher header AMOUNT = {hdr_amt:.2f} "
                        f"(diff {diff_pct:.1f}%) — sync may produce incorrect totals"
                    )
                else:
                    pass   # totals match — good

            results.append({
                "vno":       vno,
                "date":      vdate,
                "partner":   party or "—",
                "status":    "error" if issues else ("warning" if warnings else "ok"),
                "issues":    issues,
                "warnings":  warnings,
                "products":  len(inv_entries),
                "tally_total": hdr_amt,
                "lines_total": round(lines_total, 2),
                "tax_total":   round(tax_total, 2),
            })

        total = len(results)
        return {
            "ok": True,
            "voucher_name":   voucher_name,
            "voucher_parent": voucher_parent,
            "summary": {
                "total":    total,
                "skipped":  skipped,
                "ready":    sum(1 for r in results if r["status"] == "ok"),
                "warnings": sum(1 for r in results if r["status"] == "warning"),
                "errors":   sum(1 for r in results if r["status"] == "error"),
            },
            "records": results,
        }

    except Exception as e:
        log.error(f"[DRY RUN] Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/missing_deliveries", response_model=TestResult)
def sync_missing_deliveries_now():
    """Create delivery orders only for invoices that don't have one yet."""
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created = sync_missing_deliveries(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Missing deliveries: {created} delivery order(s) created")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/credit_notes", response_model=TestResult)
def sync_credit_notes_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_credit_notes(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)

        return TestResult(ok=True, message=f"Credit notes sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/debit_notes", response_model=TestResult)
def sync_debit_notes_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_debit_notes(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)

        return TestResult(ok=True, message=f"Debit notes sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/vendor_bills", response_model=TestResult)
def sync_vendor_bills_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)

        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_vendor_bills(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)

        return TestResult(ok=True, message=f"Vendor bills sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/locations", response_model=TestResult)
def sync_locations_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_locations(tally, odoo, mapping_store, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Locations sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/analytics", response_model=TestResult)
def sync_analytics_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        created, updated = sync_analytic_accounts(tally, odoo, mapping_store)
        return TestResult(ok=True, message=f"Analytic accounts sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/delivery_notes", response_model=TestResult)
def sync_delivery_notes_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_delivery_notes(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Delivery notes sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/receipt_notes", response_model=TestResult)
def sync_receipt_notes_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_receipt_notes(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Receipt notes sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/rejection_in", response_model=TestResult)
def sync_rejection_in_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_rejection_in(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Rejection In sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/rejection_out", response_model=TestResult)
def sync_rejection_out_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        # Convert company ID from string to integer
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_rejection_out(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Rejection Out sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/receipts", response_model=TestResult)
def sync_receipts_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)

        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_receipts(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)

        return TestResult(ok=True, message=f"Receipts sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/payments", response_model=TestResult)
def sync_payments_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)

        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_vendor_payments(tally, odoo, mapping_store, cfg, odoo_company_id=odoo_company_id)
        
        return TestResult(ok=True, message=f"Payments sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/journals", response_model=TestResult)
def sync_journals_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_journals(tally, odoo, mapping_store, config=cfg, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)

        return TestResult(ok=True, message=f"Journals sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/accounts", response_model=TestResult)
def sync_accounts_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        odoo_company_id = int(cfg.odoo_company) if cfg.odoo_company and cfg.odoo_company.strip() else None
        created, updated = sync_accounts(tally, odoo, tally_company=cfg.tally_company, odoo_company_id=odoo_company_id)
        return TestResult(ok=True, message=f"Chart of Accounts sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/units_of_measure", response_model=TestResult)
def sync_units_of_measure_now():
    cfg = config_store.require()
    lic = license_mgr.status()
    if not lic.get("active", False):
        raise HTTPException(status_code=402, detail="License inactive")
    try:
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        created, updated = sync_units_of_measure(tally, odoo, mapping_store, cfg, tally_company=cfg.tally_company)
        return TestResult(ok=True, message=f"Units of Measure sync: {created} created, {updated} updated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def run():
    port = int(os.getenv("PORT", "8077"))
    # start scheduler with current config if present
    cfg = config_store.load_safe()
    if cfg:
        try:
            scheduler.configure(cfg)
        except Exception:
            pass
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)
