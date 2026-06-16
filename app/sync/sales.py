import re
import logging
import xml.etree.ElementTree as ET # Added this import
from typing import Tuple, List, Optional
from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from .date_utils import convert_date_to_tally_format
from .invoices import _extract_line_tax_rate

logger = logging.getLogger(__name__)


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


def _resolve_variant_id(odoo: OdooClient, prod_name: str) -> Optional[int]:
    product_ids = odoo.search("product.product", [["name", "=", prod_name]], limit=1)
    if not product_ids:
        product_ids = odoo.search("product.product", [["name", "ilike", prod_name]], limit=1)
    if product_ids:
        return product_ids[0]

    tmpl_ids = odoo.search("product.template", [["name", "=", prod_name]], limit=1)
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "ilike", prod_name]], limit=1)
    if not tmpl_ids:
        try:
            tmpl_id = odoo.create(
                "product.template",
                {
                    "name": prod_name,
                    "detailed_type": "product",
                    "sale_ok": True,
                },
            )
            tmpl_ids = [tmpl_id]
        except Exception as exc:
            return None

    variant_data = odoo.read("product.template", tmpl_ids, ["product_variant_id"])
    if not variant_data:
        return None
    variant_field = variant_data[0].get("product_variant_id")
    if isinstance(variant_field, (list, tuple)) and variant_field:
        return variant_field[0]
    if isinstance(variant_field, int):
        return variant_field
    return None


