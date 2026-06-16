import re
from datetime import datetime
from typing import Tuple, List, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format


def _txt(node, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None else ""


def _parse_qty(val: str) -> float:
    if not val:
        return 0.0
    try:
        return float(str(val).split()[0])
    except Exception:
        return 0.0


def _parse_rate(s: str) -> float:
    """
    Parse rate from Tally string.
    Tally stores rates like '12.50/Nos' or just '12.50'.
    """
    if not s:
        return 0.0
    # Remove any unit suffix (e.g., '/Nos', '/Kgs')
    s = s.split("/")[0].strip()
    try:
        return abs(float(s.replace(",", "")))
    except (ValueError, AttributeError):
        return 0.0


def _debug_inventory_entry_tax(entry, prod_name: str = "") -> None:
    """
    Debug helper: Print ALL available fields in an inventory entry.
    Helps understand the Tally XML structure.
    """
    if not prod_name:
        prod_name = _txt(entry, "STOCKITEMNAME")
    
    print(f"\n[DEBUG TAX] ===== Complete XML structure for '{prod_name}' =====")
    
    # Print all child elements
    def print_tree(node, level=0):
        indent = "  " * level
        tag = node.tag
        text = node.text.strip() if node.text and node.text.strip() else ""
        if text:
            print(f"{indent}{tag}: {text[:100]}")
        else:
            print(f"{indent}{tag}")
        for child in node:
            print_tree(child, level + 1)
    
    print_tree(entry)
    print(f"[DEBUG TAX] ===== End XML structure =====\n")
    # 5. Check TAXRATE
    taxrate = entry.find(".//TAXRATE")
    print(f"[DEBUG TAX] TAXRATE: {taxrate.text if taxrate is not None else 'None'}")
    
    print(f"[DEBUG TAX] ===== End tax structure analysis =====\n")


def _extract_line_tax_rate(entry) -> Optional[float]:
    """
    Extract tax rate from an inventory entry's detailed view.
    Specifically handles CGST + SGST combination from RATEDETAILS.
    
    Tally stores tax information in RATEDETAILS.LIST entries with:
    - GSTRATEDUTYHEAD: "CGST", "SGST/UTGST", "IGST", etc.
    - GSTRATE: the actual rate value
    
    For GST (India):
    - Priority 1: CGST + SGST rates (intra-state GST)
    - Priority 2: IGST rate (inter-state GST)  
    - Priority 3: Any other rates
    
    Returns: Combined tax rate (e.g., CGST 2.5% + SGST 2.5% = 5%)
    """
    import logging
    logger = logging.getLogger(__name__)
    
    prod_name = _txt(entry, "STOCKITEMNAME")
    
    # Priority 1: RATEDETAILS.LIST - Extract CGST and SGST separately (intra-state GST)
    rate_details_list = entry.findall(".//RATEDETAILS.LIST")
    
    if not rate_details_list:
        # Try without LIST suffix
        rate_details_list = entry.findall(".//RATEDETAILS")
    
    if rate_details_list:
        # First pass: Look for CGST + SGST (intra-state)
        cgst_rate = 0.0
        sgst_rate = 0.0
        igst_rate = 0.0
        
        for rate_detail in rate_details_list:
            duty_head = _txt(rate_detail, "GSTRATEDUTYHEAD")
            gst_rate_text = _txt(rate_detail, "GSTRATE")
            
            if duty_head and gst_rate_text:
                try:
                    rate_val = float(gst_rate_text.strip())
                    logger.debug(f"[TAX DEBUG] Parsed rate: duty_head='{duty_head}', rate_val={rate_val}")
                    
                    if duty_head == "CGST":
                        cgst_rate = rate_val
                    elif duty_head in ["SGST/UTGST", "SGST"]:
                        sgst_rate = rate_val
                    elif duty_head == "IGST":
                        igst_rate = rate_val
                except (ValueError, TypeError) as e:
                    logger.debug(f"[TAX DEBUG] Error parsing: '{gst_rate_text}' -> {e}")
        
        logger.debug(f"[TAX DEBUG] For '{prod_name}': CGST={cgst_rate}, SGST={sgst_rate}, IGST={igst_rate}")
        
        # Determine which tax to use: Prefer CGST+SGST over IGST
        if cgst_rate > 0 or sgst_rate > 0:
            # Intra-state GST
            combined_rate = cgst_rate + sgst_rate
            tax_breakdown = []
            if cgst_rate > 0:
                tax_breakdown.append(f"CGST={cgst_rate}%")
            if sgst_rate > 0:
                tax_breakdown.append(f"SGST={sgst_rate}%")
            
            logger.info(f"[TAX EXTRACT] + RATEDETAILS found for '{prod_name}': breakdown=[{', '.join(tax_breakdown)}], combined={combined_rate}%")
            return combined_rate
        elif igst_rate > 0:
            # Inter-state GST (fallback if no CGST/SGST)
            logger.info(f"[TAX EXTRACT] + RATEDETAILS found for '{prod_name}': breakdown=[IGST={igst_rate}%], combined={igst_rate}%")
            return igst_rate
    
    return None


def _is_tax_ledger(ledger_name: str) -> bool:
    """
    Check if a ledger name is a tax ledger.
    
    Returns True only for actual tax ledgers like:
    - INPUT CGST, OUTPUT CGST, CGST
    - INPUT SGST, OUTPUT SGST, SGST
    - INPUT IGST, OUTPUT IGST, IGST
    
    Returns False for purchase/sales ledgers like:
    - GST Purchase
    - GST Sales
    - Purchase GST
    """
    ledger_upper = ledger_name.upper()
    
    # Specific tax ledger patterns
    tax_patterns = [
        "INPUT CGST", "OUTPUT CGST", "CGST @", "CGST@",
        "INPUT SGST", "OUTPUT SGST", "SGST @", "SGST@",
        "INPUT IGST", "OUTPUT IGST", "IGST @", "IGST@",
    ]
    
    # Check for specific tax patterns
    for pattern in tax_patterns:
        if pattern in ledger_upper:
            return True
    
    # Check for standalone tax component names (CGST, SGST, IGST) 
    # but NOT if they're part of "GST Purchase" or "GST Sales"
    if ledger_upper in ["CGST", "SGST", "IGST"]:
        return True
    
    # Check if it's ONLY "GST" followed by a percentage or rate
    # e.g., "GST 18%", "GST @18%", "GST 5%"
    if ledger_upper.startswith("GST ") or ledger_upper.startswith("GST@"):
        # Check if it contains a digit (indicating a rate)
        if any(char.isdigit() for char in ledger_upper):
            return True
    
    return False


def _parse_tally_date(val: str) -> Optional[str]:
    # Tally often returns YYYYMMDD as string of digits
    s = (val or "").strip()
    if not s or not s.isdigit() or len(s) != 8:
        return None
    try:
        d = datetime.strptime(s, "%Y%m%d").date()
        return d.isoformat()
    except Exception:
        return None


def _extract_percentage_from_ledger_name(ledger_name: str) -> Optional[float]:
    """
    Extract valid tax percentage from ledger name.
    
    Looks for patterns like:
    - "GST 6%", "6% GST" -> 6.0
    - "Tax 5", "5 Tax" -> 5.0
    - "CGST 2.5%", "2.5% CGST" -> 2.5
    - "Tax Ledger 9", "9 Tax Ledger" -> 9.0
    
    Args:
        ledger_name: Name of the tax ledger
        
    Returns:
        Extracted percentage as float, or None if not found
    """
    if not ledger_name:
        return None
    
    # Look for decimal or integer numbers (e.g., 5, 6, 9, 12.5, 18, 28)
    # This pattern matches numbers that could be tax rates
    pattern = r'\b(\d+(?:\.\d+)?)\s*%?'
    
    matches = re.findall(pattern, ledger_name)
    
    if matches:
        # Take the first match and convert to float
        try:
            rate = float(matches[0])
            # Validate that it's a reasonable tax rate (between 0 and 100)
            if 0 < rate <= 100:
                return rate
        except (ValueError, TypeError):
            pass
    
    return None

def _ensure_product_shared(odoo: OdooClient, model: str, record_id: int, prod_name: str) -> None:
    """
    If a product.product or product.template was found via cross-company last-resort search
    and belongs to a specific (non-target) company, clear its company_id so it becomes a
    shared product accessible by all companies.

    This is Odoo's recommended solution for multi-company product availability.
    """
    try:
        data = odoo.read(model, [record_id], ["company_id"])
        if not data:
            return
        current_company = data[0].get("company_id")
        # company_id=False/None means already shared — nothing to do
        if not current_company:
            return
        current_company_id = current_company[0] if isinstance(current_company, (list, tuple)) else current_company
        current_company_name = current_company[1] if isinstance(current_company, (list, tuple)) and len(current_company) > 1 else str(current_company_id)
        print(f"[RESOLVE PRODUCT] ⚠ Product '{prod_name}' ({model} {record_id}) belongs to company '{current_company_name}' — clearing to shared (company_id=False)")
        odoo.write(model, [record_id], {"company_id": False})
        print(f"[RESOLVE PRODUCT] + Product '{prod_name}' is now shared across all companies")
    except Exception as e:
        print(f"[RESOLVE PRODUCT] ⚠ Could not make product '{prod_name}' shared: {e}")


def _resolve_variant_id(odoo: OdooClient, prod_name: str, company_id: Optional[int] = None) -> Optional[int]:
    print(f"[RESOLVE PRODUCT] Searching for product '{prod_name}' (company_id={company_id})...")

    # Build company-aware domain: prefer product belonging to this company, fall back to shared
    company_domain = [["company_id", "in", [company_id, False]]] if company_id else []

    product_ids = odoo.search("product.product", [["name", "=", prod_name]] + company_domain, limit=1)
    if not product_ids:
        product_ids = odoo.search("product.product", [["name", "ilike", prod_name]] + company_domain, limit=1)

    # Last resort: any company — but if company_id is specified, make the found product shared
    if not product_ids:
        product_ids = odoo.search("product.product", [["name", "=", prod_name]], limit=1)
        if product_ids and company_id:
            _ensure_product_shared(odoo, "product.product", product_ids[0], prod_name)

    if product_ids:
        print(f"[RESOLVE PRODUCT] + Found existing product.product ID {product_ids[0]}")
        return product_ids[0]

    tmpl_domain = [["company_id", "in", [company_id, False]]] if company_id else []
    tmpl_ids = odoo.search("product.template", [["name", "=", prod_name]] + tmpl_domain, limit=1)
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "ilike", prod_name]] + tmpl_domain, limit=1)

    # Last resort for template — make shared if needed
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "=", prod_name]], limit=1)
        if tmpl_ids and company_id:
            _ensure_product_shared(odoo, "product.template", tmpl_ids[0], prod_name)

    if not tmpl_ids:
        try:
            print(f"[RESOLVE PRODUCT] Product not found, creating new product.template '{prod_name}'...")
            create_vals: Dict[str, Any] = {
                "name": prod_name,
                "detailed_type": "product",
                "sale_ok": True,
                "purchase_ok": True,
            }
            if company_id:
                create_vals["company_id"] = company_id
            tmpl_id = odoo.create(
                "product.template",
                create_vals,
                company_id=company_id if company_id else None,
            )
            tmpl_ids = [tmpl_id]
            print(f"[RESOLVE PRODUCT] + Created product.template ID {tmpl_id} for company {company_id}")
        except Exception as e:
            print(f"[RESOLVE PRODUCT] ERROR - Failed to create product '{prod_name}': {e}")
            return None

    variant_data = odoo.read("product.template", tmpl_ids, ["product_variant_id"])
    if not variant_data:
        print(f"[RESOLVE PRODUCT] ERROR - Could not read variant data for template {tmpl_ids}")
        return None
    variant_field = variant_data[0].get("product_variant_id")
    if isinstance(variant_field, (list, tuple)) and variant_field:
        print(f"[RESOLVE PRODUCT] + Got variant ID {variant_field[0]} from template {tmpl_ids[0]}")
        return variant_field[0]
    if isinstance(variant_field, int):
        print(f"[RESOLVE PRODUCT] + Got variant ID {variant_field} from template {tmpl_ids[0]}")
        return variant_field

    print(f"[RESOLVE PRODUCT] ERROR - Invalid variant_field format: {variant_field}")
    return None



def _resolve_partner_id(odoo: OdooClient, partner_key: str) -> Optional[int]:
    if not partner_key:
        return None
    
    print(f"[PARTNER RESOLVE] Searching for partner: '{partner_key}'")
    
    # Try exact match first
    found = odoo.search("res.partner", [["name", "=", partner_key]], limit=1)
    if found:
        print(f"[PARTNER RESOLVE] + Found by exact name: '{partner_key}' -> ID {found[0]}")
        return found[0]
    
    # Try case-insensitive match
    print(f"[PARTNER RESOLVE] Exact match not found, trying case-insensitive search...")
    found = odoo.search("res.partner", [["name", "ilike", partner_key]], limit=1)
    if found:
        # Read the actual partner name to show what was matched
        partner_data = odoo.read("res.partner", [found[0]], ["name"])
        actual_name = partner_data[0].get("name") if partner_data else "Unknown"
        print(f"[PARTNER RESOLVE] + Found by case-insensitive match: Tally='{partner_key}' matched Odoo='{actual_name}' (ID {found[0]})")
        return found[0]
    
    # Create new partner
    print(f"[PARTNER RESOLVE] ⚠ Partner '{partner_key}' not found in Odoo, creating new partner...")
    try:
        new_id = odoo.create("res.partner", {"name": partner_key})
        print(f"[PARTNER RESOLVE] + Created new partner: '{partner_key}' -> ID {new_id}")
        return new_id
    except Exception as e:
        print(f"[PARTNER RESOLVE] ✗ Failed to create partner '{partner_key}': {e}")
        return None


def _get_or_create_tally_voucher_type(odoo: OdooClient, voucher_type_name: str) -> Optional[int]:
    """
    Get or create a Tally voucher type record in Odoo.
    Searches x_tally_vouchers model for existing record by name, creates if not found.
    
    Args:
        odoo: Odoo client
        voucher_type_name: Voucher type name from Tally (e.g., 'Sales', 'Chemical Sales', 'Purchase')
    
    Returns:
        Record ID of the voucher type, or None if failed
    """
    if not voucher_type_name:
        return None
    
    try:
        # Search for existing voucher type by name
        existing = odoo.search(
            "x_tally_vouchers",
            [["x_name", "=", voucher_type_name]],
            limit=1,
        )
        if existing:
            print(f"[VOUCHER TYPE] Found existing: '{voucher_type_name}' (ID: {existing[0]})")
            return existing[0]
        
        # Create new voucher type
        new_id = odoo.create("x_tally_vouchers", {"x_name": voucher_type_name})
        print(f"[VOUCHER TYPE] Created new: '{voucher_type_name}' (ID: {new_id})")
        return new_id
    except Exception as e:
        print(f"[VOUCHER TYPE] WARNING - Could not get/create voucher type '{voucher_type_name}': {e}")
        return None


def _create_receipt_from_bill(
    odoo: OdooClient,
    bill_id: int,
    partner_id: int,
    origin: str,
    scheduled_date: str,
    odoo_company_id: Optional[int] = None,
    create_pickings: bool = True,
) -> Optional[int]:
    """
    Create a stock receipt (incoming picking) directly from a vendor bill's Odoo line items.
    Source and destination locations are resolved dynamically from the company's picking type.
    """
    # Check if picking creation is disabled
    if not create_pickings:
        print(f"[RECEIPT] Picking creation is disabled, skipping receipt creation for bill {bill_id}")
        return None
    
    print(f"[RECEIPT] Creating receipt for bill {bill_id} | origin='{origin}' | company={odoo_company_id}")

    # --- Read bill invoice lines ---
    try:
        bill_data = odoo.read("account.move", [bill_id], ["invoice_line_ids"])
        line_ids = bill_data[0].get("invoice_line_ids", []) if bill_data else []
        if not line_ids:
            print(f"[RECEIPT] No invoice lines on bill {bill_id}, skipping")
            return None
        line_data = odoo.read("account.move.line", line_ids,
                              ["product_id", "quantity", "product_uom_id", "display_type"])
    except Exception as e:
        print(f"[RECEIPT] Failed to read bill lines: {e}")
        return None

    # --- Find incoming picking type for the company (company-aware) ---
    pt_domain = [["code", "=", "incoming"]]
    if odoo_company_id:
        pt_domain.append(["company_id", "=", int(odoo_company_id)])
        pt_ids = odoo.execute_kw_with_company(
            "stock.picking.type", "search", [pt_domain],
            {"limit": 1},
            company_id=odoo_company_id,
        )
    else:
        pt_ids = odoo.search("stock.picking.type", pt_domain, limit=1)
    if not pt_ids:
        print(f"[RECEIPT] ERROR: No incoming picking type found for company {odoo_company_id}")
        return None
    pt_id = pt_ids[0]

    # --- Read default src & dest locations from the picking type (company-aware) ---
    if odoo_company_id:
        pt_data = odoo.execute_kw_with_company(
            "stock.picking.type", "read",
            [[pt_id], ["default_location_src_id", "default_location_dest_id"]],
            {},
            company_id=odoo_company_id,
        ) or [{}]
    else:
        pt_data = odoo.read(
            "stock.picking.type", [pt_id],
            ["default_location_src_id", "default_location_dest_id"],
        ) or [{}]

    pt_rec = pt_data[0] if pt_data else {}

    # Source location (vendor / supplier)
    src_raw = pt_rec.get("default_location_src_id")
    src_id = src_raw[0] if isinstance(src_raw, (list, tuple)) and src_raw else (src_raw if isinstance(src_raw, int) else None)

    # Destination location — resolved dynamically from picking type (no hardcoded ID)
    dest_raw = pt_rec.get("default_location_dest_id")
    resolved_dest_id = dest_raw[0] if isinstance(dest_raw, (list, tuple)) and dest_raw else (dest_raw if isinstance(dest_raw, int) else None)

    if not src_id:
        # Fallback: search for a supplier location within the same company context
        if odoo_company_id:
            vendor_locs = odoo.execute_kw_with_company(
                "stock.location", "search",
                [[["usage", "=", "supplier"]]],
                {"limit": 1},
                company_id=odoo_company_id,
            )
        else:
            vendor_locs = odoo.search("stock.location", [["usage", "=", "supplier"]], limit=1)
        src_id = vendor_locs[0] if vendor_locs else None

    if not src_id:
        print(f"[RECEIPT] ERROR: Could not find vendor source location")
        return None

    if not resolved_dest_id:
        print(f"[RECEIPT] ERROR: Could not determine destination location from picking type {pt_id}")
        return None

    print(f"[RECEIPT] picking_type={pt_id}, src_loc={src_id}, dest_loc={resolved_dest_id}")

    # --- Build stock moves from bill lines ---
    moves = []
    for line in (line_data or []):
        if line.get("display_type") in ("line_section", "line_note"):
            continue
        prod = line.get("product_id")
        if not prod:
            continue
        prod_id = prod[0] if isinstance(prod, (list, tuple)) else prod
        qty = abs(float(line.get("quantity") or 0))
        if qty <= 0:
            continue
        uom = line.get("product_uom_id")
        uom_id = uom[0] if isinstance(uom, (list, tuple)) and uom else (uom if isinstance(uom, int) else None)
        # DO NOT include 'name' — it is computed in Odoo 17/18 and raises ValueError
        move_vals = {
            "product_id": prod_id,
            "product_uom_qty": qty,
            "location_id": src_id,
            "location_dest_id": resolved_dest_id,
        }
        if uom_id:
            move_vals["product_uom"] = uom_id
        moves.append(move_vals)
        print(f"[RECEIPT]   Move: product_id={prod_id}, qty={qty}")

    if not moves:
        print(f"[RECEIPT] No valid product lines in bill {bill_id}, skipping")
        return None

    # --- Create the stock.picking ---
    picking_vals = {
        "picking_type_id": pt_id,
        "partner_id": partner_id,
        "origin": origin or None,
        "scheduled_date": scheduled_date,
        "location_id": src_id,
        "location_dest_id": resolved_dest_id,
        "move_ids": [(0, 0, mv) for mv in moves],
    }
    if odoo_company_id:
        picking_vals["company_id"] = int(odoo_company_id)

    try:
        picking_id = odoo.create(
            "stock.picking", picking_vals,
            company_id=odoo_company_id if odoo_company_id else None
        )
        print(f"[RECEIPT] + Created stock.picking ID={picking_id} with {len(moves)} move(s)")
        return picking_id
    except Exception as e:
        print(f"[RECEIPT] FAILED to create stock.picking: {e}")
        import traceback
        traceback.print_exc()
        return None


