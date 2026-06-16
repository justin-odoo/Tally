import re
import logging
import xml.etree.ElementTree as ET
from typing import Tuple, Optional, List, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from .date_utils import convert_date_to_tally_format
from .invoices import _extract_line_tax_rate

logger = logging.getLogger(__name__)


def _txt(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None else ""


def _parse_qty(val: str) -> float:
    if not val:
        return 0.0
    try:
        return float(str(val).split()[0])
    except Exception:
        return 0.0


def _parse_rate(val: str) -> float:
    if not val:
        return 0.0
    m = re.search(r"[-+]?\d*\.?\d+", str(val))
    return float(m.group()) if m else 0.0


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


def _get_or_create_purchase_tax(odoo: OdooClient, rate: float) -> Optional[int]:
    """
    Finds an existing purchase tax in Odoo by rate.
    1. Try exact name matches first
    2. Fall back to searching by amount value
    Does NOT create new taxes - only returns existing ones.
    
    Args:
        odoo: Odoo client
        rate: Tax rate percentage
    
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
        tax_ids = odoo.search(
            "account.tax",
            [["name", "=", tax_name], ["type_tax_use", "=", "purchase"]],
            limit=1,
        )
        if tax_ids:
            print(f"[TAX SEARCH] Found existing purchase tax by NAME: '{tax_name}' (ID: {tax_ids[0]})")
            return tax_ids[0]
    
    # If name search fails, try searching by amount value
    tax_ids = odoo.search(
        "account.tax",
        [["amount", "=", rate], ["type_tax_use", "=", "purchase"]],
        limit=1,
    )
    if tax_ids:
        # Get the name for logging
        tax_data = odoo.read("account.tax", [tax_ids[0]], ["name"])
        tax_name = tax_data[0]["name"] if tax_data else f"{rate}%"
        print(f"[TAX SEARCH] Found existing purchase tax by AMOUNT: '{tax_name}' = {rate}% (ID: {tax_ids[0]})")
        return tax_ids[0]
    
    print(f"[TAX SEARCH] No existing purchase tax found for rate {rate}%")
    return None

def _resolve_variant_id(odoo: OdooClient, store: MappingStore, prod_key: str) -> Optional[int]:
    """
    Resolve product.variant id using mapping-first approach.
    """
    if not prod_key:
        return None

    # Check mapping first
    mapping = store.resolve("product", tally_guid=prod_key)
    if mapping and mapping.get("odoo_model") == "product.template":
        candidate = mapping.get("odoo_id")
        if candidate:
            found = odoo.search("product.template", [["id", "=", candidate]], limit=1)
            if found:
                variant_data = odoo.read("product.template", [candidate], ["product_variant_id"])
                if variant_data:
                    vfield = variant_data[0].get("product_variant_id")
                    if isinstance(vfield, (list, tuple)) and vfield:
                        return vfield[0]
                    if isinstance(vfield, int):
                        return vfield

    # Search product.product by name
    prod_ids = odoo.search("product.product", [["name", "=", prod_key]], limit=1)
    if not prod_ids:
        prod_ids = odoo.search("product.product", [["name", "ilike", prod_key]], limit=1)
    if prod_ids:
        return prod_ids[0]

    # Search product.template by name
    tmpl_ids = odoo.search("product.template", [["name", "=", prod_key]], limit=1)
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "ilike", prod_key]], limit=1)
    if tmpl_ids:
        tmpl_id = tmpl_ids[0]
    else:
        # Create template if missing
        try:
            tmpl_id = odoo.create("product.template", {"name": prod_key, "detailed_type": "product", "purchase_ok": True})
        except Exception:
            return None

    variant_data = odoo.read("product.template", [tmpl_id], ["product_variant_id"])
    if variant_data:
        vfield = variant_data[0].get("product_variant_id")
        variant_id = None
        if isinstance(vfield, (list, tuple)) and vfield:
            variant_id = vfield[0]
        elif isinstance(vfield, int):
            variant_id = vfield

        store.upsert("product", prod_key, "product.template", tmpl_id, tally_master_id=None, tally_record_id=prod_key)
        return variant_id
    return None


def _resolve_partner_id(odoo: OdooClient, store: MappingStore, partner_key: str, partner_vals: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """
    Resolve partner id using mapping-first approach.
    """
    if not partner_key:
        return None

    logger.info(f"[PARTNER RESOLVE] Searching for partner: '{partner_key}'")

    mapping = store.resolve("partner", tally_guid=partner_key)
    if mapping and mapping.get("odoo_model") == "res.partner":
        candidate = mapping.get("odoo_id")
        if candidate:
            found = odoo.search("res.partner", [["id", "=", candidate]], limit=1)
            if found:
                logger.info(f"[PARTNER RESOLVE] ✓ Found via mapping: '{partner_key}' -> ID {candidate}")
                return candidate

    # Search by exact name
    found_by_name = odoo.search("res.partner", [["name", "=", partner_key]], limit=1)
    if found_by_name:
        pid = found_by_name[0]
        logger.info(f"[PARTNER RESOLVE] ✓ Found by exact name: '{partner_key}' -> ID {pid}")
        try:
            store.upsert("partner", partner_key, "res.partner", pid, tally_master_id=None, tally_record_id=partner_key)
        except Exception:
            pass
        return pid
    
    # Search by case-insensitive name
    logger.info(f"[PARTNER RESOLVE] Exact match not found, trying case-insensitive search...")
    found_by_name = odoo.search("res.partner", [["name", "ilike", partner_key]], limit=1)
    if found_by_name:
        pid = found_by_name[0]
        # Read the actual partner name to show what was matched
        partner_data = odoo.read("res.partner", [pid], ["name"])
        actual_name = partner_data[0].get("name") if partner_data else "Unknown"
        logger.info(f"[PARTNER RESOLVE] ✓ Found by case-insensitive match: Tally='{partner_key}' matched Odoo='{actual_name}' (ID {pid})")
        try:
            store.upsert("partner", partner_key, "res.partner", pid, tally_master_id=None, tally_record_id=partner_key)
        except Exception:
            pass
        return pid

    # Create partner
    logger.warning(f"[PARTNER RESOLVE] ⚠ Partner '{partner_key}' not found in Odoo, creating new partner...")
    create_vals = {"name": partner_key}
    if partner_vals:
        create_vals.update(partner_vals)
    try:
        pid = odoo.create("res.partner", create_vals)
        logger.info(f"[PARTNER RESOLVE] ✓ Created new partner: '{partner_key}' -> ID {pid}")
        try:
            store.upsert("partner", partner_key, "res.partner", pid, tally_master_id=None, tally_record_id=partner_key)
        except Exception:
            pass
        return pid
    except Exception as e:
        logger.error(f"[PARTNER RESOLVE] ✗ Failed to create partner '{partner_key}': {e}")
        return None


def sync_purchases(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None, odoo_company_name: Optional[str] = None) -> Tuple[int, int]:
    """
    Sync Purchase Order vouchers from Tally to Odoo purchase.order using mapping-first logic.
    Maps Tally Order No. to x_studio_tally_order_no field in Odoo.
    """
    logger.info("[PURCHASE ORDER SYNC] Starting sync_purchases process...")
    
    # Detect Odoo version
    odoo_version = 19  # Default to 19
    if config and hasattr(config, 'odoo_version'):
        try:
            version_str = config.odoo_version
            odoo_version = int(version_str.split(".")[0])
            logger.info(f"[PURCHASE ORDER SYNC] Detected Odoo version: {odoo_version}")
        except Exception as e:
            logger.warning(f"[PURCHASE ORDER SYNC] Failed to parse Odoo version: {e}, defaulting to 19")
    
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        logger.info(f"[PURCHASE ORDER SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Purchase Order", company_name=tally_company, from_date=from_date, to_date=to_date)
    
    odoo.authenticate()
    created, updated = 0, 0

    vouchers = root.findall(".//VOUCHER")
    logger.info(f"[PURCHASE ORDER SYNC] Fetched {len(vouchers)} total vouchers from Tally")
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
        
        logger.info(f"[PURCHASE ORDER SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering
    purchase_order_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "purchase order":
                purchase_order_vouchers.append(v)
            else:
                logger.debug(f"[PURCHASE ORDER SYNC] Skipping non-Purchase-Order voucher: type='{vt_raw}'")
    
        logger.info(f"[PURCHASE ORDER SYNC] After voucher type filtering: {len(purchase_order_vouchers)} Purchase Order vouchers")
        vouchers = purchase_order_vouchers

    for i, v in enumerate(vouchers, start=1):
        try:
            vt = _txt(v, "VOUCHERTYPENAME").lower()
            vno = _txt(v, "VOUCHERNUMBER") or f"Voucher_{i}"
            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            
            order_no = _txt(v, "REFERENCE")

            if vt != "purchase order":
                continue
            
            logger.info(f"[PURCHASE ORDER SYNC] Processing voucher: vno='{vno}', guid='{guid}', master_id='{master_id}'")

            partner_name = _txt(v, "PARTYLEDGERNAME") or _txt(v, "PARTYNAME") or ""
            
            if not partner_name:
                logger.warning(f"[PURCHASE ORDER SYNC] Skipping voucher {vno}: no partner name found")
                continue

            partner_id = _resolve_partner_id(odoo, store, partner_name)
            
            if not partner_id:
                logger.warning(f"[PURCHASE ORDER SYNC] Skipping voucher {vno}: partner '{partner_name}' not found in Odoo")
                continue
            
            logger.info(f"[PURCHASE ORDER SYNC] Matched partner '{partner_name}' (ID: {partner_id})")

            # --- New 4-Case Tax Resolution Logic ---
            tax_source = 'EMPTY'
            voucher_wide_tax_id = None
            total_tax_rate = 0.0
            tax_ledgers_found = False # Did we find a ledger that looks like its for tax (e.g., name contains CGST)?
            any_rate_tag_found = False # Did we find ANY <RATEOFINVOICETAX> tag with a value?
            ledger_name_rate = None

            for ledger_entry in v.findall(".//LEDGERENTRIES.LIST"):
                ledger_name = _txt(ledger_entry, "LEDGERNAME").upper()
                appropriate_for = _txt(ledger_entry, "APPROPRIATEFOR")
                
                # Check if this is a tax ledger
                # 1. Check APPROPRIATEFOR field
                # 2. Check for specific tax keywords (CGST, SGST, IGST)
                # 3. Check for generic GST in ledger name (e.g., "GST 5%", "GST 12%")
                is_tax_ledger = (
                    appropriate_for == "GST" or
                    any(tax_str in ledger_name for tax_str in ["CGST", "SGST", "IGST"]) or
                    ("GST" in ledger_name and any(char.isdigit() for char in ledger_name))
                )
                if is_tax_ledger:
                    tax_ledgers_found = True
                
                # Separately, sum up ALL rate tags regardless of ledger name.
                # This is more robust for catching rates like the user's 28%.
                rate_nodes = ledger_entry.findall(".//RATEOFINVOICETAX")
                if any(node is not None and node.text and node.text.strip() for node in rate_nodes):
                    any_rate_tag_found = True
                    for rate_node in rate_nodes:
                        if rate_node is not None and rate_node.text and rate_node.text.strip():
                            rate_text = rate_node.text.strip()
                            parsed_rate = _parse_rate(rate_text)
                            total_tax_rate += parsed_rate
                
                # If no RATEOFINVOICETAX found, try to extract from ledger name and accumulate
                if is_tax_ledger and not any_rate_tag_found:
                    extracted_rate = _extract_percentage_from_ledger_name(ledger_name)
                    if extracted_rate is not None:
                        if ledger_name_rate is None:
                            ledger_name_rate = 0.0
                        ledger_name_rate += extracted_rate
                        logger.info(f"[PURCHASE ORDER SYNC] Extracted rate from ledger name '{ledger_name}': {extracted_rate}% (cumulative: {ledger_name_rate}%)")

            # Priority order: TALLY_RATE > LEDGER_NAME_RATE > PRODUCT_FALLBACK > EMPTY
            if any_rate_tag_found: # If we found any rate tag, Tally rate takes precedence.
                tax_source = 'TALLY_RATE'
                voucher_wide_tax_id = _get_or_create_purchase_tax(odoo, total_tax_rate)
                if voucher_wide_tax_id is None:
                    tax_source = 'EMPTY' # Fallback on error
                    logger.warning(f"[PURCHASE ORDER SYNC] Failed to create/find tax for rate {total_tax_rate}%, falling back to EMPTY")
                else:
                    logger.info(f"[PURCHASE ORDER SYNC] Using Tally tax rate: {total_tax_rate}% (tax_id={voucher_wide_tax_id})")
            elif tax_ledgers_found and ledger_name_rate is not None:
                tax_source = 'LEDGER_NAME_RATE'
                voucher_wide_tax_id = _get_or_create_purchase_tax(odoo, ledger_name_rate)
                if voucher_wide_tax_id is None:
                    tax_source = 'EMPTY'
                    logger.warning(f"[PURCHASE ORDER SYNC] Failed to create/find tax for ledger name rate {ledger_name_rate}%, falling back to EMPTY")
                else:
                    logger.info(f"[PURCHASE ORDER SYNC] Using tax from ledger name: {ledger_name_rate}% (tax_id={voucher_wide_tax_id})")
            elif tax_ledgers_found: # No rate tags found, but tax-like ledgers were present.
                tax_source = 'PRODUCT_FALLBACK'
                logger.info(f"[PURCHASE ORDER SYNC] Tax ledgers found but no rate tag, using product fallback")
            else:
                logger.info(f"[PURCHASE ORDER SYNC] No tax information found, tax_source={tax_source}")
            # --- End of Tax Resolution Logic ---

            # Build order lines
            order_lines: List[Dict[str, Any]] = []
            inventory_entries = v.findall(".//ALLINVENTORYENTRIES.LIST")
            logger.info(f"[PURCHASE ORDER SYNC] Found {len(inventory_entries)} inventory entries")
            
            for e in inventory_entries:
                prod_name = _txt(e, "STOCKITEMNAME")
                qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY") or _txt(e, "BILLEDQTY"))
                rate = _parse_rate(_txt(e, "RATE"))

                variant_id = _resolve_variant_id(odoo, store, prod_name)
                if not variant_id:
                    logger.warning(f"[PURCHASE ORDER SYNC] Product '{prod_name}' not found, skipping line")
                    continue

                prod = odoo.read("product.product", [variant_id], ["uom_id", "display_name", "supplier_taxes_id"])
                if not prod or not prod[0]:
                    continue
                prod = prod[0]
                
                uom_id = None
                if prod.get("uom_id"):
                    uom_id = prod["uom_id"][0] if isinstance(prod["uom_id"], (list, tuple)) else prod["uom_id"]

                line_vals = {
                    "product_id": variant_id,
                    "name": prod.get("display_name"),
                    "product_qty": qty,
                    "price_unit": rate,
                }
                if uom_id:
                    # Version-based UOM field mapping
                    if odoo_version in (17, 18):
                        line_vals["product_uom"] = uom_id
                    else:
                        line_vals["product_uom_id"] = uom_id
                
                # --- PRIORITY 1: Extract tax from line item's detailed view ---
                line_tax_ids = []
                line_tax_rate = _extract_line_tax_rate(e)
                if line_tax_rate is not None and line_tax_rate > 0:
                    logger.info(f"[PURCHASE ORDER SYNC] Line-level tax found for '{prod_name}': {line_tax_rate}% (from detailed view)")
                    line_tax_id = _get_or_create_purchase_tax(odoo, line_tax_rate)
                    if line_tax_id:
                        line_tax_ids = [line_tax_id]
                        logger.info(f"[PURCHASE ORDER SYNC] {'  →'} Applied line tax ID {line_tax_id}")
                # --- PRIORITY 2: Use voucher-wide tax if no line-level tax ---
                if not line_tax_ids:
                    if tax_source == 'TALLY_RATE' or tax_source == 'LEDGER_NAME_RATE':
                        if voucher_wide_tax_id:
                            line_tax_ids = [voucher_wide_tax_id]
                            logger.info(f"[PURCHASE ORDER SYNC] No line tax, using voucher-wide tax (source={tax_source}): tax_id={voucher_wide_tax_id}")
                    # --- PRIORITY 3: Fall back to product tax only if no voucher-wide tax ---
                    elif tax_source == 'PRODUCT_FALLBACK':
                        if prod.get("supplier_taxes_id"):
                            raw_tax_ids = prod.get("supplier_taxes_id")
                            normalized_tax_ids = []
                            if isinstance(raw_tax_ids, list):
                                for item in raw_tax_ids:
                                    if isinstance(item, int):
                                        normalized_tax_ids.append(item)
                                    elif isinstance(item, (list, tuple)) and len(item) > 0 and isinstance(item[0], int):
                                        normalized_tax_ids.append(item[0])
                            elif isinstance(raw_tax_ids, int):
                                normalized_tax_ids.append(raw_tax_ids)
                            
                            if normalized_tax_ids:
                                line_tax_ids = normalized_tax_ids
                                logger.info(f"[PURCHASE ORDER SYNC] Using product tax for '{prod_name}': tax_ids={line_tax_ids}")
                
                if not line_tax_ids:
                    logger.info(f"[PURCHASE ORDER SYNC] No tax applied to '{prod_name}' (tax_source={tax_source})")
                
                # ALWAYS set tax field (even if empty) to ensure taxes are cleared when tax_source is EMPTY
                # Version-based tax field mapping
                if odoo_version in (17, 18):
                    line_vals["taxes_id"] = [(6, 0, line_tax_ids)]
                else:  # Odoo 19 and later
                    line_vals["tax_ids"] = [(6, 0, line_tax_ids)]

                order_lines.append(line_vals)

            if not order_lines:
                logger.warning(f"[PURCHASE ORDER SYNC] No valid order lines for voucher {vno}, skipping")
                continue

            # Build base values for purchase order
            base_vals = {"partner_id": partner_id}
            if vno:
                base_vals["partner_ref"] = vno
            if order_no:
                try:
                    base_vals["x_studio_tally_order_no"] = order_no
                except Exception:
                    pass
            
            line_commands = [(0, 0, ln) for ln in order_lines]
            
            # Mapping check
            record_ids = [vno, alter_id, vch_key]
            mapping = store.resolve("purchase", tally_guid=guid, tally_master_id=master_id, tally_record_ids=record_ids)
            po_id = mapping.get("odoo_id") if mapping and mapping.get("odoo_model") == "purchase.order" else None

            if po_id:
                check_odoo = odoo.read("purchase.order", [po_id], ["id"])
                if not check_odoo:
                    po_id = None
            
            if po_id is None and vno:
                existing = odoo.search("purchase.order", [["partner_ref", "=", vno]], limit=1)
                if existing:
                    check_odoo = odoo.read("purchase.order", [existing[0]], ["id"])
                    if check_odoo:
                        po_id = existing[0]

            # Create or update the purchase order
            try:
                check_odoo = odoo.search("purchase.order", [["id", "=", po_id]]) if po_id else None
                
                if check_odoo:
                    logger.info(f"[PURCHASE ORDER SYNC] Updating existing purchase order ID {po_id} for voucher {vno}")
                    update_vals = dict(base_vals)
                    # Don't use company context when updating existing records to avoid access errors
                    odoo.write("purchase.order", [po_id], update_vals)
                    commands = [(5, 0, 0)] + line_commands
                    odoo.write("purchase.order", [po_id], {"order_line": commands})
                    updated += 1
                    logger.info(f"[PURCHASE ORDER SYNC] Successfully updated purchase order ID {po_id} with {len(order_lines)} lines")
                else:
                    logger.info(f"[PURCHASE ORDER SYNC] Creating new purchase order for voucher {vno}")
                    create_vals = dict(base_vals)
                    # Set company_id only for new records
                    if odoo_company_id:
                        create_vals["company_id"] = int(odoo_company_id)
                        logger.info(f"[PURCHASE ORDER SYNC] Setting company_id to {odoo_company_id} for new purchase order")
                    create_vals["order_line"] = line_commands
                    po_id = odoo.create("purchase.order", create_vals, company_id=odoo_company_id if odoo_company_id else None)
                    created += 1
                    logger.info(f"[PURCHASE ORDER SYNC] Successfully created purchase order ID {po_id} with {len(order_lines)} lines")

                # Update mapping store
                primary_record_id = next((rid for rid in record_ids if rid), None)
                mapping_key = guid or (mapping and mapping.get("tally_guid"))
                if not mapping_key:
                    if master_id:
                        mapping_key = f"MASTER:{master_id}"
                    elif primary_record_id:
                        mapping_key = f"REC:{primary_record_id}"
                if mapping_key and po_id:
                    store.upsert(
                        "purchase",
                        mapping_key,
                        "purchase.order",
                        po_id,
                        tally_master_id=master_id if master_id else None,
                        tally_record_id=primary_record_id if primary_record_id else None
                    )
                else:
                    logger.warning(f"[PURCHASE ORDER SYNC] Missing mapping key or purchase order ID; skipping mapping store update for voucher {vno}")
            except Exception as e:
                gid = guid or vno or master_id
                logger.error(f"[PURCHASE ORDER SYNC] Error creating/updating purchase order for voucher {gid}: {e}", exc_info=True)
                store.dead_letter("purchase", gid, str(e))
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            logger.error(f"[PURCHASE ORDER SYNC] Error processing voucher {gid}: {e}", exc_info=True)
            store.dead_letter("purchase", gid, str(e))

    logger.info(f"[PURCHASE ORDER SYNC] Sync completed. Results - Created: {created}, Updated: {updated}")
    return created, updated