def _get_or_create_sale_tax(odoo: OdooClient, rate: float) -> Optional[int]:
    """
    Finds an existing sale tax in Odoo by rate.
    1. Try exact name matches first
    2. Fall back to searching by amount value
    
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
            [["name", "=", tax_name], ["type_tax_use", "=", "sale"]],
            limit=1,
        )
        if tax_ids:
            print(f"[TAX SEARCH] Found existing sale tax by NAME: '{tax_name}' (ID: {tax_ids[0]})")
            return tax_ids[0]
    
    # If name search fails, try searching by amount value
    tax_ids = odoo.search(
        "account.tax",
        [["amount", "=", rate], ["type_tax_use", "=", "sale"]],
        limit=1,
    )
    if tax_ids:
        # Get the name for logging
        tax_data = odoo.read("account.tax", [tax_ids[0]], ["name"])
        tax_name = tax_data[0]["name"] if tax_data else f"{rate}%"
        print(f"[TAX SEARCH] Found existing sale tax by AMOUNT: '{tax_name}' = {rate}% (ID: {tax_ids[0]})")
        return tax_ids[0]
    
    print(f"[TAX SEARCH] No existing sale tax found for rate {rate}%")
    return None


def sync_sales(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None, odoo_company_name: Optional[str] = None, voucher_type_name: Optional[str] = None, voucher_fetch_parent: Optional[str] = None) -> Tuple[int, int]:
    logger.info("[SALE ORDER SYNC] Starting sync_sales process...")
    # Resolve the specific voucher type name and parent to use
    effective_voucher_name = voucher_type_name or "Sales Order"
    effective_fetch_parent = voucher_fetch_parent or "Sales Order"
    logger.info(f"[SALE ORDER SYNC] Voucher type: '{effective_voucher_name}', fetching from parent: '{effective_fetch_parent}'")
    
    # Detect Odoo version
    odoo_version = 19  # Default to 19
    if config and hasattr(config, 'odoo_version'):
        try:
            version_str = config.odoo_version
            odoo_version = int(version_str.split(".")[0])
            logger.info(f"[SALE ORDER SYNC] Detected Odoo version: {odoo_version}")
        except Exception as e:
            logger.warning(f"[SALE ORDER SYNC] Failed to parse Odoo version: {e}, defaulting to 19")
    
    # Get date range from config if available and convert to Tally format
    raw_from = config.date_from if config and hasattr(config, 'date_from') else None
    raw_to = config.date_to if config and hasattr(config, 'date_to') else None
    
    from_date = convert_date_to_tally_format(raw_from) if raw_from else None
    to_date = convert_date_to_tally_format(raw_to) if raw_to else None
    
    if from_date or to_date:
        logger.info(f"[SALE ORDER SYNC] Date conversion: '{raw_from}' -> '{from_date}', '{raw_to}' -> '{to_date}'")
        logger.info(f"[SALE ORDER SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    # Fetch Sales Order vouchers from Tally using the effective parent type
    root = tally.fetch_vouchers(effective_fetch_parent, company_name=tally_company, from_date=from_date, to_date=to_date)
    created, updated = 0, 0
    
    # Count all vouchers for diagnostic purposes and process them in a single loop
    all_vouchers = root.findall('.//VOUCHER')
    logger.info(f"[SALE ORDER SYNC] Fetched {len(all_vouchers)} total vouchers from Tally")
    
    # Client-side date filtering
    if from_date or to_date:
        filtered_vouchers = []
        for v in all_vouchers:
            vdate = _txt(v, "DATE")
            # Check if voucher date is within range
            if vdate:
                include = True
                if from_date and vdate < from_date:
                    include = False
                if to_date and vdate > to_date:
                    include = False
                if include:
                    filtered_vouchers.append(v)
                else:
                    logger.debug(f"[SALE ORDER SYNC] Filtered out voucher with date {vdate} (outside range {from_date} to {to_date})")
        
        logger.info(f"[SALE ORDER SYNC] After date filtering: {len(filtered_vouchers)} of {len(all_vouchers)} vouchers")
        all_vouchers = filtered_vouchers
    
    # Client-side voucher type filtering — match the specific selected voucher type name
    sales_order_vouchers = []
    if all_vouchers:
        for v in all_vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == effective_voucher_name.lower():
                sales_order_vouchers.append(v)
            else:
                logger.debug(f"[SALE ORDER SYNC] Skipping voucher type '{vt_raw}' (expected '{effective_voucher_name}')")
    
    
        logger.info(f"[SALE ORDER SYNC] After voucher type filtering: {len(sales_order_vouchers)} '{effective_voucher_name}' vouchers (filtered out {len(all_vouchers) - len(sales_order_vouchers)} other types)")
        all_vouchers = sales_order_vouchers
    
    voucher_types_seen = {}
    for v in all_vouchers:
        # Diagnostic part - log ALL vouchers with their dates
        vt_raw = _txt(v, "VOUCHERTYPENAME")
        vt_lower = vt_raw.lower()
        vno = _txt(v, "VOUCHERNUMBER")
        vdate = _txt(v, "DATE")
        
        # Log every voucher with its date for debugging
        logger.info(f"[SALE ORDER SYNC] Tally returned: VoucherType='{vt_raw}', VNo='{vno}', DATE='{vdate}'")
        
        voucher_types_seen[vt_lower] = voucher_types_seen.get(vt_lower, 0) + 1

        # Main processing logic
        try:
            # Only process vouchers matching the selected type
            if vt_lower != effective_voucher_name.lower():
                continue
            
            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            
            logger.info(f"[SALE ORDER SYNC] Processing voucher: vno='{vno}', guid='{guid}', master_id='{master_id}'")
            
            # --- New 4-Case Tax Resolution Logic ---
            tax_source = 'EMPTY'
            voucher_wide_tax_id = None
            total_tax_rate = 0.0
            tax_ledgers_found = False
            any_rate_tag_found = False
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
                    
                    rate_nodes = ledger_entry.findall(".//RATEOFINVOICETAX")
                    if any(node is not None and node.text and node.text.strip() for node in rate_nodes):
                        any_rate_tag_found = True
                        for rate_node in rate_nodes:
                            if rate_node is not None and rate_node.text and rate_node.text.strip():
                                rate_text = rate_node.text.strip()
                                m = re.search(r"[-+]?\d*\.?\d+", rate_text)
                                if m:
                                    try:
                                        total_tax_rate += float(m.group())
                                    except (ValueError, TypeError):
                                        pass
                    
                    # If no RATEOFINVOICETAX found, try to extract from ledger name and accumulate
                    if not any_rate_tag_found:
                        extracted_rate = _extract_percentage_from_ledger_name(ledger_name)
                        if extracted_rate is not None:
                            if ledger_name_rate is None:
                                ledger_name_rate = 0.0
                            ledger_name_rate += extracted_rate
                            logger.info(f"[SALE ORDER SYNC] Extracted rate from ledger name '{ledger_name}': {extracted_rate}% (cumulative: {ledger_name_rate}%)")

            # Priority order: TALLY_RATE > LEDGER_NAME_RATE > PRODUCT_FALLBACK > EMPTY
            if any_rate_tag_found:
                tax_source = 'TALLY_RATE'
                voucher_wide_tax_id = _get_or_create_sale_tax(odoo, total_tax_rate)
                if voucher_wide_tax_id is None:
                    tax_source = 'EMPTY'
                    logger.warning(f"[SALE ORDER SYNC] Failed to create/find tax for rate {total_tax_rate}%, falling back to EMPTY")
                else:
                    logger.info(f"[SALE ORDER SYNC] Using Tally tax rate: {total_tax_rate}% (tax_id={voucher_wide_tax_id})")
            elif tax_ledgers_found and ledger_name_rate is not None:
                tax_source = 'LEDGER_NAME_RATE'
                voucher_wide_tax_id = _get_or_create_sale_tax(odoo, ledger_name_rate)
                if voucher_wide_tax_id is None:
                    tax_source = 'EMPTY'
                    logger.warning(f"[SALE ORDER SYNC] Failed to create/find tax for ledger name rate {ledger_name_rate}%, falling back to EMPTY")
                else:
                    logger.info(f"[SALE ORDER SYNC] Using tax from ledger name: {ledger_name_rate}% (tax_id={voucher_wide_tax_id})")
            elif tax_ledgers_found:
                tax_source = 'PRODUCT_FALLBACK'
                logger.info(f"[SALE ORDER SYNC] Tax ledgers found but no rate tag, using product fallback")
            else:
                logger.info(f"[SALE ORDER SYNC] No tax information found, tax_source={tax_source}")
            # --- End of Tax Resolution Logic ---

            order_no = _txt(v, "REFERENCE")
            partner_name = _txt(v, "PARTYLEDGERNAME") or _txt(v, "PARTYNAME")

            if not partner_name:
                logger.warning(f"[SALE ORDER SYNC] Skipping voucher {vno}: no partner name found")
                continue

            partner_ids = odoo.search("res.partner", [["name", "=", partner_name]], limit=1)

            if not partner_ids:
                logger.warning(f"[SALE ORDER SYNC] Skipping voucher {vno}: partner '{partner_name}' not found in Odoo")
                continue

            partner_id = partner_ids[0]
            logger.info(f"[SALE ORDER SYNC] Matched partner '{partner_name}' (ID: {partner_id})")

            pricelist_id = None
            price_level = _txt(v, "PRICELEVEL")
            if price_level:
                pl_ids = odoo.search("product.pricelist", [["name", "=", price_level]], limit=1)
                pricelist_id = pl_ids[0] if pl_ids else None
                if pricelist_id:
                    logger.info(f"[SALE ORDER SYNC] Using pricelist '{price_level}' (ID: {pricelist_id})")
                else:
                    logger.warning(f"[SALE ORDER SYNC] Pricelist '{price_level}' not found in Odoo")

            order_lines = []
            inventory_entries = v.findall(".//ALLINVENTORYENTRIES.LIST")
            logger.info(f"[SALE ORDER SYNC] Found {len(inventory_entries)} inventory entries")
            
            for e in inventory_entries:
                prod_name = _txt(e, "STOCKITEMNAME")
                qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY") or _txt(e, "BILLEDQTY"))
                rate = _parse_rate(_txt(e, "RATE"))
                disc = 0.0
                dtext = _txt(e, "DISCOUNT")
                if dtext:
                    try:
                        disc = float(dtext.strip())
                    except Exception:
                        disc = 0.0

                variant_id = _resolve_variant_id(odoo, prod_name)
                if not variant_id:
                    logger.warning(f"[SALE ORDER SYNC] Product '{prod_name}' not found, skipping line")
                    continue
                
                # --- PRIORITY 1: Extract tax from line item's detailed view ---
                line_tax_ids = []
                line_tax_rate = _extract_line_tax_rate(e)
                if line_tax_rate is not None and line_tax_rate > 0:
                    logger.info(f"[SALE ORDER SYNC] Line-level tax found for '{prod_name}': {line_tax_rate}% (from detailed view)")
                    line_tax_id = _get_or_create_sale_tax(odoo, line_tax_rate)
                    if line_tax_id:
                        line_tax_ids = [line_tax_id]
                        logger.info(f"[SALE ORDER SYNC] {'  →'} Applied line tax ID {line_tax_id}")
                # --- PRIORITY 2: Use voucher-wide tax if no line-level tax ---
                if not line_tax_ids:
                    if tax_source == 'TALLY_RATE' or tax_source == 'LEDGER_NAME_RATE':
                        if voucher_wide_tax_id:
                            line_tax_ids = [voucher_wide_tax_id]
                            logger.info(f"[SALE ORDER SYNC] No line tax, using voucher-wide tax (source={tax_source}): tax_id={voucher_wide_tax_id}")
                    # --- PRIORITY 3: Fall back to product tax only if no voucher-wide tax ---
                    elif tax_source == 'PRODUCT_FALLBACK':
                        product_data = odoo.read("product.product", [variant_id], ["taxes_id"])
                        if product_data and product_data[0].get("taxes_id"):
                            raw_tax_ids = product_data[0]["taxes_id"]
                            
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
                                logger.info(f"[SALE ORDER SYNC] Using product tax for '{prod_name}': tax_ids={line_tax_ids}")
                
                if not line_tax_ids:
                    logger.info(f"[SALE ORDER SYNC] No tax applied to '{prod_name}' (tax_source={tax_source})")
                
                vals = {
                    "product_id": variant_id,
                    "product_uom_qty": qty,
                    "price_unit": rate,
                    "discount": disc,
                }
                # ALWAYS set tax field (even if empty) to ensure taxes are cleared when tax_source is EMPTY
                # Version-based tax field mapping
                if odoo_version in (17, 18):
                    vals["tax_id"] = [(6, 0, line_tax_ids)]
                else:  # Odoo 19 and later
                    vals["tax_ids"] = [(6, 0, line_tax_ids)]
                order_lines.append(vals)

            base_vals = {"partner_id": partner_id}
            if vno:
                base_vals["client_order_ref"] = vno
            if order_no:
                base_vals["x_studio_tally_order_no"] = order_no
            if pricelist_id:
                base_vals["pricelist_id"] = pricelist_id

            line_commands = []
            for line in order_lines:
                line_vals = {
                    "product_id": line["product_id"],
                    "product_uom_qty": line["product_uom_qty"],
                    "price_unit": line["price_unit"],
                    "discount": line["discount"],
                }
                # ALWAYS set tax field (even if empty) to ensure taxes are cleared when tax_source is EMPTY
                # Version-based tax field mapping
                if odoo_version in (17, 18):
                    line_vals["tax_id"] = line["tax_id"]
                else:  # Odoo 19 and later
                    line_vals["tax_ids"] = line["tax_ids"]
                line_commands.append((0, 0, line_vals))

            if not partner_id:
                continue

            record_ids = [vno, alter_id, vch_key]
            so_id: Optional[int] = None
            mapping = store.resolve("sale", tally_guid=guid, tally_master_id=master_id, tally_record_ids=record_ids)
            if mapping and mapping.get("odoo_model") == "sale.order":
                candidate = mapping.get("odoo_id")
                if isinstance(candidate, int):
                    check_odoo = odoo.read("sale.order", [candidate], ["id"])
                    if check_odoo:
                        so_id = candidate
                    else:
                        so_id = None

            if so_id is None and vno:
                existing = odoo.search("sale.order", [["client_order_ref", "=", vno]], limit=1)
                if existing:
                    check_odoo = odoo.read("sale.order", [existing[0]], ["id"])
                    if check_odoo:
                        so_id = existing[0]

            check_odoo = odoo.search("sale.order", [["id", "=", so_id]]) if so_id else None
            
            if check_odoo:
                # Skip update if ALTERID hasn't changed (voucher unmodified in Tally)
                stored_alter_id = mapping.get("tally_alter_id") if mapping else None
                if stored_alter_id and alter_id and stored_alter_id == alter_id:
                    logger.info(f"[SALE ORDER SYNC] Skipping voucher {vno} (ALTERID {alter_id} unchanged)")
                    continue
                logger.info(f"[SALE ORDER SYNC] Updating existing sale order ID {so_id} for voucher {vno} (ALTERID changed: {stored_alter_id} -> {alter_id})")
                update_vals = dict(base_vals)
                # Don't use company context when updating existing records to avoid access errors
                odoo.write("sale.order", [so_id], update_vals)
                commands = [(5, 0, 0)] + line_commands if line_commands else [(5, 0, 0)]
                odoo.write("sale.order", [so_id], {"order_line": commands})
                updated += 1
                logger.info(f"[SALE ORDER SYNC] Successfully updated sale order ID {so_id} with {len(order_lines)} lines")
            else:
                logger.info(f"[SALE ORDER SYNC] Creating new sale order for voucher {vno}")
                create_vals = dict(base_vals)
                # Set company_id only for new records
                if odoo_company_id:
                    create_vals["company_id"] = int(odoo_company_id)
                    logger.info(f"[SALE ORDER SYNC] Setting company_id to {odoo_company_id} for new sale order")
                if line_commands:
                    create_vals["order_line"] = line_commands
                so_id = odoo.create("sale.order", create_vals, company_id=odoo_company_id if odoo_company_id else None)
                created += 1
                logger.info(f"[SALE ORDER SYNC] Successfully created sale order ID {so_id} with {len(order_lines)} lines")

            primary_record_id = next((rid for rid in record_ids if rid), None)
            mapping_key = guid or (mapping and mapping.get("tally_guid"))
            if not mapping_key:
                if master_id:
                    mapping_key = f"MASTER:{master_id}"
                elif primary_record_id:
                    mapping_key = f"REC:{primary_record_id}"
            if mapping_key and so_id:
                store.upsert(
                    "sale",
                    mapping_key,
                    "sale.order",
                    so_id,
                    tally_master_id=master_id if master_id else None,
                    tally_record_id=primary_record_id if primary_record_id else None,
                    tally_alter_id=alter_id if alter_id else None
                )
            else:
                logger.warning(f"[SALE ORDER SYNC] Missing mapping key or sale order ID; skipping mapping store update for voucher {vno}")
        except Exception as e:
            gid = guid or vno or master_id
            logger.error(f"[SALE ORDER SYNC] Error processing voucher {gid}: {e}", exc_info=True)
            store.dead_letter("sale", gid, str(e))
    
    logger.info(f"[SALE ORDER SYNC] Sync completed. Voucher types seen: {voucher_types_seen}")
    logger.info(f"[SALE ORDER SYNC] Results - Created: {created}, Updated: {updated}")
    return created, updated