def _create_picking_from_voucher(
    odoo: OdooClient,
    store: MappingStore,
    voucher_node,
    partner_id: int,
    vno: str,
    inv_date: str,
    picking_code: str,
    odoo_company_id: Optional[int] = None,
    origin_ref: str = None,
    create_pickings: bool = True,
) -> Optional[int]:
    """
    Create a stock.picking (delivery or receipt) from a Tally voucher's inventory entries.
    
    Args:
        odoo: Odoo client
        store: Mapping store
        voucher_node: XML node of the Tally voucher
        partner_id: Odoo partner ID
        vno: Tally voucher number (used as origin)
        inv_date: Invoice/bill date
        picking_code: 'outgoing' for delivery, 'incoming' for receipt
        odoo_company_id: Target company ID for multi-company support
        origin_ref: Optional origin reference string
        create_pickings: Whether to create pickings (if False, function returns None)
    
    Returns:
        Created picking ID, or None if skipped/failed
    """
    label = "INVOICE DELIVERY" if picking_code == "outgoing" else "BILL RECEIPT"
    
    # Check if picking creation is disabled
    if not create_pickings:
        print(f"[{label}] Picking creation is disabled, skipping picking creation for voucher {vno}")
        return None
    
    entity = "invoice_delivery" if picking_code == "outgoing" else "bill_receipt"
    
    # Extract inventory entries from voucher
    inventory_entries = voucher_node.findall(".//ALLINVENTORYENTRIES.LIST")
    if not inventory_entries:
        print(f"[{label}] No inventory entries in voucher {vno}, skipping picking creation")
        return None
    
    # Check if picking already exists for this voucher
    mapping = store.resolve(entity, tally_record_ids=[vno])
    if mapping and mapping.get("odoo_id"):
        existing_id = mapping["odoo_id"]
        exists = odoo.search("stock.picking", [["id", "=", existing_id]], limit=1)
        if exists:
            print(f"[{label}] Picking already exists (ID: {existing_id}) for voucher {vno}, skipping")
            return existing_id
    
    # Resolve picking type for the company
    search_domain = [["code", "=", picking_code]]
    if odoo_company_id:
        pt_ids = odoo.execute_kw_with_company(
            "stock.picking.type", "search", [search_domain],
            {"limit": 1},
            company_id=odoo_company_id
        )
    else:
        pt_ids = odoo.search("stock.picking.type", search_domain, limit=1)
    
    if not pt_ids:
        print(f"[{label}] ERROR: No picking type found for code '{picking_code}'")
        return None
    
    # Read picking type details
    if odoo_company_id:
        pt_data = odoo.execute_kw_with_company(
            "stock.picking.type", "read",
            [pt_ids, ["default_location_src_id", "default_location_dest_id", "warehouse_id"]],
            {},
            company_id=odoo_company_id
        )
    else:
        pt_data = odoo.read("stock.picking.type", pt_ids, ["default_location_src_id", "default_location_dest_id", "warehouse_id"])
    
    if not pt_data:
        print(f"[{label}] ERROR: Could not read picking type data")
        return None
    
    pt = pt_data[0]
    pt_id = pt_ids[0]
    
    # Extract default locations
    src = pt.get("default_location_src_id")
    dest = pt.get("default_location_dest_id")
    src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
    dest_id = dest[0] if isinstance(dest, (list, tuple)) and dest else (dest if isinstance(dest, int) else None)
    
    if not (src_id and dest_id):
        print(f"[{label}] ERROR: Picking type '{picking_code}' has no default locations")
        return None
    
    print(f"[{label}] Using picking type ID: {pt_id}, src_id: {src_id}, dest_id: {dest_id}")
    
    # Detect Odoo version
    odoo_version = 19
    try:
        version_info = odoo.fetch_version()
        version_str = version_info.get("server_version", "") or version_info.get("version", "")
        if version_str:
            odoo_version = int(version_str.split(".")[0])
    except Exception:
        pass
    
    # Build stock moves from inventory entries
    moves = []
    for e in inventory_entries:
        prod_name = _txt(e, "STOCKITEMNAME")
        qty_raw = _txt(e, "ACTUALQTY") or _txt(e, "QTY") or _txt(e, "BILLEDQTY")
        qty = _parse_qty(qty_raw)
        qty = abs(qty)  # Tally may store as negative
        
        if not prod_name or qty == 0:
            continue
        
        variant_id = _resolve_variant_id(odoo, prod_name, company_id=odoo_company_id)
        if not variant_id:
            print(f"[{label}] Could not resolve product '{prod_name}', skipping line")
            continue
        
        # Read product UoM
        prod_data = odoo.read("product.product", [variant_id], ["uom_id", "display_name"]) or [{}]
        uom_id = None
        product_display = prod_data[0].get("display_name", prod_name) if prod_data else prod_name
        u = prod_data[0].get("uom_id") if prod_data else None
        if isinstance(u, (list, tuple)) and u:
            uom_id = u[0]
        elif isinstance(u, int):
            uom_id = u
        
        move_dict = {
            "product_id": variant_id,
            "product_uom": uom_id,
            "product_uom_qty": qty,
            "location_id": src_id,
            "location_dest_id": dest_id,
        }
        if odoo_version in (17, 18):
            move_dict["name"] = product_display
        
        moves.append(move_dict)
        print(f"[{label}] Added move: '{prod_name}' qty={qty}")
    
    if not moves:
        print(f"[{label}] No valid product lines found in voucher {vno}, skipping picking")
        return None
    
    # Build picking values
    picking_vals = {
        "picking_type_id": pt_id,
        "partner_id": partner_id,
        "origin": origin_ref or vno or None,
        "scheduled_date": inv_date,
        "move_ids": [(0, 0, mv) for mv in moves],
    }
    if odoo_company_id:
        picking_vals["company_id"] = int(odoo_company_id)
    
    # Create the picking
    try:
        picking_id = odoo.create("stock.picking", picking_vals, company_id=odoo_company_id if odoo_company_id else None)
        print(f"[{label}] Created picking ID: {picking_id} for voucher {vno} ({len(moves)} lines)")
    except Exception as e:
        print(f"[{label}] FAILED to create picking for voucher {vno}: {e}")
        return None
    
    # Store mapping
    try:
        store.upsert(entity, vno, "stock.picking", picking_id, tally_record_id=vno)
    except Exception as e:
        print(f"[{label}] WARNING - Failed to store mapping: {e}")
    
    # Auto-validate the picking (force even without on-hand stock)
    try:
        # Try to reserve stock first
        try:
            odoo.execute_kw("stock.picking", "action_assign", [[picking_id]])
            print(f"[{label}] Reserved stock for picking {picking_id}")
        except Exception as assign_err:
            print(f"[{label}] Could not reserve stock (will force qty): {assign_err}")
        
        # Force-set done quantities on all stock.move lines
        # This ensures validation succeeds even when on-hand stock is zero
        try:
            picking_data = odoo.read("stock.picking", [picking_id], ["move_ids"]) or []
            move_ids = picking_data[0].get("move_ids", []) if picking_data else []
            if move_ids:
                for mid in move_ids:
                    move_data = odoo.read("stock.move", [mid], ["product_uom_qty"]) or [{}]
                    demand_qty = move_data[0].get("product_uom_qty", 0) if move_data else 0
                    if demand_qty > 0:
                        # Odoo 17+: field is 'quantity'; older versions use 'qty_done'
                        try:
                            odoo.write("stock.move", [mid], {"quantity": demand_qty})
                        except Exception:
                            odoo.write("stock.move", [mid], {"qty_done": demand_qty})
                print(f"[{label}] Force-set done quantities on {len(move_ids)} move(s) for picking {picking_id}")
        except Exception as qty_err:
            print(f"[{label}] WARNING - Could not force-set done quantities: {qty_err}")
        
        # Validate
        result = odoo.execute_kw("stock.picking", "button_validate", [[picking_id]])
        print(f"[{label}] button_validate result: {result}")
        
        # Handle immediate transfer wizard
        if isinstance(result, dict) and result.get("res_model"):
            wizard_model = result.get("res_model")
            wizard_id = result.get("res_id")
            
            if wizard_model == "stock.immediate.transfer" and wizard_id:
                try:
                    odoo.execute_kw("stock.immediate.transfer", "process", [[wizard_id]])
                    print(f"[{label}] Processed immediate transfer wizard for picking {picking_id}")
                except Exception as wiz_err:
                    print(f"[{label}] Wizard processing failed: {wiz_err}")
            elif wizard_model == "stock.backorder.confirmation" and wizard_id:
                try:
                    odoo.execute_kw("stock.backorder.confirmation", "process", [[wizard_id]])
                    print(f"[{label}] Processed backorder wizard for picking {picking_id}")
                except Exception as wiz_err:
                    print(f"[{label}] Backorder wizard failed: {wiz_err}")
            elif wizard_model == "confirm.stock.sms":
                print(f"[{label}] SMS wizard returned, picking should be validated")
        
        # Verify final state
        picking_state = odoo.read("stock.picking", [picking_id], ["state"]) or []
        final_state = picking_state[0].get("state") if picking_state else "unknown"
        if final_state == "done":
            print(f"[{label}] + Picking {picking_id} validated successfully (state=done)")
        else:
            print(f"[{label}] Picking {picking_id} state is '{final_state}', may need manual validation")
    except Exception as e:
        print(f"[{label}] Auto-validation failed for picking {picking_id}: {e}")
    
    return picking_id


def _get_or_create_sale_tax(odoo: OdooClient, rate: float, company_id: Optional[int] = None) -> Optional[int]:
    """
    Finds an existing sale tax in Odoo by rate.
    1. Try exact name matches first
    2. Fall back to searching by amount value
    
    Args:
        odoo: Odoo client
        rate: Tax rate percentage
        company_id: Company ID to search in (for multi-company)
    
    Returns: Tax ID if found, None otherwise
    """
    if rate is None:
        return None

    # First try multiple naming formats
    tax_name_formats = [
        f"{rate:.1f}% GST",              # Most common format: "5% GST"
        f"GST {rate:.1f}%",              # Alternative format: "GST 5%"
        f"{rate:.1f}% levy",             # Lowercase levy
        f"{rate:.1f}%",                  # Just the rate with %
        f"{int(rate)}% GST",             # Without decimal: "5% GST"
        f"GST {int(rate)}%",             # Without decimal: "GST 5%"
    ]
    
    for tax_name in tax_name_formats:
        search_domain = [["name", "=", tax_name], ["type_tax_use", "=", "sale"]]
        if company_id:
            search_domain.append(["company_id", "=", company_id])
        
        tax_ids = odoo.search("account.tax", search_domain, limit=1)
        if tax_ids:
            print(f"[TAX SEARCH] Found existing sale tax by NAME: '{tax_name}' (ID: {tax_ids[0]})")
            return tax_ids[0]
    
    # If name search fails, try searching by amount value
    search_domain = [["amount", "=", rate], ["type_tax_use", "=", "sale"]]
    if company_id:
        search_domain.append(["company_id", "=", company_id])
    
    tax_ids = odoo.search("account.tax", search_domain, limit=1)
    if tax_ids:
        # Get the name for logging
        tax_data = odoo.read("account.tax", [tax_ids[0]], ["name"])
        tax_name = tax_data[0]["name"] if tax_data else f"{rate}%"
        print(f"[TAX SEARCH] Found existing sale tax by AMOUNT: '{tax_name}' = {rate}% (ID: {tax_ids[0]})")
        return tax_ids[0]
    
    print(f"[TAX SEARCH] No existing sale tax found for rate {rate}%")
    return None


def _get_or_create_purchase_tax(odoo: OdooClient, rate: float, company_id: Optional[int] = None) -> Optional[int]:
    """
    Finds an existing purchase tax in Odoo by rate.
    1. Try exact name matches first
    2. Fall back to searching by amount value
    
    Args:
        odoo: Odoo client
        rate: Tax rate percentage
        company_id: Company ID to search in (for multi-company)
    
    Returns: Tax ID if found, None otherwise
    """
    if rate is None:
        return None

    # First try multiple naming formats
    tax_name_formats = [
        f"{rate:.1f}% GST",              # Most common format: "5% GST"
        f"GST {rate:.1f}%",              # Alternative format: "GST 5%"
        f"{rate:.1f}% levy",             # Lowercase levy
        f"{rate:.1f}%",                  # Just the rate with %
        f"{int(rate)}% GST",             # Without decimal: "5% GST"
        f"GST {int(rate)}%",             # Without decimal: "GST 5%"
    ]
    
    for tax_name in tax_name_formats:
        search_domain = [["name", "=", tax_name], ["type_tax_use", "=", "purchase"]]
        if company_id:
            search_domain.append(["company_id", "=", company_id])
        
        tax_ids = odoo.search("account.tax", search_domain, limit=1)
        if tax_ids:
            print(f"[TAX SEARCH] Found existing purchase tax by NAME: '{tax_name}' (ID: {tax_ids[0]})")
            return tax_ids[0]
    
    # If name search fails, try searching by amount value
    search_domain = [["amount", "=", rate], ["type_tax_use", "=", "purchase"]]
    if company_id:
        search_domain.append(["company_id", "=", company_id])
    
    tax_ids = odoo.search("account.tax", search_domain, limit=1)
    if tax_ids:
        # Get the name for logging
        tax_data = odoo.read("account.tax", [tax_ids[0]], ["name"])
        tax_name = tax_data[0]["name"] if tax_data else f"{rate}%"
        print(f"[TAX SEARCH] Found existing purchase tax by AMOUNT: '{tax_name}' = {rate}% (ID: {tax_ids[0]})")
        return tax_ids[0]
    
    print(f"[TAX SEARCH] No existing purchase tax found for rate {rate}%")
    return None


def _extract_voucher_taxes(voucher_node) -> Tuple[str, float]:
    """
    Extract tax information from Tally voucher ledger entries.
    
    Returns:
        Tuple of (tax_source, total_rate)
        - tax_source: 'TALLY_RATE', 'LEDGER_NAME_RATE', 'PRODUCT_FALLBACK', or 'EMPTY'
        - total_rate: Sum of all RATEOFINVOICETAX values or extracted from ledger name
    
    Logic:
        1. If tax ledger (CGST/SGST/IGST) with RATEOFINVOICETAX > 0: 'TALLY_RATE'
        2. If tax ledger name contains percentage (e.g., "GST 6%"): 'LEDGER_NAME_RATE'
        3. If tax ledger without RATEOFINVOICETAX or percentage: 'PRODUCT_FALLBACK'
        4. If no tax ledger: 'EMPTY'
    """
    total_tax_rate = 0.0
    tax_ledger_found = False
    rate_tag_found_with_value = False
    ledger_name_rate = None
    tax_ledger_name = None
    
    
    for ledger_entry in voucher_node.findall(".//LEDGERENTRIES.LIST"):
        appropriate_for = _txt(ledger_entry, "APPROPRIATEFOR")
        ledger_name = _txt(ledger_entry, "LEDGERNAME").upper()
        
        # DEBUG: Print all ledger entries to diagnose tax detection
        print(f"[TAX DEBUG] Ledger: '{ledger_name}' | APPROPRIATEFOR: '{appropriate_for}'")
        
        # Check if this is a tax ledger
        # 1. Check APPROPRIATEFOR field
        # 2. Check for specific tax keywords (CGST, SGST, IGST with various prefixes)
        # 3. Check for generic GST in ledger name (e.g., "GST 5%", "GST 12%")
        is_tax_ledger = (
            appropriate_for == "GST" or
            any(tax_str in ledger_name for tax_str in ["CGST", "SGST", "IGST", "OUTPUT CGST", "OUTPUT SGST", "OUTPUT IGST", "INPUT CGST", "INPUT SGST", "INPUT IGST"]) or
            ("GST" in ledger_name and any(char.isdigit() for char in ledger_name))  # Generic GST with percentage (e.g., "GST 5%", "5% GST")
        )
        
        if is_tax_ledger:
            tax_ledger_found = True
            tax_ledger_name = ledger_name
            print(f"[TAX DEBUG] Tax ledger detected: '{ledger_name}'")
            
            # Sum all RATEOFINVOICETAX values within this ledger entry
            rate_nodes = ledger_entry.findall(".//RATEOFINVOICETAX")
            for rate_node in rate_nodes:
                if rate_node is not None and rate_node.text and rate_node.text.strip():
                    try:
                        rate_val = float(rate_node.text.strip())
                        print(f"[TAX DEBUG] RATEOFINVOICETAX value: {rate_val}")
                        if rate_val > 0:
                            rate_tag_found_with_value = True
                        total_tax_rate += rate_val
                    except (ValueError, TypeError):
                        pass
            
            # If no RATEOFINVOICETAX found, try to extract from ledger name and accumulate
            if not rate_tag_found_with_value:
                extracted_rate = _extract_percentage_from_ledger_name(ledger_name)
                if extracted_rate is not None:
                    if ledger_name_rate is None:
                        ledger_name_rate = 0.0
                    ledger_name_rate += extracted_rate
                    print(f"[TAX DEBUG] Extracted rate from ledger name '{ledger_name}': {extracted_rate}% (cumulative: {ledger_name_rate}%)")
    
    # Priority order: TALLY_RATE > LEDGER_NAME_RATE > PRODUCT_FALLBACK > EMPTY
    if tax_ledger_found and rate_tag_found_with_value:
        return ('TALLY_RATE', total_tax_rate)
    elif tax_ledger_found and ledger_name_rate is not None:
        return ('LEDGER_NAME_RATE', ledger_name_rate)
    elif tax_ledger_found and not rate_tag_found_with_value:
        return ('PRODUCT_FALLBACK', 0.0)
    else:
        return ('EMPTY', 0.0)


def _extract_sales_ledger(voucher_node, party_name: str, voucher_type: str = "sale") -> Optional[str]:
    """
    Extract the sales/purchase ledger name from Tally Sales/Purchase voucher.
    
    Args:
        voucher_node: XML node of the voucher
        party_name: Name of the customer/vendor (to exclude from results)
        voucher_type: "sale" for sales vouchers, "purchase" for purchase vouchers
    
    Returns:
        Ledger name of the sales/purchase account, or None if not found
    
    Logic:
        1. First check ALLINVENTORYENTRIES.LIST for ACCOUNTINGALLOCATIONS/LEDGERNAME
           (This is where Tally stores the sales/purchase account for inventory items)
        2. Fallback to LEDGERENTRIES.LIST with amount-based filtering
        - For Sales: Find LEDGERENTRIES.LIST with negative amount (credit entry)
        - For Purchase: Find LEDGERENTRIES.LIST with positive amount (debit entry)
        - Exclude tax ledgers (CGST, SGST, IGST, GST)
        - Exclude party/customer/vendor ledger
        - Return the first matching ledger name
    """
    
    def _is_tax_ledger(ledger_name: str) -> bool:
        """
        Check if a ledger name is a tax ledger.
        
        Returns True only for actual tax ledgers like:
        - INPUT CGST, OUTPUT CGST, CGST
        - INPUT SGST, OUTPUT SGST, SGST
        - INPUT IGST, OUTPUT IGST, IGST
        
        Returns False for purchase/sales ledgers like:
        - GST Purchase
        - GST Sales
        - Purchase GST
        """
        ledger_upper = ledger_name.upper()
        
        # Specific tax ledger patterns
        tax_patterns = [
            "INPUT CGST", "OUTPUT CGST", "CGST @", "CGST@",
            "INPUT SGST", "OUTPUT SGST", "SGST @", "SGST@",
            "INPUT IGST", "OUTPUT IGST", "IGST @", "IGST@",
        ]
        
        # Check for specific tax patterns
        for pattern in tax_patterns:
            if pattern in ledger_upper:
                return True
        
        # Check for standalone tax component names (CGST, SGST, IGST) 
        # but NOT if they're part of "GST Purchase" or "GST Sales"
        if ledger_upper in ["CGST", "SGST", "IGST"]:
            return True
        
        # Check if it's ONLY "GST" followed by a percentage or rate
        # e.g., "GST 18%", "GST @18%", "GST 5%"
        if ledger_upper.startswith("GST ") or ledger_upper.startswith("GST@"):
            # Check if it contains a digit (indicating a rate)
            if any(char.isdigit() for char in ledger_upper):
                return True
        
        return False
    
    # Ledgers to exclude from sales/purchase account detection
    exclude_keywords = ["ROUND OFF", "ROUNDOFF", "ROUNDING"]
    
    print(f"\n[{voucher_type.upper()} LEDGER DEBUG] Extracting {voucher_type} ledger from Tally voucher...")
    print(f"[{voucher_type.upper()} LEDGER DEBUG] Party name to exclude: '{party_name}'")
    
    # FIRST: Check inventory entries for ACCOUNTINGALLOCATIONS (where Tally stores sales/purchase account)
    inventory_entries = voucher_node.findall(".//ALLINVENTORYENTRIES.LIST")
    print(f"[{voucher_type.upper()} LEDGER DEBUG] Found {len(inventory_entries)} inventory entries")
    
    for idx, inv_entry in enumerate(inventory_entries, 1):
        stock_name = _txt(inv_entry, "STOCKITEMNAME")
        # Check for ACCOUNTINGALLOCATIONS which contains the ledger account
        accounting_allocs = inv_entry.findall(".//ACCOUNTINGALLOCATIONS.LIST")
        
        if accounting_allocs:
            print(f"[{voucher_type.upper()} LEDGER DEBUG] Inventory item {idx} '{stock_name}' has {len(accounting_allocs)} accounting allocations:")
            for alloc_idx, alloc in enumerate(accounting_allocs, 1):
                ledger_name = _txt(alloc, "LEDGERNAME")
                amount_str = _txt(alloc, "AMOUNT")
                print(f"[{voucher_type.upper()} LEDGER DEBUG]   Allocation {alloc_idx}: Ledger='{ledger_name}', Amount='{amount_str}'")
                
                if ledger_name:
                    ledger_upper = ledger_name.upper()
                    
                    # Skip tax ledgers using the improved function
                    if _is_tax_ledger(ledger_name):
                        print(f"[{voucher_type.upper()} LEDGER DEBUG]   Skipping tax ledger: '{ledger_name}'")
                        continue
                    
                    # Skip Round Off and other excluded ledgers
                    is_excluded = any(excl_kw in ledger_upper for excl_kw in exclude_keywords)
                    if is_excluded:
                        print(f"[{voucher_type.upper()} LEDGER DEBUG]   Skipping excluded ledger: '{ledger_name}'")
                        continue
                    
                    print(f"[{voucher_type.upper()} LEDGER] + Found {voucher_type} account from inventory: '{ledger_name}'")
                    return ledger_name
    
    # FALLBACK: Check LEDGERENTRIES.LIST (old logic)
    print(f"[{voucher_type.upper()} LEDGER DEBUG] No account found in inventory entries, checking LEDGERENTRIES.LIST...")
    
    all_ledgers = voucher_node.findall(".//LEDGERENTRIES.LIST")
    print(f"[{voucher_type.upper()} LEDGER DEBUG] Found {len(all_ledgers)} total ledger entries:")
    for idx, ledger_entry in enumerate(all_ledgers, 1):
        ledger_name = _txt(ledger_entry, "LEDGERNAME")
        amount_str = _txt(ledger_entry, "AMOUNT")
        print(f"[{voucher_type.upper()} LEDGER DEBUG]   {idx}. Ledger: '{ledger_name}', Amount: '{amount_str}'")
    
    # Also check ALLLEDGERENTRIES.LIST (alternative structure in some Tally vouchers)
    all_ledgers_alt = voucher_node.findall(".//ALLLEDGERENTRIES.LIST")
    if all_ledgers_alt:
        print(f"[{voucher_type.upper()} LEDGER DEBUG] Found {len(all_ledgers_alt)} entries in ALLLEDGERENTRIES.LIST:")
        for idx, ledger_entry in enumerate(all_ledgers_alt, 1):
            ledger_name = _txt(ledger_entry, "LEDGERNAME")
            amount_str = _txt(ledger_entry, "AMOUNT")
            print(f"[{voucher_type.upper()} LEDGER DEBUG]   ALT {idx}. Ledger: '{ledger_name}', Amount: '{amount_str}'")
            
            if not ledger_name or not amount_str:
                continue
            
            # Parse amount
            try:
                amount = float(amount_str.replace(",", "").strip())
            except (ValueError, AttributeError):
                continue
            
            # Skip if this is the party ledger
            if ledger_name.upper() == party_name.upper():
                print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping party ledger: '{ledger_name}'")
                continue
            
            ledger_upper = ledger_name.upper()
            
            # Skip if this is a tax ledger
            if _is_tax_ledger(ledger_name):
                print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping tax ledger: '{ledger_name}'")
                continue
            
            # Skip Round Off and other excluded ledgers
            is_excluded = any(excl_kw in ledger_upper for excl_kw in exclude_keywords)
            if is_excluded:
                print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping excluded ledger (Round Off): '{ledger_name}'")
                continue
            
            # For sales vouchers, look for credit entries (negative amount in Tally)
            # For purchase vouchers, look for debit entries (positive amount in Tally)
            if voucher_type == "sale" and amount < 0:
                print(f"[SALES LEDGER] + Found sales ledger from ALLLEDGERENTRIES: '{ledger_name}' (amount: {amount})")
                return ledger_name
            elif voucher_type == "purchase" and amount > 0:
                print(f"[PURCHASE LEDGER] + Found purchase ledger from ALLLEDGERENTRIES: '{ledger_name}' (amount: {amount})")
                return ledger_name
    
    for ledger_entry in voucher_node.findall(".//LEDGERENTRIES.LIST"):
        ledger_name = _txt(ledger_entry, "LEDGERNAME")
        amount_str = _txt(ledger_entry, "AMOUNT")
        
        if not ledger_name or not amount_str:
            continue
        
        # Parse amount
        try:
            amount = float(amount_str.replace(",", "").strip())
        except (ValueError, AttributeError):
            continue
        
        # Skip if this is the party ledger
        if ledger_name.upper() == party_name.upper():
            print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping party ledger: '{ledger_name}'")
            continue
        
        ledger_upper = ledger_name.upper()
        
        # Skip if this is a tax ledger
        if _is_tax_ledger(ledger_name):
            print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping tax ledger: '{ledger_name}'")
            continue
        
        # Skip Round Off and other excluded ledgers
        is_excluded = any(excl_kw in ledger_upper for excl_kw in exclude_keywords)
        if is_excluded:
            print(f"[{voucher_type.upper()} LEDGER DEBUG] Skipping excluded ledger (Round Off): '{ledger_name}'")
            continue
        
        # For sales vouchers, look for credit entries (negative amount in Tally)
        # For purchase vouchers, look for debit entries (positive amount in Tally)
        if voucher_type == "sale" and amount < 0:
            print(f"[SALES LEDGER] + Found sales ledger from LEDGERENTRIES: '{ledger_name}' (amount: {amount})")
            return ledger_name
        elif voucher_type == "purchase" and amount > 0:
            print(f"[PURCHASE LEDGER] + Found purchase ledger from LEDGERENTRIES: '{ledger_name}' (amount: {amount})")
            return ledger_name
    
    print(f"[{voucher_type.upper()} LEDGER] ⚠ No {voucher_type} ledger found in voucher")
    return None




def _resolve_account_id(odoo: OdooClient, ledger_name: str, company_id: Optional[int] = None) -> Optional[int]:
    """
    Resolve Odoo account ID from Tally ledger name.
    
    Args:
        odoo: Odoo client
        ledger_name: Name of the Tally ledger
        company_id: Company ID for multi-company support
    
    Returns:
        Odoo account.account ID, or None if not found
    
    Logic:
        1. Try exact name match
        2. Try case-insensitive name match (ilike)
        3. Try matching by code (if ledger name contains spaces, try without spaces)
        4. Try partial match (search for ledger name within account name)
    """
    if not ledger_name:
        print(f"[ACCOUNT RESOLVE] ⚠ Empty ledger name provided")
        return None
    
    print(f"[ACCOUNT RESOLVE] Searching for account matching Tally ledger: '{ledger_name}'")
    
    # Strategy 1: Try exact name match first
    if company_id:
        acc_ids = odoo.execute_kw_with_company(
            "account.account", "search", [[["name", "=", ledger_name]]], {"limit": 1}, company_id=company_id
        )
    else:
        acc_ids = odoo.search("account.account", [["name", "=", ledger_name]], limit=1)
    
    if acc_ids:
        print(f"[ACCOUNT RESOLVE] + Found account ID {acc_ids[0]} for ledger '{ledger_name}' (exact name match)")
        return acc_ids[0]
    
    # Strategy 2: Try case-insensitive name match
    print(f"[ACCOUNT RESOLVE] Exact match not found, trying case-insensitive search...")
    if company_id:
        acc_ids = odoo.execute_kw_with_company(
            "account.account", "search", [[["name", "ilike", ledger_name]]], {"limit": 1}, company_id=company_id
        )
    else:
        acc_ids = odoo.search("account.account", [["name", "ilike", ledger_name]], limit=1)
    
    if acc_ids:
        # Read the actual account name to show what was matched
        acc_data = odoo.read("account.account", [acc_ids[0]], ["name", "code"])
        actual_name = acc_data[0].get("name") if acc_data else "Unknown"
        actual_code = acc_data[0].get("code") if acc_data else "N/A"
        print(f"[ACCOUNT RESOLVE] + Found account ID {acc_ids[0]} (code: {actual_code}, name: '{actual_name}') for Tally ledger '{ledger_name}' (case-insensitive match)")
        return acc_ids[0]
    
    # Strategy 3: Try matching by code (remove spaces and special characters)
    # This handles cases like "GST Purchase" -> "GSTPURCHASE"
    normalized_ledger = re.sub(r'[^a-zA-Z0-9]', '', ledger_name).upper()
    if normalized_ledger != ledger_name.upper():
        print(f"[ACCOUNT RESOLVE] Trying code match with normalized name: '{normalized_ledger}'")
        if company_id:
            acc_ids = odoo.execute_kw_with_company(
                "account.account", "search", [[["code", "=", normalized_ledger]]], {"limit": 1}, company_id=company_id
            )
        else:
            acc_ids = odoo.search("account.account", [["code", "=", normalized_ledger]], limit=1)
        
        if acc_ids:
            acc_data = odoo.read("account.account", [acc_ids[0]], ["name", "code"])
            actual_name = acc_data[0].get("name") if acc_data else "Unknown"
            actual_code = acc_data[0].get("code") if acc_data else "N/A"
            print(f"[ACCOUNT RESOLVE] + Found account ID {acc_ids[0]} (code: {actual_code}, name: '{actual_name}') for Tally ledger '{ledger_name}' (code match)")
            return acc_ids[0]
        
        # Also try case-insensitive code match
        print(f"[ACCOUNT RESOLVE] Trying case-insensitive code match...")
        if company_id:
            acc_ids = odoo.execute_kw_with_company(
                "account.account", "search", [[["code", "ilike", normalized_ledger]]], {"limit": 1}, company_id=company_id
            )
        else:
            acc_ids = odoo.search("account.account", [["code", "ilike", normalized_ledger]], limit=1)
        
        if acc_ids:
            acc_data = odoo.read("account.account", [acc_ids[0]], ["name", "code"])
            actual_name = acc_data[0].get("name") if acc_data else "Unknown"
            actual_code = acc_data[0].get("code") if acc_data else "N/A"
            print(f"[ACCOUNT RESOLVE] + Found account ID {acc_ids[0]} (code: {actual_code}, name: '{actual_name}') for Tally ledger '{ledger_name}' (case-insensitive code match)")
            return acc_ids[0]
    
    # Strategy 4: Try partial match (ledger name contained in account name)
    # This handles cases like "GST Purchase" matching "GST Purchase Account"
    print(f"[ACCOUNT RESOLVE] Trying partial name match...")
    search_pattern = f"%{ledger_name}%"
    if company_id:
        acc_ids = odoo.execute_kw_with_company(
            "account.account", "search", [[["name", "ilike", search_pattern]]], {"limit": 1}, company_id=company_id
        )
    else:
        acc_ids = odoo.search("account.account", [["name", "ilike", search_pattern]], limit=1)
    
    if acc_ids:
        acc_data = odoo.read("account.account", [acc_ids[0]], ["name", "code"])
        actual_name = acc_data[0].get("name") if acc_data else "Unknown"
        actual_code = acc_data[0].get("code") if acc_data else "N/A"
        print(f"[ACCOUNT RESOLVE] + Found account ID {acc_ids[0]} (code: {actual_code}, name: '{actual_name}') for Tally ledger '{ledger_name}' (partial match)")
        return acc_ids[0]
    
    print(f"[ACCOUNT RESOLVE] ✗ No account found for Tally ledger '{ledger_name}' after trying all matching strategies")
    print(f"[ACCOUNT RESOLVE] Please ensure the account exists in Odoo's Chart of Accounts")
    return None


def _set_partner_ledger_account(
    odoo: OdooClient,
    partner_id: int,
    partner_name: str,
    account_type: str = "receivable",  # "receivable" or "payable"
    company_id: Optional[int] = None,
) -> Optional[int]:
    """
    Look up the Chart of Accounts for an account whose name matches the partner name.
    If found, update the partner's property_account_receivable_id (for invoices) or
    property_account_payable_id (for bills) so the journal item shows the partner-specific
    ledger instead of the generic Debtors / Creditors account.

    Args:
        odoo: Odoo client
        partner_id: Odoo res.partner ID
        partner_name: Name of the partner / Tally ledger to search for
        account_type: "receivable" (customer invoices) or "payable" (vendor bills)
        company_id: Company ID for multi-company support

    Returns:
        Matched account.account ID, or None if not found.
    """
    if not partner_name:
        print(f"[PARTNER LEDGER] ⚠ Empty partner name, skipping ledger account mapping")
        return None

    print(f"[PARTNER LEDGER] Searching COA for partner ledger: '{partner_name}' (type={account_type})")

    # Strategy 1: Exact name match
    if company_id:
        acc_ids = odoo.execute_kw_with_company(
            "account.account", "search", [[["name", "=", partner_name]]], {"limit": 1}, company_id=company_id
        )
    else:
        acc_ids = odoo.search("account.account", [["name", "=", partner_name]], limit=1)

    # Strategy 2: Case-insensitive match
    if not acc_ids:
        if company_id:
            acc_ids = odoo.execute_kw_with_company(
                "account.account", "search", [[["name", "ilike", partner_name]]], {"limit": 1}, company_id=company_id
            )
        else:
            acc_ids = odoo.search("account.account", [["name", "ilike", partner_name]], limit=1)

    if not acc_ids:
        print(f"[PARTNER LEDGER] ✗ No COA account found for partner name '{partner_name}', keeping default Debtors/Creditors")
        return None

    account_id = acc_ids[0]
    acc_data = odoo.read("account.account", [account_id], ["name", "code"])
    acc_name = acc_data[0].get("name") if acc_data else "Unknown"
    acc_code = acc_data[0].get("code") if acc_data else "N/A"
    print(f"[PARTNER LEDGER] + Found COA account: '{acc_name}' (code={acc_code}, id={account_id})")

    # Set the matched account on the partner
    field_name = "property_account_receivable_id" if account_type == "receivable" else "property_account_payable_id"
    try:
        odoo.write("res.partner", [partner_id], {field_name: account_id})
        print(f"[PARTNER LEDGER] + Set {field_name} = {account_id} ('{acc_name}') on partner {partner_id}")
    except Exception as e:
        print(f"[PARTNER LEDGER] ⚠ Could not set {field_name} on partner {partner_id}: {e}")
        return None

    return account_id


def _update_partner_ledger_on_move(
    odoo: OdooClient,
    move_id: int,
    partner_name: str,
    account_type: str = "receivable",  # "receivable" or "payable"
    company_id: Optional[int] = None,
) -> Optional[int]:
    """
    After creating/updating an account.move (invoice, credit note, debit note),
    find the auto-generated receivable/payable journal item line and update its
    account_id to the partner-specific COA ledger account.

    This approach is more reliable than setting property_account_receivable_id /
    property_account_payable_id on the partner, because those are ir.property fields
    in Odoo 17+ and may not work correctly via XML-RPC.

    Args:
        odoo: Odoo client
        move_id: ID of the account.move to update
        partner_name: Name of the partner / Tally ledger to search for in COA
        account_type: "receivable" for customer invoices/credit notes,
                      "payable" for vendor bills/debit notes
        company_id: Company ID for multi-company support

    Returns:
        The partner-specific account.account ID if found and updated, else None.
    """
    if not move_id or not partner_name:
        return None

    # Step 1: Find the partner-specific account in the Chart of Accounts
    print(f"[PARTNER LEDGER ON MOVE] Searching COA for partner ledger: '{partner_name}' (type={account_type})")

    acc_ids = None
    # Strategy 1: Exact name match
    if company_id:
        acc_ids = odoo.execute_kw_with_company(
            "account.account", "search", [[[
                "name", "=", partner_name
            ]]], {"limit": 1}, company_id=company_id
        )
    else:
        acc_ids = odoo.search("account.account", [["name", "=", partner_name]], limit=1)

    # Strategy 2: Case-insensitive match
    if not acc_ids:
        if company_id:
            acc_ids = odoo.execute_kw_with_company(
                "account.account", "search", [[[
                    "name", "ilike", partner_name
                ]]], {"limit": 1}, company_id=company_id
            )
        else:
            acc_ids = odoo.search("account.account", [["name", "ilike", partner_name]], limit=1)

    if not acc_ids:
        print(f"[PARTNER LEDGER ON MOVE] ✗ No COA account found for '{partner_name}', keeping default")
        return None

    target_account_id = acc_ids[0]
    acc_data = odoo.read("account.account", [target_account_id], ["name", "code"])
    acc_name = acc_data[0].get("name") if acc_data else "Unknown"
    acc_code = acc_data[0].get("code") if acc_data else "N/A"
    print(f"[PARTNER LEDGER ON MOVE] + Found COA account: '{acc_name}' (code={acc_code}, id={target_account_id})")

    # Step 2: Read the move's journal item lines AND the invoice_date (fallback for date_maturity)
    try:
        move_data = odoo.read("account.move", [move_id], ["line_ids", "invoice_date"])
        if not move_data or not move_data[0].get("line_ids"):
            print(f"[PARTNER LEDGER ON MOVE] ⚠ No journal items found on move {move_id}")
            return None
        line_ids = move_data[0]["line_ids"]
        move_invoice_date = move_data[0].get("invoice_date") or None
    except Exception as e:
        print(f"[PARTNER LEDGER ON MOVE] ⚠ Could not read move lines: {e}")
        return None

    # Step 3: Find the receivable/payable line and update its account_id
    odoo_account_type = "asset_receivable" if account_type == "receivable" else "liability_payable"

    def _resolve_maturity(line_date_maturity):
        """
        Odoo 18 requires date_maturity on every receivable/payable line.
        Return the best available date: line's own maturity → move invoice_date → today.
        """
        if line_date_maturity:
            return line_date_maturity
        if move_invoice_date:
            return move_invoice_date
        from datetime import date as _date
        return str(_date.today())

    try:
        lines_data = odoo.read("account.move.line", line_ids, ["account_id", "account_type", "date_maturity"])
        for line in lines_data:
            line_account_type = line.get("account_type")
            if line_account_type == odoo_account_type:
                current_account = line.get("account_id")
                current_account_id = current_account[0] if isinstance(current_account, (list, tuple)) else current_account
                current_account_name = current_account[1] if isinstance(current_account, (list, tuple)) and len(current_account) > 1 else "Unknown"

                if current_account_id == target_account_id:
                    print(f"[PARTNER LEDGER ON MOVE] Account already correct on move {move_id}, line {line['id']}")
                    return target_account_id

                print(f"[PARTNER LEDGER ON MOVE] Updating line {line['id']} on move {move_id}: "
                      f"'{current_account_name}' (ID {current_account_id}) → '{acc_name}' (ID {target_account_id})")

                # Odoo 18: receivable/payable lines must ALWAYS have date_maturity set.
                # For draft moves, date_maturity is often None — fall back to invoice_date or today.
                maturity = _resolve_maturity(line.get("date_maturity"))
                write_vals: Dict[str, Any] = {"account_id": target_account_id, "date_maturity": maturity}
                print(f"[PARTNER LEDGER ON MOVE] Setting date_maturity={maturity} on line {line['id']}")

                odoo.write("account.move.line", [line["id"]], write_vals)
                print(f"[PARTNER LEDGER ON MOVE] + Successfully updated journal item line {line['id']}")
                return target_account_id
    except Exception as e:
        print(f"[PARTNER LEDGER ON MOVE] ⚠ Could not update journal item line: {e}")
        # Fallback: try updating through the move itself using line_ids command
        try:
            for line in lines_data:
                line_account_type = line.get("account_type")
                if line_account_type == odoo_account_type:
                    maturity = _resolve_maturity(line.get("date_maturity"))
                    write_vals: Dict[str, Any] = {"account_id": target_account_id, "date_maturity": maturity}
                    odoo.write("account.move", [move_id], {
                        "line_ids": [(1, line["id"], write_vals)]
                    })
                    print(f"[PARTNER LEDGER ON MOVE] + Updated via move write fallback on move {move_id}")
                    return target_account_id
        except Exception as e2:
            print(f"[PARTNER LEDGER ON MOVE] ⚠ Fallback move write also failed: {e2}")

    print(f"[PARTNER LEDGER ON MOVE] ⚠ No {odoo_account_type} line found on move {move_id}")
    return None



def _extract_charge_ledgers(
    voucher_node, 
    party_name: str, 
    sales_ledger_name: Optional[str],
    voucher_type: str = "sale"
) -> List[Dict[str, Any]]:
    """
    Extract additional charge ledgers (loading, unloading, freight, etc.) from Tally voucher.
    
    Args:
        voucher_node: XML node of the voucher
        party_name: Name of the customer/vendor (to exclude from results)
        sales_ledger_name: Name of the sales/purchase ledger (to exclude from results)
        voucher_type: "sale" for sales vouchers, "purchase" for purchase vouchers
    
    Returns:
        List of dicts with 'name' and 'amount' keys for each charge ledger
    
    Logic:
        A ledger entry is a charge if:
        1. It's NOT the party/customer/vendor ledger
        2. It's NOT a tax ledger (CGST, SGST, IGST, GST)
        3. It's NOT the sales/purchase account ledger
        4. For Sales: Has a negative amount (credit entry)
        5. For Purchase: Has a positive amount (debit entry)
    """
    tax_keywords = ["CGST", "SGST", "IGST", "OUTPUT CGST", "OUTPUT SGST", "OUTPUT IGST", 
                    "INPUT CGST", "INPUT SGST", "INPUT IGST", "GST"]
    
    # Ledgers to exclude from charge detection
    exclude_keywords = ["ROUND OFF", "ROUNDOFF", "ROUNDING", "ROUND-OFF", "R/OFF",
                        "DISCOUNT", "CASH DISCOUNT", "TRADE DISCOUNT"]
    
    charges = []
    
    print(f"\n[{voucher_type.upper()} CHARGES] Extracting charge ledgers from Tally voucher...")
    print(f"[{voucher_type.upper()} CHARGES] Party name to exclude: '{party_name}'")
    print(f"[{voucher_type.upper()} CHARGES] Sales/Purchase ledger to exclude: '{sales_ledger_name}'")
    
    all_ledgers = voucher_node.findall(".//LEDGERENTRIES.LIST")
    print(f"[{voucher_type.upper()} CHARGES] Found {len(all_ledgers)} total ledger entries")
    
    for ledger_entry in all_ledgers:
        ledger_name = _txt(ledger_entry, "LEDGERNAME")
        amount_str = _txt(ledger_entry, "AMOUNT")
        
        if not ledger_name or not amount_str:
            continue
        
        # Parse amount
        try:
            amount = float(amount_str.replace(",", "").strip())
        except (ValueError, AttributeError):
            continue
        
        # Skip if amount is zero
        if amount == 0:
            continue
        
        # Skip if this is the party ledger
        if ledger_name.upper() == party_name.upper():
            print(f"[{voucher_type.upper()} CHARGES] Skipping party ledger: '{ledger_name}'")
            continue
        
        # Skip if this is the sales/purchase ledger
        if sales_ledger_name and ledger_name.upper() == sales_ledger_name.upper():
            print(f"[{voucher_type.upper()} CHARGES] Skipping sales/purchase ledger: '{ledger_name}'")
            continue
        
        ledger_upper = ledger_name.upper()
        
        # Skip if this is a tax ledger
        is_tax = any(tax_kw in ledger_upper for tax_kw in tax_keywords)
        if is_tax:
            print(f"[{voucher_type.upper()} CHARGES] Skipping tax ledger: '{ledger_name}'")
            continue
        
        # Skip Round Off and other excluded ledgers
        is_excluded = any(excl_kw in ledger_upper for excl_kw in exclude_keywords)
        if is_excluded:
            print(f"[{voucher_type.upper()} CHARGES] Skipping excluded ledger (Round Off): '{ledger_name}'")
            continue
        
        # For sales vouchers, look for credit entries (negative amount in Tally)
        # For purchase vouchers, look for debit entries (positive amount in Tally)
        if voucher_type == "sale" and amount < 0:
            charges.append({
                "name": ledger_name,
                "amount": abs(amount)
            })
            print(f"[{voucher_type.upper()} CHARGES] + Found charge: '{ledger_name}' = {abs(amount)}")
        elif voucher_type == "purchase" and amount > 0:
            charges.append({
                "name": ledger_name,
                "amount": abs(amount)
            })
            print(f"[{voucher_type.upper()} CHARGES] + Found charge: '{ledger_name}' = {abs(amount)}")
    
    print(f"[{voucher_type.upper()} CHARGES] Total charges found: {len(charges)}")
    return charges


def _build_move_lines(
    odoo: OdooClient, 
    voucher_node, 
    tax_type: str = "sale", 
    company_id: Optional[int] = None, 
    account_id: Optional[int] = None,
    party_name: str = None,
    sales_ledger_name: str = None
) -> List[Dict[str, Any]]:
    """
    Build invoice/bill lines from Tally voucher with proper tax handling from Tally.
    
    Args:
        odoo: Odoo client
        voucher_node: XML node of the voucher
        tax_type: "sale" for invoices, "purchase" for bills
        company_id: Company ID for multi-company support
        account_id: Optional account ID to use for all invoice lines (sales/purchase ledger from Tally)
        party_name: Customer/vendor name (used to exclude from charge extraction)
        sales_ledger_name: Sales/purchase ledger name (used to exclude from charge extraction)
    
    Tax Logic:
        1. If tax ledger (CGST/SGST/IGST) with RATEOFINVOICETAX: Use summed Tally rate
        2. If tax ledger without RATEOFINVOICETAX: Use product's configured tax
        3. If no tax ledger: Keep line tax empty
    """
    # Extract voucher-level tax information
    tax_source, total_tax_rate = _extract_voucher_taxes(voucher_node)
    print(f"[TAX] tax_source....................: {tax_source}")
    print(f"[TAX] total_tax_rate................: {total_tax_rate}")
    
    # Get or create tax if needed
    voucher_tax_id = None
    if tax_source == 'TALLY_RATE' or tax_source == 'LEDGER_NAME_RATE':
        if tax_type == "sale":
            voucher_tax_id = _get_or_create_sale_tax(odoo, total_tax_rate, company_id=company_id)
        else:  # purchase
            voucher_tax_id = _get_or_create_purchase_tax(odoo, total_tax_rate, company_id=company_id)
        
        if voucher_tax_id is None:
            print(f"[TAX] Failed to get/create tax for rate {total_tax_rate}, falling back to EMPTY")
            tax_source = 'EMPTY'  # Fallback if tax creation failed
        else:
            source_label = "Tally rate" if tax_source == 'TALLY_RATE' else "ledger name"
            print(f"[TAX] Using tax from {source_label}: {total_tax_rate}% (tax_id: {voucher_tax_id})")
    elif tax_source == 'PRODUCT_FALLBACK':
        print(f"[TAX] Tax ledger found without rate, will use product's configured tax")
    else:  # EMPTY
        print(f"[TAX] No tax ledger found, lines will have no tax")
    
    lines: List[Dict[str, Any]] = []
    
    # Process product lines
    for e in voucher_node.findall(".//ALLINVENTORYENTRIES.LIST"):
        prod_name = _txt(e, "STOCKITEMNAME")
        qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY"))
        rate = _parse_rate(_txt(e, "RATE"))
        discount = _parse_rate(_txt(e, "DISCOUNT"))  # Extract discount from Tally
        
        print(f"\n[PRODUCT LINE] Processing: '{prod_name}', qty={qty}, rate={rate}")
        
        # Use absolute value of quantity (Tally may store purchases as negative)
        qty = abs(qty)
        
        if not prod_name:
            print(f"[PRODUCT LINE] SKIPPING - Empty product name")
            continue
        
        if qty == 0:
            print(f"[PRODUCT LINE] SKIPPING - Zero quantity for '{prod_name}'")
            continue
            
        variant_id = _resolve_variant_id(odoo, prod_name, company_id=company_id)
        if not variant_id:
            print(f"[PRODUCT LINE] ERROR - Could not resolve/create product '{prod_name}' in Odoo")
            continue
        
        print(f"[PRODUCT LINE] + Resolved product '{prod_name}' to variant ID {variant_id}")
        
        # Get product details including UOM and taxes
        tax_field = "taxes_id" if tax_type == "sale" else "supplier_taxes_id"
        prod = odoo.read("product.product", [variant_id], ["display_name", "uom_id", tax_field]) or [{}]
        prod_data = prod[0] if prod else {}
        
        # Extract UOM ID
        uom_id = None
        if prod_data.get("uom_id"):
            uom_id = prod_data["uom_id"][0] if isinstance(prod_data["uom_id"], (list, tuple)) else prod_data["uom_id"]
        
        # --- PRIORITY 1: Extract tax from line item's detailed view ---
        line_tax_ids = []
        line_tax_rate = _extract_line_tax_rate(e)
        if line_tax_rate is not None and line_tax_rate > 0:
            print(f"[INVOICE LINE TAX] Line-level tax found for '{prod_name}': {line_tax_rate}% (from detailed view)")
            if tax_type == "sale":
                line_tax_id = _get_or_create_sale_tax(odoo, line_tax_rate, company_id=company_id)
            else:
                line_tax_id = _get_or_create_purchase_tax(odoo, line_tax_rate, company_id=company_id)
            if line_tax_id:
                line_tax_ids = [line_tax_id]
                print(f"[INVOICE LINE TAX] {'  →'} Applied line tax ID {line_tax_id}")
        # --- PRIORITY 2: Use voucher-wide tax if no line-level tax ---
        if not line_tax_ids:
            if tax_source == 'TALLY_RATE' or tax_source == 'LEDGER_NAME_RATE':
                if voucher_tax_id:
                    line_tax_ids = [voucher_tax_id]
                    print(f"[INVOICE LINE TAX] No line tax, using voucher-wide tax (source={tax_source}): tax_id={voucher_tax_id}")
            # --- PRIORITY 3: Fall back to product tax only if no voucher-wide tax ---
            elif tax_source == 'PRODUCT_FALLBACK':
                if prod_data.get(tax_field):
                    raw_tax_ids = prod_data[tax_field]
                    candidate_tax_ids = []
                    if isinstance(raw_tax_ids, list):
                        for item in raw_tax_ids:
                            if isinstance(item, int):
                                candidate_tax_ids.append(item)
                            elif isinstance(item, (list, tuple)) and len(item) > 0 and isinstance(item[0], int):
                                candidate_tax_ids.append(item[0])
                    elif isinstance(raw_tax_ids, int):
                        candidate_tax_ids.append(raw_tax_ids)
                    if candidate_tax_ids and company_id:
                        try:
                            valid_taxes = odoo.search(
                                "account.tax",
                                [["id", "in", candidate_tax_ids], ["company_id", "in", [company_id, False]]],
                            )
                            if valid_taxes:
                                line_tax_ids = valid_taxes
                                print(f"[INVOICE LINE TAX] Using product tax for '{prod_name}': {len(valid_taxes)} company-matched tax(es)")
                            else:
                                print(f"[INVOICE LINE TAX] No taxes from product match company {company_id}, clearing taxes")
                        except Exception as tax_e:
                            print(f"[INVOICE LINE TAX] Tax filter error: {tax_e}, skipping product taxes")
                    else:
                        line_tax_ids = candidate_tax_ids
                        if line_tax_ids:
                            print(f"[INVOICE LINE TAX] Using product tax for '{prod_name}': tax_ids={line_tax_ids}")
        
        if not line_tax_ids:
            print(f"[INVOICE LINE TAX] No tax applied to '{prod_name}' (tax_source={tax_source})")

        line_vals = {
            "product_id": variant_id,
            "name": prod_data.get("display_name") or prod_name,
            "quantity": qty,
            "price_unit": rate,
        }
        
        # Add discount if present (Odoo expects discount as percentage)
        if discount and discount > 0:
            line_vals["discount"] = abs(discount)
            print(f"[INVOICE LINE] Applied discount {discount}% to product '{prod_name}'")
        
        # Add UOM if available
        if uom_id:
            line_vals["product_uom_id"] = uom_id
            
        # ALWAYS set tax_ids field (even if empty) to ensure taxes are cleared when tax_source is EMPTY
        # This prevents existing taxes (from SO lines or product defaults) from persisting
        line_vals["tax_ids"] = [(6, 0, line_tax_ids)]
        
        # Only set account_id if NO taxes applied
        # When taxes are applied, let the tax's repartition lines handle the account mapping
        if account_id and not line_tax_ids:
            line_vals["account_id"] = account_id
            print(f"[INVOICE LINE] Using account ID {account_id} for product '{prod_name}' (no tax)")
        elif line_tax_ids:
            print(f"[INVOICE LINE] Tax applied - account will be determined by tax repartition lines")

        lines.append(line_vals)
    
    # Extract and add charge lines (loading, unloading, freight, etc.)
    if party_name:
        charge_ledgers = _extract_charge_ledgers(voucher_node, party_name, sales_ledger_name, tax_type)
        for charge in charge_ledgers:
            # Try to resolve account for this charge ledger
            charge_account_id = _resolve_account_id(odoo, charge['name'], company_id)
            
            # If no account found, use the same account as products (sales/purchase ledger)
            if not charge_account_id:
                charge_account_id = account_id
                print(f"[CHARGE LINE] No account found for '{charge['name']}', using default account ID {account_id}")
            
            charge_line = {
                "name": charge['name'],  # Charge description (e.g., "Loading Charges")
                "quantity": 1,
                "price_unit": charge['amount'],
                "tax_ids": [(6, 0, [])],  # No taxes on charges by default
            }
            
            if charge_account_id:
                charge_line["account_id"] = charge_account_id
                print(f"[CHARGE LINE] Added charge '{charge['name']}' = {charge['amount']} with account ID {charge_account_id}")
            else:
                print(f"[CHARGE LINE] WARNING - No account ID for charge '{charge['name']}', line may fail")
            
            lines.append(charge_line)
    
    return lines


def _sync_moves(
    tally: TallyClient,
    odoo: OdooClient,
    store: MappingStore,
    voucher_type: str,
    move_type: str,
    entity: str,
    tally_company: Optional[str] = None,
    from_date: str = None,
    to_date: str = None,
) -> Tuple[int, int]:
    root = tally.fetch_vouchers(voucher_type,company_name=tally_company, from_date=from_date, to_date=to_date)
    odoo.authenticate()
    created, updated = 0, 0

    vouchers = root.findall(".//VOUCHER")
    print(f"[{entity.upper()} SYNC] Fetched {len(vouchers)} total vouchers from Tally")
    
    # Client-side date filtering
    if from_date or to_date:
        filtered_vouchers = []
        for v in vouchers:
            vdate = _txt(v, "DATE")
            if vdate:
                include = True
                if from_date and vdate < from_date:
                    include = False
                if to_date and vdate > to_date:
                    include = False
                if include:
                    filtered_vouchers.append(v)
        
        print(f"[{entity.upper()} SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering
    type_filtered_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == voucher_type.lower():
                type_filtered_vouchers.append(v)
    
        print(f"[{entity.upper()} SYNC] After voucher type filtering: {len(type_filtered_vouchers)} {voucher_type} vouchers")
        vouchers = type_filtered_vouchers

    for v in vouchers:
        try:
            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            vno = _txt(v, "VOUCHERNUMBER")
            p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date = _parse_tally_date(_txt(v, "DATE"))

            partner_id = _resolve_partner_id(odoo, p_name)
            if not partner_id:
                gid = guid or vno or master_id
                store.dead_letter(entity, gid, f"Partner not found: {p_name}")
                continue

            # Read partner's state for Place of Supply
            partner_state_id = None
            try:
                partner_data = odoo.read("res.partner", [partner_id], ["state_id"])
                if partner_data and partner_data[0].get("state_id"):
                    # state_id is returned as [id, name] tuple
                    state_id_data = partner_data[0]["state_id"]
                    if isinstance(state_id_data, (list, tuple)) and len(state_id_data) > 0:
                        partner_state_id = state_id_data[0]
                        print(f"[{entity.upper()} SYNC] Partner state (Place of Supply): {state_id_data[1]} (ID: {partner_state_id})")
                    elif isinstance(state_id_data, int):
                        partner_state_id = state_id_data
                        print(f"[{entity.upper()} SYNC] Partner state (Place of Supply) ID: {partner_state_id}")
            except Exception as e:
                print(f"[{entity.upper()} SYNC] WARNING - Could not read partner state: {e}")

            lines = _build_move_lines(odoo, v, tax_type="sale")
            if not lines:
                gid = guid or vno or master_id
                store.dead_letter(entity, gid, "No valid lines")
                continue

            base_vals: Dict[str, Any] = {
                "move_type": move_type,
                "partner_id": partner_id,
                "invoice_date": inv_date,
                "ref": vno or None,
            }
            
            # Set Place of Supply from partner's state
            if partner_state_id:
                base_vals["l10n_in_state_id"] = partner_state_id
                print(f"[{entity.upper()} SYNC] Set Place of Supply to state ID: {partner_state_id}")

            line_cmds = [(0, 0, ln) for ln in lines]

            # resolve by mapping first
            rec_ids = [vno, alter_id, vch_key]
            mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=rec_ids)
            move_id: Optional[int] = mapping.get("odoo_id") if mapping else None

            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None

            if exists:
                odoo.write("account.move", [move_id], base_vals)
                # clear and rewrite lines
                odoo.write("account.move", [move_id], {"invoice_line_ids": [(5, 0, 0)] + line_cmds})
                updated += 1
            else:
                vals = dict(base_vals)
                vals["invoice_line_ids"] = line_cmds
                move_id = odoo.create("account.move", vals)
                created += 1

            # upsert mapping
            primary_record_id = next((rid for rid in rec_ids if rid), None)
            mapping_key = guid or (mapping and mapping.get("tally_guid")) or primary_record_id or master_id or vno or p_name
            if mapping_key and move_id:
                store.upsert(
                    entity,
                    mapping_key,
                    "account.move",
                    move_id,
                    tally_master_id=master_id or None,
                    tally_record_id=primary_record_id or None,
                    tally_alter_id=alter_id or None,
                )

            # Auto-create picking for credit/debit notes (only if voucher has inventory entries with qty)
            # Credit Note (out_refund) = goods returned by customer -> incoming receipt
            # Debit Note (in_refund) = goods returned to vendor -> outgoing delivery
            if move_id and move_type in ("out_refund", "in_refund"):
                try:
                    picking_code = "incoming" if move_type == "out_refund" else "outgoing"
                    picking_label = "CREDIT NOTE RECEIPT" if move_type == "out_refund" else "DEBIT NOTE DELIVERY"
                    picking_id = _create_picking_from_voucher(
                        odoo, store, v, partner_id, vno, inv_date,
                        picking_code=picking_code,
                        odoo_company_id=odoo_company_id,
                        origin_ref=vno,
                        create_pickings=config.create_pickings if config else True,
                    )
                    if picking_id:
                        print(f"[{picking_label}] Created picking {picking_id} for {entity} {move_id}")
                    # If no picking created, it means no inventory entries (amount-only note) - that's fine
                except Exception as e:
                    print(f"[{entity.upper()} SYNC] WARNING - Could not create picking for {entity} {move_id}: {e}")

            # Update journal item receivable/payable line to use partner-specific ledger account
            if move_id:
                try:
                    account_type = "receivable" if move_type in ("out_invoice", "out_refund") else "payable"
                    _update_partner_ledger_on_move(odoo, move_id, p_name, account_type)
                except Exception as e:
                    print(f"[{entity.upper()} SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            store.dead_letter(entity, gid, str(e))

    return created, updated


def sync_invoices(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None, voucher_type_name: Optional[str] = None, voucher_fetch_parent: Optional[str] = None) -> Tuple[int, int]:
    """
    Sync Tally Sales and Chemical Sales vouchers to Odoo customer invoices with Sale Order matching.
    - Fetches both Sales and Chemical Sales vouchers from Tally
    - Extracts Order reference number from REFERENCE
    - Matches against Odoo Sale Order's x_studio_tally_order_no field
    - If matched: confirms SO and creates customer invoice from SO
    - If not matched: creates customer invoice directly in account.move (legacy flow)
    """
    print("[CUSTOMER INVOICE SYNC] Starting sync_invoices process...")
    
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[CUSTOMER INVOICE SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    # Resolve the specific voucher type and parent to fetch from Tally
    # If caller provides a specific name (e.g. "Inside Sale Order"), use that;
    # otherwise fall back to config.sales_voucher_types, or default "Sales"
    if voucher_type_name:
        effective_fetch_parent = voucher_fetch_parent or voucher_type_name
        effective_allowed_types = [voucher_type_name.lower()]
    else:
        effective_fetch_parent = "Sales"
        effective_allowed_types = [t.strip().lower() for t in (config.sales_voucher_types or "Sales").split(",") if t.strip()] if config else ["sales"]
    print(f"[CUSTOMER INVOICE SYNC] Fetching from parent='{effective_fetch_parent}', filter types={effective_allowed_types}")

    # Fetch vouchers from Tally using the resolved parent type
    print("[CUSTOMER INVOICE SYNC] Fetching Sales vouchers from Tally...")
    sales_root = tally.fetch_vouchers(effective_fetch_parent, company_name=tally_company, from_date=from_date, to_date=to_date)
    all_vouchers = sales_root.findall(".//VOUCHER")
    print(f"[CUSTOMER INVOICE SYNC] Fetched {len(all_vouchers)} vouchers from Tally")

    # Deduplicate by GUID to avoid processing the same voucher twice
    seen_guids = set()
    unique_vouchers = []
    for v in all_vouchers:
        guid = _txt(v, "GUID")
        if guid and guid in seen_guids:
            continue
        if guid:
            seen_guids.add(guid)
        unique_vouchers.append(v)
    if len(unique_vouchers) < len(all_vouchers):
        print(f"[CUSTOMER INVOICE SYNC] Removed {len(all_vouchers) - len(unique_vouchers)} duplicate vouchers, {len(unique_vouchers)} unique remaining")
    all_vouchers = unique_vouchers

    odoo.authenticate()
    created, updated = 0, 0
    
    vouchers = all_vouchers
    
    # Client-side date filtering
    if from_date or to_date:
        filtered_vouchers = []
        for v in vouchers:
            vdate = _txt(v, "DATE")
            vno = _txt(v, "VOUCHERNUMBER")
            if vdate:
                include = True
                if from_date and vdate < from_date:
                    include = False
                if to_date and vdate > to_date:
                    include = False
                if include:
                    filtered_vouchers.append(v)
        
        print(f"[CUSTOMER INVOICE SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering - use effective allowed types
    allowed_sales_types = effective_allowed_types
    print(f"[CUSTOMER INVOICE SYNC] Allowed voucher types: {allowed_sales_types}")
    invoice_vouchers = []
    for v in vouchers:
        vt_raw = _txt(v, "VOUCHERTYPENAME")
        vt_lower = vt_raw.lower()
        if vt_lower in allowed_sales_types:
            invoice_vouchers.append(v)
    
    print(f"[CUSTOMER INVOICE SYNC] After voucher type filtering: {len(invoice_vouchers)} invoice vouchers")
    vouchers = invoice_vouchers

    for v in vouchers:
        try:
            vt_raw = (_txt(v, "VOUCHERTYPENAME") or "").strip()
            vt = vt_raw.lower()
            if vt not in allowed_sales_types:
                print(f"[CUSTOMER INVOICE SYNC] Skipping non-invoice voucher type: {vt}")
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            vno = _txt(v, "VOUCHERNUMBER")  # Tally invoice number
            # Tally Sales voucher 'REFERENCE' holds the Sales Order "Order no." used earlier in sale order sync
            order_ref = _txt(v, "REFERENCE")
            p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date = _parse_tally_date(_txt(v, "DATE"))

            print(f"\n[CUSTOMER INVOICE SYNC] Processing voucher {vno} | REFERENCE: '{order_ref}' | Partner: {p_name} | VoucherType: '{vt_raw}'")

            # Get or create Tally voucher type in Odoo
            tally_voucher_type_id = _get_or_create_tally_voucher_type(odoo, vt_raw)

            # Resolve partner
            partner_id = _resolve_partner_id(odoo, p_name)
            if not partner_id:
                print(f"[CUSTOMER INVOICE SYNC] SKIPPING - Partner not found: {p_name}")
                store.dead_letter("invoice", guid or vno, f"Partner not found: {p_name}")
                continue

            # Read partner's state for Place of Supply
            partner_state_id = None
            try:
                partner_data = odoo.read("res.partner", [partner_id], ["state_id"])
                if partner_data and partner_data[0].get("state_id"):
                    state_id_data = partner_data[0]["state_id"]
                    if isinstance(state_id_data, (list, tuple)) and len(state_id_data) > 0:
                        partner_state_id = state_id_data[0]
                        print(f"[CUSTOMER INVOICE SYNC] Partner state (Place of Supply): {state_id_data[1]} (ID: {partner_state_id})")
                    elif isinstance(state_id_data, int):
                        partner_state_id = state_id_data
                        print(f"[CUSTOMER INVOICE SYNC] Partner state (Place of Supply) ID: {partner_state_id}")
            except Exception as e:
                print(f"[CUSTOMER INVOICE SYNC] WARNING - Could not read partner state: {e}")

            # Map partner's receivable account to their specific COA ledger (same name as partner)
            # This replaces the generic "Debtors" account in the journal item
            try:
                _set_partner_ledger_account(odoo, partner_id, p_name, "receivable", company_id=odoo_company_id)
            except Exception as e:
                print(f"[CUSTOMER INVOICE SYNC] WARNING - Could not set partner ledger account: {e}")

            # Extract sales ledger from Tally voucher and resolve Odoo account
            sales_ledger_name = _extract_sales_ledger(v, p_name, voucher_type="sale")
            sales_account_id = None
            if sales_ledger_name:
                sales_account_id = _resolve_account_id(odoo, sales_ledger_name, company_id=odoo_company_id)
                if sales_account_id:
                    print(f"[CUSTOMER INVOICE SYNC] Using sales account ID {sales_account_id} from Tally ledger '{sales_ledger_name}'")
                else:
                    print(f"[CUSTOMER INVOICE SYNC] WARNING - Sales ledger '{sales_ledger_name}' not found in Odoo, will use default account")
            else:
                print(f"[CUSTOMER INVOICE SYNC] No sales ledger found in Tally voucher, will use default account")

            # Build lines from Tally (used for fallback/direct creation or updates)
            lines = _build_move_lines(
                odoo, v, 
                tax_type="sale", 
                company_id=odoo_company_id, 
                account_id=sales_account_id,
                party_name=p_name,
                sales_ledger_name=sales_ledger_name
            )
            if not lines:
                print(f"[CUSTOMER INVOICE SYNC] SKIPPING - No valid lines")
                store.dead_letter("invoice", guid or vno, "No valid lines")
                continue

            # Try to match a Sale Order by x_studio_tally_order_no == order_ref
            matched_so = False
            move_id = None

            if order_ref:
                print(f"[CUSTOMER INVOICE SYNC] Searching for Sale Order with x_studio_tally_order_no = '{order_ref}'")
                try:
                    so_ids = odoo.search(
                        "sale.order",
                        [["x_studio_tally_order_no", "=", order_ref]],
                        limit=1,
                    )
                    if so_ids:
                        so_id = so_ids[0]
                        matched_so = True
                        so_data = odoo.read("sale.order", [so_id], ["state", "name", "invoice_status"]) or [{}]
                        so_state = so_data[0].get("state")
                        so_name = so_data[0].get("name")
                        so_inv_status = so_data[0].get("invoice_status")
                        print(f"[CUSTOMER INVOICE SYNC] Found SO {so_id} ({so_name}) state={so_state}, invoice_status={so_inv_status}")

                        # Confirm SO if needed
                        if so_state not in ("sale", "done"):
                            try:
                                print(f"[CUSTOMER INVOICE SYNC] Confirming Sale Order {so_id}...")
                                odoo.execute_kw("sale.order", "action_confirm", [[so_id]], {})
                                print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Sale Order {so_id} confirmed")
                                # refresh state
                                so_data = odoo.read("sale.order", [so_id], ["state", "name", "invoice_status"]) or [{}]
                                so_state = so_data[0].get("state")
                                so_inv_status = so_data[0].get("invoice_status")
                                print(f"[CUSTOMER INVOICE SYNC] Refreshed SO {so_id} state={so_state}, invoice_status={so_inv_status}")
                            except Exception as e:
                                print(f"[CUSTOMER INVOICE SYNC] FAILED - Could not confirm SO {so_id}: {e}")
                                store.dead_letter("invoice", guid or vno, f"Failed to confirm SO {so_id}: {e}")
                                matched_so = False  # fallback to direct

                        if matched_so:
                            # If invoice_status indicates not directly invoiceable (delivery-based),
                            # we will NOT mutate product templates. Instead, we'll prefer delivered/available
                            # quantities when building invoice lines below so the created invoice reflects
                            # what was actually delivered to the customer.
                            if so_inv_status not in ("to invoice", "upselling"):
                                print(f"[CUSTOMER INVOICE SYNC] SO {so_id} invoice_status='{so_inv_status}' - delivery-based invoicing may apply; will invoice delivered quantities where available")

                            # Build or reuse invoice WITHOUT calling blocked private/public methods.
                            created_from_so = False
                            new_move_id: Optional[int] = None

                            # First see if an invoice already exists for this SO (origin match)
                            if so_name:
                                existing = odoo.search(
                                    "account.move",
                                    [["move_type", "=", "out_invoice"], ["invoice_origin", "=", so_name]],
                                    limit=1,
                                ) or []
                                if existing:
                                    new_move_id = existing[0]
                                    print(f"[CUSTOMER INVOICE SYNC] Reusing existing invoice {new_move_id} (origin={so_name})")
                                    
                                    # Update existing invoice lines with Tally data
                                    try:
                                        print(f"[CUSTOMER INVOICE SYNC] Updating existing invoice {new_move_id} lines with Tally data...")
                                        invoice_data = odoo.read("account.move", [new_move_id], ["invoice_line_ids"])
                                        existing_line_ids = invoice_data[0].get("invoice_line_ids", []) if invoice_data else []
                                        
                                        if existing_line_ids:
                                            print(f"[CUSTOMER INVOICE SYNC] Found {len(existing_line_ids)} existing invoice lines")
                                            existing_lines = odoo.read("account.move.line", existing_line_ids, ["product_id", "quantity", "price_unit", "tax_ids"])
                                            
                                            # Match Tally lines with existing invoice lines by product
                                            line_update_cmds = []
                                            tally_products_matched = set()
                                            
                                            for tally_line in lines:
                                                tally_product_id = tally_line.get("product_id")
                                                if not tally_product_id:
                                                    continue
                                                
                                                # Find matching existing line by product
                                                matched_line = None
                                                for ex_line in existing_lines:
                                                    ex_product = ex_line.get("product_id")
                                                    if ex_product and (ex_product == tally_product_id or (isinstance(ex_product, list) and ex_product[0] == tally_product_id)):
                                                        matched_line = ex_line
                                                        break
                                                
                                                if matched_line:
                                                    # Update existing line with Tally quantity, price, taxes, and account
                                                    line_id = matched_line.get("id")
                                                    update_line_vals = {
                                                        "quantity": tally_line.get("quantity"),
                                                        "price_unit": tally_line.get("price_unit"),
                                                    }
                                                    # ALWAYS update taxes from Tally (even if empty) to clear SO line taxes when needed
                                                    if "tax_ids" in tally_line:
                                                        update_line_vals["tax_ids"] = tally_line["tax_ids"]
                                                    # Update account_id from Tally if available
                                                    if "account_id" in tally_line:
                                                        update_line_vals["account_id"] = tally_line["account_id"]
                                                        print(f"[CUSTOMER INVOICE SYNC]   Updating account to {tally_line['account_id']} for line {line_id}")
                                                    
                                                    line_update_cmds.append((1, line_id, update_line_vals))
                                                    tally_products_matched.add(tally_product_id)
                                                    print(f"[CUSTOMER INVOICE SYNC]   Updating line {line_id}: qty={tally_line.get('quantity')}, price={tally_line.get('price_unit')}, taxes={tally_line.get('tax_ids')}")
                                                else:
                                                    # Add new line for products in Tally but not in existing invoice
                                                    line_update_cmds.append((0, 0, tally_line))
                                                    tally_products_matched.add(tally_product_id)
                                                    print(f"[CUSTOMER INVOICE SYNC]   Adding new line: {tally_line.get('name')} (not in existing invoice)")
                                            
                                            if line_update_cmds:
                                                print(f"[CUSTOMER INVOICE SYNC] Applying {len(line_update_cmds)} line updates...")
                                                odoo.write("account.move", [new_move_id], {"invoice_line_ids": line_update_cmds})
                                                print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Updated existing invoice {new_move_id} with Tally data")
                                        else:
                                            print(f"[CUSTOMER INVOICE SYNC] WARNING - No existing lines found in invoice {new_move_id}")
                                    except Exception as e:
                                        print(f"[CUSTOMER INVOICE SYNC] WARNING - Failed to update existing invoice lines with Tally data: {e}")
                                        import traceback
                                        traceback.print_exc()

                            if not new_move_id:
                                # Manually construct invoice from sale order lines
                                print(f"[CUSTOMER INVOICE SYNC] Creating manual invoice from SO {so_id} lines (no existing invoice)")
                                try:
                                    so_lines_info = odoo.read("sale.order", [so_id], ["order_line", "partner_id"]) or [{}]
                                    sol_ids = so_lines_info[0].get("order_line", []) if so_lines_info else []
                                    partner_field = so_lines_info[0].get("partner_id")
                                    so_partner_id = None
                                    if isinstance(partner_field, list) and partner_field:
                                        so_partner_id = partner_field[0]
                                    elif isinstance(partner_field, int):
                                        so_partner_id = partner_field
                                    sol_data = []
                                    if sol_ids:
                                        # Read all relevant fields including taxes
                                        sol_data = odoo.read(
                                                "sale.order.line",
                                                sol_ids,
                                                ["id", "name", "product_id", "price_unit", "discount", "product_uom_qty", "qty_delivered", "qty_to_invoice", "qty_invoiced"],
                                            ) or []
                                    invoice_lines_cmds = []
                                    for ld in sol_data:
                                        prod_field = ld.get("product_id")
                                        product_id = None
                                        if isinstance(prod_field, list) and prod_field:
                                            product_id = prod_field[0]
                                        elif isinstance(prod_field, int):
                                            product_id = prod_field
                                        if not product_id:
                                            continue
                                        # Prefer qty_to_invoice (if present), then qty_delivered, then ordered qty
                                        qty = None
                                        if ld.get("qty_to_invoice") is not None:
                                            qty = ld.get("qty_to_invoice")
                                        elif ld.get("qty_delivered") is not None:
                                            qty = ld.get("qty_delivered")
                                        else:
                                            qty = ld.get("product_uom_qty") or 0.0

                                        line_vals = {
                                            "name": ld.get("name") or "SO Line",
                                            "product_id": product_id,
                                            "quantity": qty,
                                            "price_unit": ld.get("price_unit") or 0.0,
                                            # Include discount if available; otherwise omit
                                            **({"discount": ld.get("discount")} if ld.get("discount") else {}),
                                            "sale_line_ids": [(6, 0, [ld.get("id")])] if ld.get("id") else [],
                                        }
                                        
                                        # Map taxes from the SO line
                                        if ld.get("tax_ids"):
                                            line_vals["tax_ids"] = [(6, 0, ld.get("tax_ids"))]

                                        invoice_lines_cmds.append((0, 0, line_vals))
                                    manual_vals: Dict[str, Any] = {
                                        "move_type": "out_invoice",
                                        "partner_id": so_partner_id or partner_id,
                                        "invoice_origin": so_name,
                                        "invoice_line_ids": invoice_lines_cmds,
                                    }
                                    if inv_date:
                                        manual_vals["invoice_date"] = inv_date
                                    if vno:
                                        try:
                                            manual_vals["ref"] = vno
                                        except Exception:
                                            pass
                                    if order_ref:
                                        try:
                                            # Store Tally Sales voucher number (VOUCHERNUMBER) instead of REFERENCE
                                            if vno:
                                                manual_vals["x_studio_tally_sales_no"] = vno
                                                print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_sales_no = '{vno}' (manual SO build)")
                                            elif order_ref:
                                                # Fallback if voucher number missing
                                                manual_vals["x_studio_tally_sales_no"] = order_ref
                                                print(f"[CUSTOMER INVOICE SYNC] Fallback x_studio_tally_sales_no = '{order_ref}' (manual SO build)")
                                        except Exception as e:
                                            print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_sales_no field error: {e}")
                                    # Map Tally voucher type to x_studio_tally_voucher
                                    if tally_voucher_type_id:
                                        try:
                                            manual_vals["x_studio_tally_voucher"] = tally_voucher_type_id
                                            print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_voucher = {tally_voucher_type_id} ('{vt_raw}') (manual SO build)")
                                        except Exception as e:
                                            print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                                    # Set company_id if provided
                                    if odoo_company_id:
                                        manual_vals["company_id"] = int(odoo_company_id)
                                        print(f"[CUSTOMER INVOICE SYNC] Setting company_id to {odoo_company_id} for invoice")
                                    
                                    # Set Place of Supply from partner's state
                                    if partner_state_id:
                                        manual_vals["l10n_in_state_id"] = partner_state_id
                                        print(f"[CUSTOMER INVOICE SYNC] Set Place of Supply to state ID: {partner_state_id}")
                                    
                                    new_move_id = odoo.create("account.move", manual_vals, company_id=odoo_company_id if odoo_company_id else None)
                                    created_from_so = True
                                    print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Manually created invoice {new_move_id} from SO {so_id}")
                                    
                                    # Update invoice lines with actual Tally data
                                    try:
                                        print(f"[CUSTOMER INVOICE SYNC] Updating invoice {new_move_id} lines with Tally data...")
                                        invoice_data = odoo.read("account.move", [new_move_id], ["invoice_line_ids"])
                                        existing_line_ids = invoice_data[0].get("invoice_line_ids", []) if invoice_data else []
                                        
                                        if existing_line_ids:
                                            print(f"[CUSTOMER INVOICE SYNC] Found {len(existing_line_ids)} existing invoice lines from SO")
                                            existing_lines = odoo.read("account.move.line", existing_line_ids, ["product_id", "quantity", "price_unit", "tax_ids"])
                                            
                                            # Match Tally lines with existing invoice lines by product
                                            line_update_cmds = []
                                            tally_products_matched = set()
                                            
                                            for tally_line in lines:
                                                tally_product_id = tally_line.get("product_id")
                                                if not tally_product_id:
                                                    continue
                                                
                                                # Find matching existing line by product
                                                matched_line = None
                                                for ex_line in existing_lines:
                                                    ex_product = ex_line.get("product_id")
                                                    if ex_product and (ex_product == tally_product_id or (isinstance(ex_product, list) and ex_product[0] == tally_product_id)):
                                                        matched_line = ex_line
                                                        break
                                                
                                                if matched_line:
                                                    # Update existing line with Tally quantity, price, taxes, and account
                                                    line_id = matched_line.get("id")
                                                    update_line_vals = {
                                                        "quantity": tally_line.get("quantity"),
                                                        "price_unit": tally_line.get("price_unit"),
                                                    }
                                                    # ALWAYS update taxes from Tally (even if empty) to clear SO line taxes when needed
                                                    if "tax_ids" in tally_line:
                                                        update_line_vals["tax_ids"] = tally_line["tax_ids"]
                                                    # Update account_id from Tally if available
                                                    if "account_id" in tally_line:
                                                        update_line_vals["account_id"] = tally_line["account_id"]
                                                        print(f"[CUSTOMER INVOICE SYNC]   Updating account to {tally_line['account_id']} for line {line_id}")
                                                    
                                                    line_update_cmds.append((1, line_id, update_line_vals))
                                                    tally_products_matched.add(tally_product_id)
                                                    print(f"[CUSTOMER INVOICE SYNC]   Updating line {line_id}: qty={tally_line.get('quantity')}, price={tally_line.get('price_unit')}, taxes={tally_line.get('tax_ids')}")
                                                else:
                                                    # Add new line for products in Tally but not in SO
                                                    line_update_cmds.append((0, 0, tally_line))
                                                    tally_products_matched.add(tally_product_id)
                                                    print(f"[CUSTOMER INVOICE SYNC]   Adding new line: {tally_line.get('name')} (not in SO)")
                                            
                                            if line_update_cmds:
                                                print(f"[CUSTOMER INVOICE SYNC] Applying {len(line_update_cmds)} line updates...")
                                                odoo.write("account.move", [new_move_id], {"invoice_line_ids": line_update_cmds})
                                                print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Updated invoice {new_move_id} with Tally data")
                                        else:
                                            print(f"[CUSTOMER INVOICE SYNC] WARNING - No existing lines found in invoice {new_move_id}")
                                    except Exception as e:
                                        print(f"[CUSTOMER INVOICE SYNC] WARNING - Failed to update invoice lines with Tally data: {e}")
                                        import traceback
                                        traceback.print_exc()
                                    
                                    # Update related delivery pickings with the Tally Sales Order reference
                                    try:
                                        if so_name and order_ref:
                                            picking_ids = odoo.search("stock.picking", [["origin", "=", so_name]]) or []
                                            if picking_ids:
                                                try:
                                                    odoo.write("stock.picking", picking_ids, {"x_studio_delivery_ref_no": order_ref})
                                                    print(f"[CUSTOMER INVOICE SYNC] Updated {len(picking_ids)} picking(s) origin={so_name} with x_studio_delivery_ref_no={order_ref}")
                                                except Exception as e:
                                                    print(f"[CUSTOMER INVOICE SYNC] WARNING - Failed to update pickings for SO {so_id}: {e}")
                                    except Exception:
                                        pass
                                except Exception as e2:
                                    print(f"[CUSTOMER INVOICE SYNC] FAILED - Manual invoice build from SO {so_id} failed: {e2}")
                                    matched_so = False

                            if new_move_id:
                                move_id = new_move_id

                            # If we have an invoice created/reused AND still matched_so, apply updates
                            if move_id and matched_so:
                                update_vals: Dict[str, Any] = {}
                                if inv_date:
                                    update_vals["invoice_date"] = inv_date
                                if order_ref:
                                    try:
                                        # Prefer voucher number for invoice field; fallback to REFERENCE
                                        if vno:
                                            update_vals["x_studio_tally_sales_no"] = vno
                                            print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_sales_no = '{vno}' (SO path)")
                                        elif order_ref:
                                            update_vals["x_studio_tally_sales_no"] = order_ref
                                            print(f"[CUSTOMER INVOICE SYNC] Fallback x_studio_tally_sales_no = '{order_ref}' (SO path)")
                                    except Exception as e:
                                        print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_sales_no field error: {e}")
                                # Map Tally voucher type to x_studio_tally_voucher
                                if tally_voucher_type_id:
                                    try:
                                        update_vals["x_studio_tally_voucher"] = tally_voucher_type_id
                                        print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_voucher = {tally_voucher_type_id} ('{vt_raw}') (SO path)")
                                    except Exception as e:
                                        print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                                if update_vals:
                                    odoo.write("account.move", [move_id], update_vals)
                                if created_from_so:
                                    created += 1
                                # Ensure related delivery pickings store the Tally Sales Order reference
                                try:
                                    if so_name and order_ref:
                                        picking_ids = odoo.search("stock.picking", [["origin", "=", so_name]]) or []
                                        if picking_ids:
                                            try:
                                                odoo.write("stock.picking", picking_ids, {"x_studio_delivery_ref_no": order_ref})
                                                print(f"[CUSTOMER INVOICE SYNC] Updated {len(picking_ids)} picking(s) origin={so_name} with x_studio_delivery_ref_no={order_ref}")
                                            except Exception as e:
                                                print(f"[CUSTOMER INVOICE SYNC] WARNING - Failed to update pickings for SO {so_id}: {e}")
                                except Exception:
                                    pass
                    else:
                        print(f"[CUSTOMER INVOICE SYNC] No Sale Order found with x_studio_tally_order_no = '{order_ref}'")
                except Exception as e:
                    print(f"[CUSTOMER INVOICE SYNC] Error during SO matching: {e}")
                    import traceback
                    traceback.print_exc()

            # Fallback or direct path: create/update invoice directly on account.move
            if not matched_so:
                try:
                    # Check if we already mapped this voucher to an invoice
                    rec_ids = [vno, alter_id, vch_key]
                    mapping = store.resolve("invoice", tally_guid=guid, tally_master_id=master_id, tally_record_ids=rec_ids)
                    move_id = mapping.get("odoo_id") if mapping else None
                    exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None

                    line_cmds = [(0, 0, ln) for ln in lines]
                    base_vals: Dict[str, Any] = {
                        "move_type": "out_invoice",
                        "partner_id": partner_id,
                        "invoice_date": inv_date,
                        "ref": vno or None,
                    }
                    # Store Tally Sales voucher number in custom field (always set for standalone invoices)
                    try:
                        if vno:
                            base_vals["x_studio_tally_sales_no"] = vno
                            print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_sales_no = '{vno}' (direct path)")
                        elif order_ref:
                            base_vals["x_studio_tally_sales_no"] = order_ref
                            print(f"[CUSTOMER INVOICE SYNC] Fallback x_studio_tally_sales_no = '{order_ref}' (direct path)")
                    except Exception as e:
                        print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_sales_no field error: {e}")
                    # Map Tally voucher type to x_studio_tally_voucher
                    if tally_voucher_type_id:
                        try:
                            base_vals["x_studio_tally_voucher"] = tally_voucher_type_id
                            print(f"[CUSTOMER INVOICE SYNC] Setting x_studio_tally_voucher = {tally_voucher_type_id} ('{vt_raw}') (direct path)")
                        except Exception as e:
                            print(f"[CUSTOMER INVOICE SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                    
                    # Set Place of Supply from partner's state
                    if partner_state_id:
                        base_vals["l10n_in_state_id"] = partner_state_id
                        print(f"[CUSTOMER INVOICE SYNC] Set Place of Supply to state ID: {partner_state_id} (direct path)")

                    if exists:
                        # Skip update if ALTERID hasn't changed (voucher unmodified in Tally)
                        stored_alter_id = mapping.get("tally_alter_id") if mapping else None
                        if stored_alter_id and alter_id and stored_alter_id == alter_id:
                            print(f"[CUSTOMER INVOICE SYNC] Invoice unchanged (ALTERID {alter_id} same), skipping write but still ensuring delivery")
                            # Do NOT `continue` here — fall through so delivery picking is created if missing
                        # Don't use company context when updating existing records to avoid access errors
                        print(f"[CUSTOMER INVOICE SYNC] Updating existing invoice {move_id} (ALTERID changed: {stored_alter_id} -> {alter_id})")
                        odoo.write("account.move", [move_id], base_vals)
                        odoo.write("account.move", [move_id], {"invoice_line_ids": [(5, 0, 0)] + line_cmds})
                        updated += 1
                        print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Updated existing invoice {move_id}")
                    else:
                        vals = dict(base_vals)
                        # Set company_id only for new records
                        if odoo_company_id:
                            vals["company_id"] = int(odoo_company_id)
                            print(f"[CUSTOMER INVOICE SYNC] Setting company_id to {odoo_company_id} for new invoice (direct path)")
                        vals["invoice_line_ids"] = line_cmds
                        try:
                            move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                        except Exception as create_err:
                            if "not balanced" in str(create_err).lower():
                                # Retry without charge lines (keep only product lines that have product_id)
                                product_only_lines = [ln for ln in lines if ln.get("product_id")]
                                if len(product_only_lines) < len(lines):
                                    print(f"[CUSTOMER INVOICE SYNC] 'Not balanced' error - retrying with {len(product_only_lines)} product lines only (removed {len(lines) - len(product_only_lines)} charge lines)")
                                    vals["invoice_line_ids"] = [(0, 0, ln) for ln in product_only_lines]
                                    move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                else:
                                    raise
                            else:
                                raise
                        created += 1
                        print(f"[CUSTOMER INVOICE SYNC] SUCCESS - Created new invoice {move_id}")
                except Exception as e:
                    print(f"[CUSTOMER INVOICE SYNC] FAILED - Could not create/update direct invoice: {e}")
                    import traceback
                    traceback.print_exc()
                    store.dead_letter("invoice", guid or vno, f"Failed to create direct invoice: {e}")
                    continue

            # Upsert mapping for this voucher to the resulting invoice
            if move_id:
                try:
                    primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                    mapping_key = guid or primary_record_id or master_id or vno
                    if mapping_key:
                        store.upsert(
                            "invoice",
                            mapping_key,
                            "account.move",
                            move_id,
                            tally_master_id=master_id or None,
                            tally_record_id=primary_record_id or None,
                            tally_alter_id=alter_id or None,
                        )
                        print(f"[CUSTOMER INVOICE SYNC] Mapping stored for invoice {move_id}")
                except Exception as e:
                    print(f"[CUSTOMER INVOICE SYNC] Failed to store mapping: {e}")

            # Auto-create delivery order (outgoing picking) for this invoice
            if move_id:
                try:
                    picking_id = _create_picking_from_voucher(
                        odoo, store, v, partner_id, vno, inv_date,
                        picking_code="outgoing",
                        odoo_company_id=odoo_company_id,
                        origin_ref=vno,
                        create_pickings=config.create_pickings if config else True,
                    )
                    if picking_id:
                        print(f"[CUSTOMER INVOICE SYNC] Created delivery picking {picking_id} for invoice {move_id}")
                except Exception as e:
                    print(f"[CUSTOMER INVOICE SYNC] WARNING - Failed to create delivery for invoice {move_id}: {e}")

            # Update journal item receivable line to use partner-specific ledger account
            if move_id:
                try:
                    _update_partner_ledger_on_move(odoo, move_id, p_name, "receivable", company_id=odoo_company_id)
                except Exception as e:
                    print(f"[CUSTOMER INVOICE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            print(f"[CUSTOMER INVOICE SYNC] ERROR processing voucher {gid}: {e}")
            import traceback
            traceback.print_exc()
            store.dead_letter("invoice", gid, str(e))

    print(f"\n[CUSTOMER INVOICE SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated


def sync_missing_deliveries(
    tally: TallyClient,
    odoo: OdooClient,
    store: MappingStore,
    config: Optional[AppConfig] = None,
    tally_company: Optional[str] = None,
    odoo_company_id: Optional[int] = None,
) -> int:
    """
    Create delivery orders (stock.picking) for any customer invoice vouchers that
    do not yet have a delivery in Odoo.  Invoices are NOT created or modified.
    Already-existing deliveries are NOT recreated (idempotent).

    Returns the number of new delivery pickings created.
    """
    print("[MISSING DELIVERIES] Starting sync_missing_deliveries...")

    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date   = convert_date_to_tally_format(config.date_to)   if config and hasattr(config, 'date_to')   and config.date_to   else None

    # Fetch vouchers from Tally (same source as sync_invoices)
    sales_root   = tally.fetch_vouchers("Sales", company_name=tally_company, from_date=from_date, to_date=to_date)
    all_vouchers = sales_root.findall(".//VOUCHER")
    print(f"[MISSING DELIVERIES] Fetched {len(all_vouchers)} vouchers from Tally")

    odoo.authenticate()

    # Deduplicate by GUID
    seen_guids: set = set()
    unique_vouchers = []
    for v in all_vouchers:
        guid = _txt(v, "GUID")
        if guid and guid in seen_guids:
            continue
        if guid:
            seen_guids.add(guid)
        unique_vouchers.append(v)
    all_vouchers = unique_vouchers

    # Date filter
    if from_date or to_date:
        filtered = []
        for v in all_vouchers:
            vdate = _txt(v, "DATE")
            if vdate:
                if from_date and vdate < from_date:
                    continue
                if to_date and vdate > to_date:
                    continue
            filtered.append(v)
        all_vouchers = filtered

    # Voucher-type filter (same as sync_invoices)
    allowed_sales_types = [t.strip().lower() for t in (config.sales_voucher_types or "Sales").split(",") if t.strip()] if config else ["sales"]
    vouchers = [v for v in all_vouchers if (_txt(v, "VOUCHERTYPENAME") or "").strip().lower() in allowed_sales_types]
    print(f"[MISSING DELIVERIES] {len(vouchers)} invoice vouchers to check")

    created = 0
    for v in vouchers:
        try:
            vno        = _txt(v, "VOUCHERNUMBER")
            p_name     = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date   = _parse_tally_date(_txt(v, "DATE"))

            # Check whether a delivery already exists for this voucher
            existing_mapping = store.resolve("invoice_delivery", tally_record_ids=[vno])
            if existing_mapping and existing_mapping.get("odoo_id"):
                existing_pick_id = existing_mapping["odoo_id"]
                if odoo.search("stock.picking", [["id", "=", existing_pick_id]], limit=1):
                    print(f"[MISSING DELIVERIES] Delivery already exists (ID {existing_pick_id}) for voucher {vno}, skipping")
                    continue

            # Check that the invoice was actually synced (otherwise no point creating delivery)
            inv_mapping = store.resolve("invoice", tally_record_ids=[vno])
            if not inv_mapping or not inv_mapping.get("odoo_id"):
                print(f"[MISSING DELIVERIES] No invoice mapping found for voucher {vno}, skipping delivery")
                continue
            move_id = inv_mapping["odoo_id"]
            if not odoo.search("account.move", [["id", "=", move_id]], limit=1):
                print(f"[MISSING DELIVERIES] Invoice {move_id} not found in Odoo for voucher {vno}, skipping delivery")
                continue

            # Resolve partner
            partner_id = _resolve_partner_id(odoo, p_name)
            if not partner_id:
                print(f"[MISSING DELIVERIES] Partner not found: '{p_name}', skipping voucher {vno}")
                continue

            print(f"[MISSING DELIVERIES] Creating missing delivery for voucher {vno} (invoice {move_id})")
            picking_id = _create_picking_from_voucher(
                odoo, store, v, partner_id, vno, inv_date,
                picking_code="outgoing",
                odoo_company_id=odoo_company_id,
                origin_ref=vno,
                create_pickings=config.create_pickings if config else True,
            )
            if picking_id:
                print(f"[MISSING DELIVERIES] + Created delivery picking {picking_id} for voucher {vno}")
                created += 1
            else:
                print(f"[MISSING DELIVERIES] No delivery created for voucher {vno} (no inventory entries?)")

        except Exception as e:
            print(f"[MISSING DELIVERIES] ERROR for voucher {_txt(v, 'VOUCHERNUMBER')}: {e}")
            import traceback
            traceback.print_exc()

    print(f"\n[MISSING DELIVERIES] Done — created {created} new delivery picking(s)")
    return created


def sync_credit_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None) -> Tuple[int, int]:
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    return _sync_moves(tally, odoo, store, voucher_type="Credit Note", move_type="out_refund", entity="credit_note", tally_company=tally_company, from_date=from_date, to_date=to_date)


def sync_debit_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None) -> Tuple[int, int]:
    # Debit Note in Tally typically corresponds to vendor credit (refund) in Odoo
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    return _sync_moves(tally, odoo, store, voucher_type="Debit Note", move_type="in_refund", entity="debit_note", tally_company=tally_company, from_date=from_date, to_date=to_date)



def sync_vendor_bills(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
  
    """
    Sync Tally Purchase vouchers to Odoo vendor bills with Purchase Order matching.
    - Fetches Purchase vouchers from Tally
    - Extracts supplier invoice number (from REFERENCE field)
    - Matches against Odoo Purchase Order's x_studio_tally_order_no field
    - If matched: confirms PO and creates vendor bill from PO
    - If not matched: creates vendor bill directly in account.move
    """
    print("[VENDOR BILL SYNC] Starting sync_vendor_bills process...")

    
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[VENDOR BILL SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Purchase", company_name=tally_company, from_date=from_date, to_date=to_date)

    odoo.authenticate()
    created, updated = 0, 0

    vouchers = root.findall(".//VOUCHER")
    print(f"[VENDOR BILL SYNC] Fetched {len(vouchers)} total vouchers from Tally")

    # Client-side date filtering
    if from_date or to_date:
        filtered_vouchers = []
        for v in vouchers:
            vdate = _txt(v, "DATE")
            vno = _txt(v, "VOUCHERNUMBER")
            if vdate:
                include = True
                if from_date and vdate < from_date:
                    include = False
                if to_date and vdate > to_date:
                    include = False
                if include:
                    filtered_vouchers.append(v)
        
        print(f"[VENDOR BILL SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering - use configured types
    allowed_purchase_types = [t.strip().lower() for t in (config.purchase_voucher_types or "Purchase").split(",") if t.strip()] if config else ["purchase"]
    print(f"[VENDOR BILL SYNC] Allowed voucher types: {allowed_purchase_types}")
    purchase_vouchers = []
    for v in vouchers:
        vt_raw = _txt(v, "VOUCHERTYPENAME")
        vt_lower = vt_raw.lower()
        if vt_lower in allowed_purchase_types:
            purchase_vouchers.append(v)
    
    print(f"[VENDOR BILL SYNC] After voucher type filtering: {len(purchase_vouchers)} purchase vouchers")
    vouchers = purchase_vouchers

    for v in vouchers:
        try:
            vt_raw = (_txt(v, "VOUCHERTYPENAME") or "").strip()
            vt = vt_raw.lower()
            if vt not in allowed_purchase_types:
                print(f"[VENDOR BILL SYNC] Skipping non-purchase voucher type: {vt}")
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            vno = _txt(v, "VOUCHERNUMBER")
            
            # Extract supplier invoice number - try multiple fields
            supplier_inv_no = (
                _txt(v, "REFERENCE") or 
                _txt(v, "INVOICENO") or 
                _txt(v, "SUPPLIERINVOICENO") or
                _txt(v, "REFERENCENO")
            )
            
            p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date = _parse_tally_date(_txt(v, "DATE"))

            print(f"\n[VENDOR BILL SYNC] Processing voucher {vno} | VoucherType: '{vt_raw}'")
            print(f"[VENDOR BILL SYNC] GUID: {guid}, Supplier Inv No: '{supplier_inv_no}', Partner: {p_name}")

            # Get or create Tally voucher type in Odoo
            tally_voucher_type_id = _get_or_create_tally_voucher_type(odoo, vt_raw)

            # Resolve partner
            partner_id = _resolve_partner_id(odoo, p_name)
            if not partner_id:
                print(f"[VENDOR BILL SYNC] SKIPPING - Partner not found: {p_name}")
                store.dead_letter("vendor_bill", guid or vno, f"Partner not found: {p_name}")
                continue

            # Read partner's state for Place of Supply
            partner_state_id = None
            try:
                partner_data = odoo.read("res.partner", [partner_id], ["state_id"])
                if partner_data and partner_data[0].get("state_id"):
                    state_id_data = partner_data[0]["state_id"]
                    if isinstance(state_id_data, (list, tuple)) and len(state_id_data) > 0:
                        partner_state_id = state_id_data[0]
                        print(f"[VENDOR BILL SYNC] Partner state (Place of Supply): {state_id_data[1]} (ID: {partner_state_id})")
                    elif isinstance(state_id_data, int):
                        partner_state_id = state_id_data
                        print(f"[VENDOR BILL SYNC] Partner state (Place of Supply) ID: {partner_state_id}")
            except Exception as e:
                print(f"[VENDOR BILL SYNC] WARNING - Could not read partner state: {e}")

            # Map partner's payable account to their specific COA ledger (same name as partner)
            # This replaces the generic "Creditors" account in the journal item
            try:
                _set_partner_ledger_account(odoo, partner_id, p_name, "payable", company_id=odoo_company_id)
            except Exception as e:
                print(f"[VENDOR BILL SYNC] WARNING - Could not set partner ledger account: {e}")

            # Extract purchase ledger from Tally voucher and resolve Odoo account
            purchase_ledger_name = _extract_sales_ledger(v, p_name, voucher_type="purchase")
            purchase_account_id = None
            if purchase_ledger_name:
                purchase_account_id = _resolve_account_id(odoo, purchase_ledger_name, company_id=odoo_company_id)
                if purchase_account_id:
                    print(f"[VENDOR BILL SYNC] Using purchase account ID {purchase_account_id} from Tally ledger '{purchase_ledger_name}'")
                else:
                    print(f"[VENDOR BILL SYNC] WARNING - Purchase ledger '{purchase_ledger_name}' not found in Odoo, will use default account")
            else:
                print(f"[VENDOR BILL SYNC] No purchase ledger found in Tally voucher, will use default account")

            # Build invoice lines from Tally
            lines = _build_move_lines(
                odoo, v, 
                tax_type="purchase", 
                company_id=odoo_company_id, 
                account_id=purchase_account_id,
                party_name=p_name,
                sales_ledger_name=purchase_ledger_name
            )
            if not lines:
                print(f"[VENDOR BILL SYNC] SKIPPING - No valid lines")
                store.dead_letter("vendor_bill", guid or vno, "No valid lines")
                continue
            
            print(f"[VENDOR BILL SYNC] Built {len(lines)} invoice lines from Tally")
            for idx, line in enumerate(lines, 1):
                print(f"[VENDOR BILL SYNC]   Line {idx}: {line.get('name')} - qty={line.get('quantity')}, price={line.get('price_unit')}")

            # Try to match with Purchase Order if supplier invoice number exists
            matched_po = False
            bill_id = None
            
            if supplier_inv_no:
                try:
                    po_ids = odoo.search("purchase.order", [
                        ["x_studio_tally_order_no", "=", supplier_inv_no]
                    ], limit=1)
                    print(f"[VENDOR BILL SYNC] Searching for PO with x_studio_tally_order_no = '{supplier_inv_no}'")
                    
                    if po_ids:
                        po_id = po_ids[0]
                        matched_po = True
                        print(f"[VENDOR BILL SYNC] SUCCESS - Found matching Purchase Order: {po_id}")
                        
                        # Read PO state
                        po_data = odoo.read("purchase.order", [po_id], ["state", "name"]) or [{}]
                        po_state = po_data[0].get("state")
                        po_name = po_data[0].get("name")
                        print(f"[VENDOR BILL SYNC] PO {po_id} ({po_name}) state: {po_state}")
                        
                        # Confirm PO if not already confirmed
                        if po_state not in ("purchase", "done"):
                            try:
                                print(f"[VENDOR BILL SYNC] Confirming Purchase Order {po_id}...")
                                odoo.execute_kw("purchase.order", "button_confirm", [[po_id]], {})
                                print(f"[VENDOR BILL SYNC] SUCCESS - Purchase Order {po_id} confirmed")
                            except Exception as e:
                                print(f"[VENDOR BILL SYNC] FAILED - Could not confirm PO {po_id}: {e}")
                                store.dead_letter("vendor_bill", guid or vno, f"Failed to confirm PO {po_id}: {e}")
                                continue
                        
                        # Check if bill already exists for this PO
                        existing_bill_ids = []
                        if po_name:
                            existing_bill_ids = odoo.search("account.move", [
                                ["move_type", "=", "in_invoice"],
                                ["ref", "=", po_name]
                            ], limit=1) or []
                            
                            if existing_bill_ids:
                                print(f"[VENDOR BILL SYNC] Found existing bill {existing_bill_ids[0]} for PO {po_name}")
                                bill_id = existing_bill_ids[0]
                                # Update existing bill with Tally data
                                try:
                                    base_vals = {
                                        "partner_id": partner_id,
                                        "invoice_date": inv_date,
                                        "ref": po_name,
                                    }
                                    # Map supplier invoice number to x_studio_tally_purchase_no
                                    # Priority: REFERENCE (supplier invoice no) > VOUCHERNUMBER (purchase voucher no)
                                    if supplier_inv_no:
                                        try:
                                            base_vals["x_studio_tally_purchase_no"] = supplier_inv_no
                                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{supplier_inv_no}' (from REFERENCE)")
                                        except Exception as e:
                                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                                    elif vno:
                                        try:
                                            base_vals["x_studio_tally_purchase_no"] = vno
                                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{vno}' (from VOUCHERNUMBER)")
                                        except Exception as e:
                                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                                    # Map Tally voucher type to x_studio_tally_voucher
                                    if tally_voucher_type_id:
                                        try:
                                            base_vals["x_studio_tally_voucher"] = tally_voucher_type_id
                                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_voucher = {tally_voucher_type_id} ('{vt_raw}') (PO existing bill)")
                                        except Exception as e:
                                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                                    
                                    # Set Place of Supply from partner's state
                                    if partner_state_id:
                                        base_vals["l10n_in_state_id"] = partner_state_id
                                        print(f"[VENDOR BILL SYNC] Set Place of Supply to state ID: {partner_state_id}")
                                    
                                    odoo.write("account.move", [bill_id], base_vals)
                                    
                                    # Update bill lines with Tally data using smart matching
                                    print(f"[VENDOR BILL SYNC] Updating existing bill {bill_id} lines with Tally data...")
                                    bill_data = odoo.read("account.move", [bill_id], ["invoice_line_ids"])
                                    existing_line_ids = bill_data[0].get("invoice_line_ids", []) if bill_data else []
                                    
                                    if existing_line_ids:
                                        print(f"[VENDOR BILL SYNC] Found {len(existing_line_ids)} existing bill lines")
                                        existing_lines = odoo.read("account.move.line", existing_line_ids, ["id", "product_id", "quantity", "price_unit", "tax_ids"])
                                        
                                        # Match Tally lines with existing bill lines by product
                                        line_update_cmds = []
                                        tally_products_matched = set()
                                        
                                        for tally_line in lines:
                                            tally_product_id = tally_line.get("product_id")
                                            if not tally_product_id:
                                                continue
                                            
                                            # Find matching existing line by product
                                            matched_line = None
                                            for ex_line in existing_lines:
                                                ex_product = ex_line.get("product_id")
                                                if ex_product and (ex_product == tally_product_id or (isinstance(ex_product, list) and ex_product[0] == tally_product_id)):
                                                    matched_line = ex_line
                                                    break
                                            
                                            if matched_line:
                                                # Update existing line with Tally quantity, price, taxes, and account
                                                line_id = matched_line.get("id")
                                                update_line_vals = {
                                                    "quantity": tally_line.get("quantity"),
                                                    "price_unit": tally_line.get("price_unit"),
                                                }
                                                # ALWAYS update taxes from Tally (even if empty) to clear PO line taxes when needed
                                                if "tax_ids" in tally_line:
                                                    update_line_vals["tax_ids"] = tally_line["tax_ids"]
                                                # Update account_id from Tally if available
                                                if "account_id" in tally_line:
                                                    update_line_vals["account_id"] = tally_line["account_id"]
                                                    print(f"[VENDOR BILL SYNC]   Updating account to {tally_line['account_id']} for line {line_id}")
                                                
                                                line_update_cmds.append((1, line_id, update_line_vals))
                                                tally_products_matched.add(tally_product_id)
                                                print(f"[VENDOR BILL SYNC]   Updating line {line_id}: qty={tally_line.get('quantity')}, price={tally_line.get('price_unit')}, taxes={tally_line.get('tax_ids')}")
                                            else:
                                                # Add new line for products in Tally but not in existing bill
                                                line_update_cmds.append((0, 0, tally_line))
                                                tally_products_matched.add(tally_product_id)
                                                print(f"[VENDOR BILL SYNC]   Adding new line: {tally_line.get('name')} (not in existing bill)")
                                        
                                        if line_update_cmds:
                                            print(f"[VENDOR BILL SYNC] Applying {len(line_update_cmds)} line updates...")
                                            odoo.write("account.move", [bill_id], {"invoice_line_ids": line_update_cmds})
                                            print(f"[VENDOR BILL SYNC] SUCCESS - Updated existing bill {bill_id} with Tally data")
                                    else:
                                        print(f"[VENDOR BILL SYNC] WARNING - No existing lines found in bill {bill_id}")
                                    
                                    updated += 1
                                    print(f"[VENDOR BILL SYNC] SUCCESS - Updated bill {bill_id} with Tally quantities and invoice number")
                                    # Update related receipt pickings with the Tally PO reference
                                    try:
                                        if po_name and supplier_inv_no:
                                            picking_ids = odoo.search("stock.picking", [["origin", "=", po_name]]) or []
                                            if picking_ids:
                                                try:
                                                    odoo.write("stock.picking", picking_ids, {"x_studio_receipt_ref_no": supplier_inv_no})
                                                    print(f"[VENDOR BILL SYNC] Updated {len(picking_ids)} picking(s) origin={po_name} with x_studio_receipt_ref_no={supplier_inv_no}")
                                                except Exception as e:
                                                    print(f"[VENDOR BILL SYNC] WARNING - Failed to update pickings for PO {po_id}: {e}")
                                    except Exception:
                                        pass
                                except Exception as e:
                                    print(f"[VENDOR BILL SYNC] FAILED - Could not update bill {bill_id}: {e}")
                                    import traceback
                                    traceback.print_exc()
                                    store.dead_letter("vendor_bill", guid or vno, f"Failed to update bill: {e}")
                                continue
                        
                        # Create vendor bill from PO using action_create_invoice
                        if not existing_bill_ids:
                            try:
                                print(f"[VENDOR BILL SYNC] Creating vendor bill from PO {po_id}...")
                                
                                # Use the standard Odoo method to create bill from PO
                                result = odoo.execute_kw(
                                    "purchase.order",
                                    "action_create_invoice",
                                    [[po_id]],
                                    {}
                                )
                                
                                print(f"[VENDOR BILL SYNC] action_create_invoice executed, result: {result}")
                                
                                # Get bill ID from the result
                                bill_id = None
                                if isinstance(result, dict) and result.get("res_id"):
                                    bill_id = result.get("res_id")
                                    print(f"[VENDOR BILL SYNC] SUCCESS - Created vendor bill {bill_id} from PO {po_id}")
                                    
                                    # Update bill with Tally data
                                    try:
                                        update_vals = {}
                                        
                                        # Set invoice date if provided (only if bill is in draft state)
                                        # Note: Cannot update invoice_date on posted bills
                                        if inv_date:
                                            update_vals["invoice_date"] = inv_date
                                            print(f"[VENDOR BILL SYNC] Setting invoice_date = '{inv_date}'")
                                        
                                        # Map supplier invoice number to x_studio_tally_purchase_no
                                        # Priority: REFERENCE (supplier invoice no) > VOUCHERNUMBER (purchase voucher no)
                                        if supplier_inv_no:
                                            try:
                                                update_vals["x_studio_tally_purchase_no"] = supplier_inv_no
                                                print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{supplier_inv_no}' (from REFERENCE)")
                                            except Exception as e:
                                                print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                                        elif vno:
                                            try:
                                                update_vals["x_studio_tally_purchase_no"] = vno
                                                print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{vno}' (from VOUCHERNUMBER)")
                                            except Exception as e:
                                                print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                                        # Map Tally voucher type to x_studio_tally_voucher
                                        if vt_raw:
                                            try:
                                                update_vals["x_studio_tally_voucher"] = vt_raw
                                                print(f"[VENDOR BILL SYNC] Setting x_studio_tally_voucher = '{vt_raw}' (PO new bill)")
                                            except Exception as e:
                                                print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                                        
                                        # Set Place of Supply from partner's state
                                        if partner_state_id:
                                            update_vals["l10n_in_state_id"] = partner_state_id
                                            print(f"[VENDOR BILL SYNC] Set Place of Supply to state ID: {partner_state_id}")
                                        
                                        if update_vals:
                                            odoo.write("account.move", [bill_id], update_vals)
                                        
                                        # Update quantities from Tally - update existing lines instead of replacing
                                        # Read the existing bill lines created from PO
                                        bill_data = odoo.read("account.move", [bill_id], ["invoice_line_ids"])
                                        existing_line_ids = bill_data[0].get("invoice_line_ids", []) if bill_data else []
                                        
                                        if existing_line_ids:
                                            print(f"[VENDOR BILL SYNC] Found {len(existing_line_ids)} existing bill lines from PO")
                                            existing_lines = odoo.read("account.move.line", existing_line_ids, ["id", "product_id", "quantity", "price_unit", "tax_ids"])
                                            
                                            # Match Tally lines with existing bill lines by product
                                            line_update_cmds = []
                                            for tally_line in lines:
                                                tally_product_id = tally_line.get("product_id")
                                                if not tally_product_id:
                                                    continue
                                                
                                                # Find matching existing line
                                                matched_line = None
                                                for ex_line in existing_lines:
                                                    ex_product = ex_line.get("product_id")
                                                    if ex_product and (ex_product == tally_product_id or (isinstance(ex_product, list) and ex_product[0] == tally_product_id)):
                                                        matched_line = ex_line
                                                        break
                                                
                                                if matched_line:
                                                    # Update existing line with Tally quantity, price, taxes, and account
                                                    line_id = matched_line.get("id")
                                                    update_line_vals = {
                                                        "quantity": tally_line.get("quantity"),
                                                        "price_unit": tally_line.get("price_unit"),
                                                    }
                                                    # ALWAYS update taxes from Tally (even if empty) to clear PO line taxes when needed
                                                    if "tax_ids" in tally_line:
                                                        update_line_vals["tax_ids"] = tally_line["tax_ids"]
                                                    # Update account_id from Tally if available
                                                    if "account_id" in tally_line:
                                                        update_line_vals["account_id"] = tally_line["account_id"]
                                                        print(f"[VENDOR BILL SYNC]   Updating account to {tally_line['account_id']} for line {line_id}")
                                                    
                                                    line_update_cmds.append((1, line_id, update_line_vals))
                                                    print(f"[VENDOR BILL SYNC]   Updating line {line_id}: qty={tally_line.get('quantity')}, price={tally_line.get('price_unit')}, taxes={tally_line.get('tax_ids')}")
                                                else:
                                                    # If no matching line, add new one
                                                    line_update_cmds.append((0, 0, tally_line))
                                                    print(f"[VENDOR BILL SYNC]   Adding new line: {tally_line.get('name')}")

                                            
                                            if line_update_cmds:
                                                print(f"[VENDOR BILL SYNC] Applying {len(line_update_cmds)} line updates...")
                                                odoo.write("account.move", [bill_id], {"invoice_line_ids": line_update_cmds})
                                                print(f"[VENDOR BILL SYNC] SUCCESS - Updated bill {bill_id} with Tally quantities")
                                        else:
                                            print(f"[VENDOR BILL SYNC] WARNING - No existing lines found, bill may not have been created properly")
                                        
                                    except Exception as e:
                                        print(f"[VENDOR BILL SYNC] WARNING - Failed to update bill details: {e}")
                                        import traceback
                                        traceback.print_exc()
                                    
                                    created += 1
                                    # Update related receipt pickings with the Tally PO reference
                                    try:
                                        if po_name and supplier_inv_no:
                                            picking_ids = odoo.search("stock.picking", [["origin", "=", po_name]]) or []
                                            if picking_ids:
                                                try:
                                                    odoo.write("stock.picking", picking_ids, {"x_studio_receipt_ref_no": supplier_inv_no})
                                                    print(f"[VENDOR BILL SYNC] Updated {len(picking_ids)} picking(s) origin={po_name} with x_studio_receipt_ref_no={supplier_inv_no}")
                                                except Exception as e:
                                                    print(f"[VENDOR BILL SYNC] WARNING - Failed to update pickings for PO {po_id}: {e}")
                                    except Exception:
                                        pass
                                else:
                                    print(f"[VENDOR BILL SYNC] FAILED - Bill not created (no res_id in result)")
                                    store.dead_letter("vendor_bill", guid or vno, f"Bill not found after action_create_invoice for PO {po_id}")
                                    continue
                                    
                            except Exception as e:
                                print(f"[VENDOR BILL SYNC] FAILED - Could not create bill from PO {po_id}: {e}")
                                import traceback
                                traceback.print_exc()
                                store.dead_letter("vendor_bill", guid or vno, f"Failed to create bill from PO: {e}")
                                continue
                    else:
                        print(f"[VENDOR BILL SYNC] No PO found with x_studio_tally_order_no = '{supplier_inv_no}'")
                        
                except Exception as e:
                    err_msg = str(e)
                    if "Invalid field" in err_msg and "x_studio_tally_order_no" in err_msg:
                        print(f"[VENDOR BILL SYNC] PO matching skipped: 'x_studio_tally_order_no' field not found in Odoo (custom field not installed). Creating bill directly.")
                    else:
                        print(f"[VENDOR BILL SYNC] Error during PO matching: {e}")
                        import traceback
                        traceback.print_exc()
            
            # If no PO matched or no supplier invoice number, create bill directly
            if not matched_po:
                print(f"[VENDOR BILL SYNC] Creating vendor bill directly (no PO match)")
                try:
                    # Check if bill already exists by mapping
                    rec_ids = [vno, alter_id, vch_key]
                    mapping = store.resolve("vendor_bill", tally_guid=guid, tally_master_id=master_id, tally_record_ids=rec_ids)
                    bill_id = mapping.get("odoo_id") if mapping else None

                    exists = odoo.search("account.move", [["id", "=", bill_id]], limit=1) if bill_id else None

                    line_cmds = [(0, 0, ln) for ln in lines]
                    base_vals = {
                        "move_type": "in_invoice",
                        "partner_id": partner_id,
                        "invoice_date": inv_date,
                        "ref": vno or None,
                    }
                    
                    # Map supplier invoice number to x_studio_tally_purchase_no
                    # Priority: REFERENCE (supplier invoice no) > VOUCHERNUMBER (purchase voucher no)
                    if supplier_inv_no:
                        try:
                            base_vals["x_studio_tally_purchase_no"] = supplier_inv_no
                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{supplier_inv_no}' (from REFERENCE)")
                        except Exception as e:
                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                    elif vno:
                        try:
                            base_vals["x_studio_tally_purchase_no"] = vno
                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_purchase_no = '{vno}' (from VOUCHERNUMBER)")
                        except Exception as e:
                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_purchase_no field error: {e}")
                    # Map Tally voucher type to x_studio_tally_voucher
                    if tally_voucher_type_id:
                        try:
                            base_vals["x_studio_tally_voucher"] = tally_voucher_type_id
                            print(f"[VENDOR BILL SYNC] Setting x_studio_tally_voucher = {tally_voucher_type_id} ('{vt_raw}') (direct path)")
                        except Exception as e:
                            print(f"[VENDOR BILL SYNC] WARNING - x_studio_tally_voucher field error: {e}")
                    
                    # Set Place of Supply from partner's state
                    if partner_state_id:
                        base_vals["l10n_in_state_id"] = partner_state_id
                        print(f"[VENDOR BILL SYNC] Set Place of Supply to state ID: {partner_state_id} (direct path)")

                    if exists:
                        # Skip update if ALTERID hasn't changed (voucher unmodified in Tally)
                        stored_alter_id = mapping.get("tally_alter_id") if mapping else None
                        if stored_alter_id and alter_id and stored_alter_id == alter_id:
                            print(f"[VENDOR BILL SYNC] Skipping voucher {vno} (ALTERID {alter_id} unchanged)")
                            continue
                        # Update existing bill - don't use company context to avoid access errors
                        print(f"[VENDOR BILL SYNC] Updating existing bill {bill_id} (ALTERID changed: {stored_alter_id} -> {alter_id})")
                        odoo.write("account.move", [bill_id], base_vals)
                        odoo.write("account.move", [bill_id], {"invoice_line_ids": [(5, 0, 0)] + line_cmds})
                        updated += 1
                        print(f"[VENDOR BILL SYNC] SUCCESS - Updated existing bill {bill_id}")
                    else:
                        # Create new bill - set company_id only for new records
                        vals = dict(base_vals)
                        if odoo_company_id:
                            vals["company_id"] = int(odoo_company_id)
                            print(f"[VENDOR BILL SYNC] Setting company_id to {odoo_company_id} for new vendor bill (direct path)")
                        vals["invoice_line_ids"] = line_cmds
                        try:
                            bill_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                        except Exception as create_err:
                            if "not balanced" in str(create_err).lower():
                                product_only_lines = [ln for ln in lines if ln.get("product_id")]
                                if len(product_only_lines) < len(lines):
                                    print(f"[VENDOR BILL SYNC] 'Not balanced' error - retrying with {len(product_only_lines)} product lines only (removed {len(lines) - len(product_only_lines)} charge lines)")
                                    vals["invoice_line_ids"] = [(0, 0, ln) for ln in product_only_lines]
                                    bill_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                else:
                                    raise
                            else:
                                raise
                        created += 1
                        print(f"[VENDOR BILL SYNC] SUCCESS - Created new bill {bill_id}")

                except Exception as e:
                    print(f"[VENDOR BILL SYNC] FAILED - Could not create/update direct bill: {e}")
                    import traceback
                    traceback.print_exc()
                    store.dead_letter("vendor_bill", guid or vno, f"Failed to create direct bill: {e}")
                    continue

            # Upsert mapping
            if bill_id:
                primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                mapping_key = guid or primary_record_id or master_id or vno
                if mapping_key:
                    try:
                        store.upsert(
                            "vendor_bill",
                            mapping_key,
                            "account.move",
                            bill_id,
                            tally_master_id=master_id or None,
                            tally_record_id=primary_record_id or None,
                            tally_alter_id=alter_id or None,
                        )
                        print(f"[VENDOR BILL SYNC] Mapping stored for bill {bill_id}")
                    except Exception as e:
                        print(f"[VENDOR BILL SYNC] Failed to store mapping: {e}")

            # Auto-create warehouse IN receipt from the vendor bill's own Odoo line items
            if bill_id:
                try:
                    receipt_origin = supplier_inv_no or vno
                    picking_id = _create_receipt_from_bill(
                        odoo,
                        bill_id=bill_id,
                        partner_id=partner_id,
                        origin=receipt_origin,
                        scheduled_date=inv_date,
                        odoo_company_id=odoo_company_id,
                        create_pickings=config.create_pickings if config else True,
                    )
                    if picking_id:
                        print(f"[VENDOR BILL SYNC] + Receipt stock.picking {picking_id} created for bill {bill_id} (origin='{receipt_origin}')")
                    else:
                        print(f"[VENDOR BILL SYNC] WARNING - Receipt not created for bill {bill_id}")
                except Exception as e:
                    print(f"[VENDOR BILL SYNC] WARNING - Failed to create receipt for bill {bill_id}: {e}")

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            print(f"[VENDOR BILL SYNC] ERROR processing voucher {gid}: {e}")
            import traceback
            traceback.print_exc()
            store.dead_letter("vendor_bill", gid, str(e))

    print(f"\n[VENDOR BILL SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated
