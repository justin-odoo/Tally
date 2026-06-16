from typing import Tuple, Optional, Dict, Any, List
from datetime import date

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format

# Reuse common helpers from invoices module
from .invoices import (_txt, _parse_tally_date, _resolve_partner_id, _parse_rate, _parse_qty, 
                       _resolve_variant_id, _extract_voucher_taxes, _get_or_create_sale_tax, 
                       _get_or_create_purchase_tax, _extract_sales_ledger, _resolve_account_id,
                       _create_picking_from_voucher, _set_partner_ledger_account,
                       _update_partner_ledger_on_move, _extract_line_tax_rate)


def _resolve_journal_from_account(odoo, account_id: int, company_id=None):
    """
    Find the Odoo journal whose default_account_id matches the given account.
    This maps a Tally ledger (resolved to account.account) to the correct journal.
    """
    if not account_id:
        return None
    domain = [["default_account_id", "=", account_id]]
    if company_id:
        domain.append(["company_id", "=", company_id])
    journal_ids = odoo.search("account.journal", domain, limit=1)
    if journal_ids:
        # Read journal name for logging
        try:
            jdata = odoo.read("account.journal", [journal_ids[0]], ["name", "code"])
            jname = jdata[0].get("name") if jdata else "Unknown"
            jcode = jdata[0].get("code") if jdata else "N/A"
            print(f"[JOURNAL RESOLVE] + Found journal '{jname}' (code: {jcode}, ID: {journal_ids[0]}) for account ID {account_id}")
        except Exception:
            pass
        return journal_ids[0]
    print(f"[JOURNAL RESOLVE] ⚠ No journal found with default_account_id={account_id}")
    return None


def _build_refund_lines(odoo: OdooClient, voucher_node, tax_type: str = "sale", company_id: Optional[int] = None, account_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Build refund/credit note lines from Tally voucher with tax and discount handling.
    Unlike _build_move_lines, this preserves the sign of quantities from Tally
    and then takes absolute value, as Tally stores credit notes with negative quantities.
    
    Args:
        odoo: Odoo client
        voucher_node: XML node of the voucher
        tax_type: "sale" for credit notes, "purchase" for debit notes
        company_id: Company ID for multi-company support
        account_id: Optional account ID to use for all refund lines (sales/purchase ledger from Tally)
    
    Tax Logic:
        1. If tax ledger (CGST/SGST/IGST) with RATEOFINVOICETAX: Use summed Tally rate
        2. If tax ledger without RATEOFINVOICETAX: Use product's configured tax
        3. If no tax ledger: Keep line tax empty
    """
    # Extract voucher-level tax information
    tax_source, total_tax_rate = _extract_voucher_taxes(voucher_node)
    print(f"[REFUND TAX] tax_source: {tax_source}")
    print(f"[REFUND TAX] total_tax_rate: {total_tax_rate}")
    
    # Get or create tax if needed
    voucher_tax_id = None
    if tax_source == 'TALLY_RATE':
        if tax_type == "sale":
            voucher_tax_id = _get_or_create_sale_tax(odoo, total_tax_rate, company_id=company_id)
        else:  # purchase
            voucher_tax_id = _get_or_create_purchase_tax(odoo, total_tax_rate, company_id=company_id)
        
        if voucher_tax_id is None:
            print(f"[REFUND TAX] Failed to get/create tax for rate {total_tax_rate}, falling back to EMPTY")
            tax_source = 'EMPTY'
        else:
            print(f"[REFUND TAX] Using Tally tax rate: {total_tax_rate}% (tax_id: {voucher_tax_id})")
    elif tax_source == 'PRODUCT_FALLBACK':
        print(f"[REFUND TAX] Tax ledger found without rate, will use product's configured tax")
    else:  # EMPTY
        print(f"[REFUND TAX] No tax ledger found, lines will have no tax")
    
    lines: List[Dict[str, Any]] = []
    for e in voucher_node.findall(".//ALLINVENTORYENTRIES.LIST"):
        prod_name = _txt(e, "STOCKITEMNAME")
        qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY"))
        rate = _parse_rate(_txt(e, "RATE"))
        discount = _parse_rate(_txt(e, "DISCOUNT"))  # Extract discount from Tally
        
        # For credit/debit notes, Tally stores quantities as negative
        # We need the absolute value for Odoo refunds (move_type handles the sign)
        qty = abs(qty)
        rate = abs(rate)  # Also ensure rate is positive
        
        if not prod_name:
            continue

        # If qty and rate are not mentioned in Tally, use AMOUNT as rate and qty as 1
        if qty == 0 and rate == 0:
            # Try to get amount from inventory entry
            amt_str = _txt(e, "AMOUNT")
            if amt_str:
                try:
                    amt_val = abs(float(amt_str.replace(",", "").strip()))
                    if amt_val > 0:
                        rate = amt_val
                        qty = 1
                        print(f"[REFUND LINE] Qty and rate not specified for '{prod_name}', using AMOUNT={amt_val} as rate with qty=1")
                except (ValueError, TypeError):
                    pass
            if qty == 0:
                qty = 1
                print(f"[REFUND LINE] Qty not specified for '{prod_name}', defaulting to 1")
        elif qty == 0:
            qty = 1
            print(f"[REFUND LINE] Qty not specified for '{prod_name}', defaulting to 1")
        elif rate == 0:
            # Rate not specified but qty exists — try to get amount and derive rate
            amt_str = _txt(e, "AMOUNT")
            if amt_str:
                try:
                    amt_val = abs(float(amt_str.replace(",", "").strip()))
                    if amt_val > 0:
                        rate = amt_val / qty
                        print(f"[REFUND LINE] Rate not specified for '{prod_name}', derived rate={rate} from AMOUNT={amt_val}/qty={qty}")
                except (ValueError, TypeError):
                    pass
        variant_id = _resolve_variant_id(odoo, prod_name, company_id=company_id)
        if not variant_id:
            continue
        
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
            print(f"[REFUND LINE TAX] Line-level tax found for '{prod_name}': {line_tax_rate}% (from detailed view)")
            if tax_type == "sale":
                line_tax_id = _get_or_create_sale_tax(odoo, line_tax_rate, company_id=company_id)
            else:
                line_tax_id = _get_or_create_purchase_tax(odoo, line_tax_rate, company_id=company_id)
            if line_tax_id:
                line_tax_ids = [line_tax_id]
                print(f"[REFUND LINE TAX] {'  →'} Applied line tax ID {line_tax_id}")
        # --- PRIORITY 2: Use voucher-wide tax if no line-level tax ---
        if not line_tax_ids:
            if tax_source == 'TALLY_RATE':
                if voucher_tax_id:
                    line_tax_ids = [voucher_tax_id]
                    print(f"[REFUND LINE TAX] No line tax, using voucher-wide tax (source={tax_source}): tax_id={voucher_tax_id}")
            # --- PRIORITY 3: Fall back to product tax only if no voucher-wide tax ---
            elif tax_source == 'PRODUCT_FALLBACK':
                if prod_data.get(tax_field):
                    raw_tax_ids = prod_data[tax_field]
                    candidate_ids = []
                    if isinstance(raw_tax_ids, list):
                        for item in raw_tax_ids:
                            if isinstance(item, int):
                                candidate_ids.append(item)
                            elif isinstance(item, (list, tuple)) and len(item) > 0 and isinstance(item[0], int):
                                candidate_ids.append(item[0])
                    elif isinstance(raw_tax_ids, int):
                        candidate_ids.append(raw_tax_ids)

                    if candidate_ids and company_id:
                        try:
                            tax_data = odoo.read("account.tax", candidate_ids, ["company_id"])
                            for tax_rec in (tax_data or []):
                                tax_company = tax_rec.get("company_id")
                                tax_company_id = tax_company[0] if isinstance(tax_company, (list, tuple)) and tax_company else tax_company
                                if tax_company_id == int(company_id):
                                    line_tax_ids.append(tax_rec["id"])
                            if line_tax_ids:
                                print(f"[REFUND LINE TAX] Using product tax for '{prod_name}': {len(line_tax_ids)} company-matched tax(es)")
                            else:
                                print(f"[REFUND LINE TAX] No taxes from product match company {company_id}, clearing taxes")
                        except Exception as tax_err:
                            print(f"[REFUND LINE TAX] Could not filter taxes by company: {tax_err}, using all candidate taxes")
                            line_tax_ids = candidate_ids
                    else:
                        line_tax_ids = candidate_ids
                        if line_tax_ids:
                            print(f"[REFUND LINE TAX] Using product tax for '{prod_name}': tax_ids={line_tax_ids}")
        
        if not line_tax_ids:
            print(f"[REFUND LINE TAX] No tax applied to '{prod_name}' (tax_source={tax_source})")
        
        line_vals = {
            "product_id": variant_id,
            "name": prod_data.get("display_name") or prod_name,
            "quantity": qty,
            "price_unit": rate,
        }
        
        # Add discount if present (Odoo expects discount as percentage)
        if discount and discount > 0:
            line_vals["discount"] = abs(discount)
            print(f"[REFUND LINE] Applied discount {discount}% to product '{prod_name}'")
        
        # Add UOM if available
        if uom_id:
            line_vals["product_uom_id"] = uom_id
        
        # ALWAYS set tax_ids field (even if empty) to ensure taxes are cleared when tax_source is EMPTY
        # This prevents existing taxes (from invoice lines or product defaults) from persisting
        line_vals["tax_ids"] = [(6, 0, line_tax_ids)]
        
        # Set account_id if provided (from Tally sales/purchase ledger)
        if account_id:
            line_vals["account_id"] = account_id
            print(f"[REFUND LINE] Using account ID {account_id} for product '{prod_name}'")
        
        lines.append(line_vals)
    return lines



def _extract_amount_from_voucher(v) -> float:
    """
    Extract the actual voucher amount (party ledger amount) from Tally voucher.
    For credit/debit notes, we want the party amount, not internal accounting entries.
    """
    total = 0.0
    
    # Try 1: Look for BILLALLOCATIONS amounts (most reliable for credit/debit notes)
    for amt_el in v.findall('.//BILLALLOCATIONS.LIST/AMOUNT'):
        try:
            amt = float(str(amt_el.text).strip())
            total += abs(amt)  # Use absolute value
        except Exception:
            try:
                total += abs(_parse_rate(amt_el.text or ''))
            except Exception:
                pass
    
    # Try 2: Get party ledger amount from ALLLEDGERENTRIES
    # For credit/debit notes, the party ledger entry is the actual voucher amount
    if total == 0.0:
        amounts = []
        party_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
        print(f"[AMOUNT EXTRACTION] Looking for party: '{party_name}'")
        
        for ledger_entry in v.findall('.//ALLLEDGERENTRIES.LIST'):
            ledger_name = _txt(ledger_entry, "LEDGERNAME")
            amt_el = ledger_entry.find("AMOUNT")
            
            if amt_el is not None and amt_el.text:
                try:
                    amt = float(str(amt_el.text).strip())
                    amounts.append((ledger_name, amt))
                    print(f"[AMOUNT EXTRACTION] Found ledger '{ledger_name}': {amt}")
                    
                    # Only sum the party ledger amount (skip internal accounting entries)
                    if party_name and ledger_name == party_name:
                        total += abs(amt)
                        print(f"[AMOUNT EXTRACTION] + MATCHED party ledger '{ledger_name}': {amt}")
                except Exception:
                    pass
        
        if amounts and total == 0.0:
            # Fallback: if no party match, sum all amounts
            print(f"[AMOUNT EXTRACTION] ⚠ No party match for '{party_name}', summing all ledger amounts")
            total = sum(abs(amt) for _, amt in amounts)
    
    # Try 3: Look for LEDGERENTRIES.LIST/AMOUNT (alternative structure)
    if total == 0.0:
        for amt_el in v.findall('.//LEDGERENTRIES.LIST/AMOUNT'):
            try:
                amt = float(str(amt_el.text).strip())
                total += abs(amt)
            except Exception:
                try:
                    total += abs(_parse_rate(amt_el.text or ''))
                except Exception:
                    pass
    
    # Try 4: Look for direct AMOUNT field
    if total == 0.0:
        amt_el = v.find('.//AMOUNT')
        if amt_el is not None and amt_el.text:
            try:
                total = abs(float(str(amt_el.text).strip()))
            except Exception:
                try:
                    total = abs(_parse_rate(amt_el.text or ''))
                except Exception:
                    pass
    
    print(f"[AMOUNT EXTRACTION] Final extracted amount: {total}")
    return abs(total)


def _find_against_ref(v) -> str:
    # Try several common Tally fields that may store the "against" invoice reference
    candidates = [
        # Prefer explicit 'against' fields and bill-allocation names which usually contain
        # the Agst Ref shown in the Tally UI.
        "AGAINSTREF",
        "AGAINSTVOUCHERNUMBER",
        "ADJUSTEDVOUCHERNUMBER",
        # Common nested bill allocation where Tally stores the invoice number
        "BILLALLOCATIONS.LIST/NAME",
        "ALLLEDGERENTRIES.LIST/BILLALLOCATIONS.LIST/NAME",
        "ALLINVENTORYENTRIES.LIST/BILLALLOCATIONS.LIST/NAME",
        # Generic fields that sometimes hold invoice/reference numbers
        "REFERENCE",
        "INVOICENO",
        "INVOICENUMBER",
        "INVOICEREFERENCENO",
        "REFERENCENO",
    ]
    for c in candidates:
        vtxt = _txt(v, c)
        if vtxt:
            return vtxt
    return ""


def _read_invoice_lines_for_ref(odoo: OdooClient, inv_id: int) -> List[Dict[str, Any]]:
    # Read existing invoice lines and convert to account.move line vals for refund
    data = odoo.read("account.move", [inv_id], ["invoice_line_ids", "partner_id", "name"]) or [{}]
    inv_name = data[0].get("name") if data else None
    line_ids = data[0].get("invoice_line_ids", []) if data else []
    lines = []
    if not line_ids:
        return []
    existing = odoo.read("account.move.line", line_ids, ["product_id", "name", "quantity", "price_unit", "product_uom_id"]) or []
    for ex in existing:
        prod = ex.get("product_id")
        pid = None
        if isinstance(prod, list) and prod:
            pid = prod[0]
        elif isinstance(prod, int):
            pid = prod

        uom = ex.get("product_uom_id")
        uom_id = None
        if isinstance(uom, list) and uom:
            uom_id = uom[0]
        elif isinstance(uom, int):
            uom_id = uom

        ln = {
            "product_id": pid,
            "name": ex.get("name") or "",
            "quantity": abs(ex.get("quantity") or 0.0),
            "price_unit": ex.get("price_unit") or 0.0,
        }
        if uom_id:
            ln["product_uom_id"] = uom_id
        lines.append(ln)
    return lines


def sync_credit_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:

    """
    Sync Tally Credit Note vouchers to Odoo credit notes with special handling:
    - Try to read the "against" reference from the Tally voucher
    - If it matches an Odoo customer invoice's `x_studio_tally_sales_no`, create a credit note
      based on that invoice (lines copied from original invoice) so it effectively refunds it.
    - If no match or invoice not found, fall back to creating a standalone refund using
      the voucher lines (legacy flow).
    """

    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[CREDIT NOTE SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Credit Note", company_name=tally_company, from_date=from_date, to_date=to_date)

    odoo.authenticate()
    created, updated = 0, 0

    # Diagnostic: report how many vouchers were returned
    vouchers = root.findall(".//VOUCHER")
    print(f"[CREDIT NOTE SYNC] Fetched {len(vouchers)} total vouchers from Tally for type 'Credit Note'")
    
    # Client-side date filtering (Tally XML-RPC may not always respect date filters)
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
        
        print(f"[CREDIT NOTE SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering (Tally's SVCURRENTVOUCHERTYPE doesn't work reliably)
    credit_note_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "credit note":
                credit_note_vouchers.append(v)
    
        print(f"[CREDIT NOTE SYNC] After voucher type filtering: {len(credit_note_vouchers)} Credit Note vouchers (filtered out {len(vouchers) - len(credit_note_vouchers)} other types)")
        vouchers = credit_note_vouchers

    for v in vouchers:
        try:
            vt = (_txt(v, "VOUCHERTYPENAME") or "").strip().lower()
            # Diagnostic: print voucher type and number to help troubleshooting
            vno_dbg = _txt(v, "VOUCHERNUMBER")
            #print(f"[CREDIT NOTE SYNC] Processing voucher {vno_dbg} with VOUCHERTYPENAME='{vt}'")
            if vt != "credit note":
                #print(f"[CREDIT NOTE SYNC] Skipping voucher {vno_dbg} because type != 'credit note'")
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            vno = _txt(v, "VOUCHERNUMBER")
            p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date = _parse_tally_date(_txt(v, "DATE"))

            # Try to find the 'against' invoice reference in the voucher
            against_ref = _find_against_ref(v)
            if against_ref:
                print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} against_ref='{against_ref}'")
            else:
                print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} has no against_ref candidates; attempting heuristic scan for invoice refs in voucher text")
                # Heuristic: scan voucher XML text for any known Odoo invoice x_studio_tally_sales_no
                try:
                    # Gather candidate invoices which have x_studio_tally_sales_no set
                    inv_candidates = odoo.search_read(
                        "account.move",
                        [["move_type", "=", "out_invoice"], ["x_studio_tally_sales_no", "!=", False]],
                        ["id", "x_studio_tally_sales_no", "name"],
                        limit=0,
                    )
                    # Build a single string of voucher textual content to search in
                    text_parts = []
                    for elem in v.iter():
                        if elem.text:
                            text_parts.append(str(elem.text))
                    voucher_text = " ".join(text_parts)
                    lower_vtext = voucher_text.lower()
                    for inv in inv_candidates:
                        candidate_ref = inv.get("x_studio_tally_sales_no")
                        if not candidate_ref:
                            continue
                        if str(candidate_ref).lower() in lower_vtext:
                            against_ref = str(candidate_ref)
                            print(f"[CREDIT NOTE SYNC] Heuristic match found in voucher {vno_dbg}: against_ref='{against_ref}' -> invoice id={inv.get('id')}")
                            break
                except Exception as e:
                    print(f"[CREDIT NOTE SYNC] Heuristic scan failed: {e}")
                finally:
                    if not against_ref:
                        # Print a short excerpt of voucher text to aid debugging
                        excerpt = (voucher_text[:400] + "...") if len(voucher_text) > 400 else voucher_text
                        print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} text excerpt for debug: {excerpt}")

            partner_id = _resolve_partner_id(odoo, p_name)
            print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} PARTYNAME='{p_name}'")
            partner_id = _resolve_partner_id(odoo, p_name)
            print(f"[CREDIT NOTE SYNC] Resolved partner_id={partner_id} for voucher {vno_dbg}")
            if not partner_id:
                gid = guid or vno or master_id
                store.dead_letter("credit_note", gid, f"Partner not found: {p_name}")
                print(f"[CREDIT NOTE SYNC] Partner not found for voucher {vno_dbg}, wrote dead letter")
                continue

            # Map partner's receivable account to their specific COA ledger (same name as partner)
            # This replaces the generic "Debtors" account in the journal item
            try:
                _set_partner_ledger_account(odoo, partner_id, p_name, "receivable", company_id=odoo_company_id)
            except Exception as e:
                print(f"[CREDIT NOTE SYNC] WARNING - Could not set partner ledger account: {e}")
            
            # Extract sales ledger from Tally voucher and resolve to Odoo account
            sales_ledger_name = _extract_sales_ledger(v, p_name, voucher_type="sale")
            sales_account_id = None
            journal_id = None
            if sales_ledger_name:
                sales_account_id = _resolve_account_id(odoo, sales_ledger_name, company_id=odoo_company_id)
                if sales_account_id:
                    print(f"[CREDIT NOTE SYNC] + Resolved sales account '{sales_ledger_name}' to account ID {sales_account_id} for voucher {vno_dbg}")
                    # Resolve journal from the account so Odoo uses the correct journal instead of default 'Sales'
                    journal_id = _resolve_journal_from_account(odoo, sales_account_id, company_id=odoo_company_id)
                    if journal_id:
                        print(f"[CREDIT NOTE SYNC] + Mapped journal ID {journal_id} from Tally ledger '{sales_ledger_name}' for voucher {vno_dbg}")
                    else:
                        print(f"[CREDIT NOTE SYNC] ⚠ No journal found for account ID {sales_account_id}, will use Odoo default journal")
                else:
                    print(f"[CREDIT NOTE SYNC] ⚠ Sales ledger '{sales_ledger_name}' not found in Odoo Chart of Accounts for voucher {vno_dbg}")
            else:
                print(f"[CREDIT NOTE SYNC] ⚠ No sales ledger found in voucher {vno_dbg}, account will use product defaults")

            # If we have an against_ref, attempt to find a matching invoice by x_studio_tally_sales_no
            matched = False
            if against_ref:
                try:
                    inv_ids = odoo.search(
                        "account.move",
                        [["x_studio_tally_sales_no", "=", against_ref], ["move_type", "=", "out_invoice"]],
                        limit=1,
                    )
                    if not inv_ids:
                        print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} against_ref='{against_ref}' DID NOT match any Odoo invoice x_studio_tally_sales_no")
                        # Create a refund using the against_ref as the origin so the ref shows the expected format
                        try:
                            lines = _build_refund_lines(odoo, v, tax_type="sale", company_id=odoo_company_id, account_id=sales_account_id)
                            if not lines:
                                amt = _extract_amount_from_voucher(v)
                                if amt and amt > 0.0:
                                    single_line = {"name": f"Credit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                                    lines = [single_line]

                            invoice_lines_cmds = [(0, 0, ln) for ln in lines] if lines else []
                            vals: Dict[str, Any] = {
                                "move_type": "out_refund",
                                "partner_id": partner_id,
                                "invoice_line_ids": invoice_lines_cmds,
                            }
                            if inv_date:
                                vals["invoice_date"] = inv_date
                            # Use the Tally against_ref as the origin so UI shows 'Reversal of: {against_ref}, DAMAGE'
                            vals["ref"] = f"Reversal of: {against_ref}, DAMAGE"
                            vals["invoice_origin"] = against_ref
                            # Set journal from Tally ledger mapping
                            if journal_id:
                                vals["journal_id"] = journal_id
                            # Set company_id only for new records
                            if odoo_company_id:
                                vals["company_id"] = int(odoo_company_id)
                            
                            # Check if credit note already exists by mapping BEFORE creating
                            primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                            mapping_key = guid or primary_record_id or master_id or vno
                            mapping = store.resolve("credit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                            move_id = mapping.get("odoo_id") if mapping else None
                            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                    
                            if exists:
                                # Update existing credit note
                                odoo.write("account.move", [move_id], vals)
                                updated += 1
                                print(f"[CREDIT NOTE SYNC] Updated existing credit note {move_id} for voucher {vno_dbg}")
                            else:
                                # Create new credit note
                                move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                created += 1
                                print(f"[CREDIT NOTE SYNC] Created credit note {move_id} for voucher {vno_dbg} using against_ref '{against_ref}'")
                    
                            if move_id and mapping_key:
                                store.upsert(
                                    "credit_note",
                                    mapping_key,
                                    "account.move",
                                    move_id,
                                    tally_master_id=master_id or None,
                                    tally_record_id=primary_record_id or None,
                                )
                            # Create receipt picking for credit note (goods returned by customer)
                            if move_id:
                                try:
                                    picking_id = _create_picking_from_voucher(
                                        odoo, store, v, partner_id, vno, inv_date,
                                        picking_code="incoming",
                                        odoo_company_id=odoo_company_id,
                                        origin_ref=vno,
                                        create_pickings=config.create_pickings if config else True,
                                    )
                                    if picking_id:
                                        print(f"[CREDIT NOTE RECEIPT] Created picking {picking_id} for credit note {move_id}")
                                except Exception as e:
                                    print(f"[CREDIT NOTE SYNC] WARNING - Could not create receipt picking for credit note {move_id}: {e}")
                                # Update journal item receivable line to use partner-specific ledger account
                                try:
                                    _update_partner_ledger_on_move(odoo, move_id, p_name, "receivable", company_id=odoo_company_id)
                                except Exception as e:
                                    print(f"[CREDIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                            # move on to next voucher
                            continue
                        except Exception as e:
                            gid = guid or vno or master_id
                            store.dead_letter("credit_note", gid, f"Error creating credit note from against_ref fallback: {e}")
                            print(f"[CREDIT NOTE SYNC] Error creating credit note for voucher {vno_dbg} from against_ref '{against_ref}': {e}")
                        # fall through to normal behavior if creation failed
                    else:
                        inv_id = inv_ids[0]
                        # Log the matched invoice and its x_studio_tally_sales_no value
                        try:
                            inv_read = odoo.read("account.move", [inv_id], ["x_studio_tally_sales_no", "name"]) or [{}]
                            inv_ref_val = inv_read[0].get("x_studio_tally_sales_no") if inv_read else None
                            inv_name = inv_read[0].get("name") if inv_read else None
                            print(f"[CREDIT NOTE SYNC] Matched Odoo invoice id={inv_id}, name={inv_name}, x_studio_tally_sales_no={inv_ref_val}")
                        except Exception:
                            inv_ref_val = None
                            print(f"[CREDIT NOTE SYNC] Matched Odoo invoice id={inv_id} (failed to read fields)")
                        # Read original invoice's partner and lines
                        inv_data = odoo.read("account.move", [inv_id], ["partner_id", "name", "state"]) or [{}]
                        inv_name = inv_data[0].get("name") if inv_data else None
                        inv_state = inv_data[0].get("state") if inv_data else None
                        # If invoice is not posted, attempt to post it so reversal/wizard works
                        try:
                            if inv_state and inv_state != "posted":
                                print(f"[CREDIT NOTE SYNC] Posting matched invoice {inv_id} (state={inv_state})")
                                try:
                                    odoo.execute_kw("account.move", "action_post", [[inv_id]], {})
                                    print(f"[CREDIT NOTE SYNC] Posted invoice {inv_id}")
                                    # Re-read the invoice after posting to pick up generated `name`/sequence
                                    try:
                                        inv_read = odoo.read("account.move", [inv_id], ["x_studio_tally_sales_no", "name"]) or [{}]
                                        inv_ref_val = inv_read[0].get("x_studio_tally_sales_no") if inv_read else None
                                        inv_name = inv_read[0].get("name") if inv_read else None
                                        print(f"[CREDIT NOTE SYNC] Re-read invoice after post id={inv_id}, name={inv_name}, x_studio_tally_sales_no={inv_ref_val}")
                                    except Exception:
                                        pass
                                except Exception as e:
                                    print(f"[CREDIT NOTE SYNC] Failed to post invoice {inv_id}: {e}")
                        except Exception:
                            pass

                        # Always use Tally voucher data for exact products, qty, rate, tax, discount
                        # Do NOT copy invoice lines — they may have different products/quantities
                        refund_lines = _build_refund_lines(odoo, v, tax_type="sale", company_id=odoo_company_id, account_id=sales_account_id)
                        if not refund_lines:
                            # No inventory entries in voucher, create single-line from amount
                            amt = _extract_amount_from_voucher(v)
                            if amt and amt > 0.0:
                                single_line = {"name": f"Credit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                                if sales_account_id:
                                    single_line["account_id"] = sales_account_id
                                refund_lines = [single_line]

                        try:
                            new_move_id = None

                            if refund_lines:
                                vals: Dict[str, Any] = {
                                    "move_type": "out_refund",
                                    "partner_id": partner_id,
                                    "invoice_line_ids": [(0, 0, ln) for ln in refund_lines],
                                }
                                if inv_date:
                                    vals["invoice_date"] = inv_date
                                # Set ref to show reversal of the matched invoice and include reason
                                origin_val = inv_name or inv_ref_val or against_ref
                                if origin_val:
                                    vals["ref"] = f"Reversal of: {origin_val}, DAMAGE"
                                    vals["invoice_origin"] = origin_val
                                elif vno:
                                    vals["ref"] = vno
                                # Set journal from Tally ledger mapping
                                if journal_id:
                                    vals["journal_id"] = journal_id
                                # Set company_id only for new records
                                if odoo_company_id:
                                    vals["company_id"] = int(odoo_company_id)
                                
                                # Check if credit note already exists by mapping BEFORE creating
                                primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                                mapping_key = guid or primary_record_id or master_id or vno
                                mapping = store.resolve("credit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                                move_id = mapping.get("odoo_id") if mapping else None
                                exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                                
                                if exists:
                                    # Update existing credit note
                                    odoo.write("account.move", [move_id], vals)
                                    updated += 1
                                    matched = True
                                    print(f"[CREDIT NOTE SYNC] Updated existing credit note {move_id} for invoice {inv_id}")
                                else:
                                    # Create new credit note
                                    move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                    created += 1
                                    matched = True
                                    print(f"[CREDIT NOTE SYNC] Created credit note {move_id} for invoice {inv_id} with exact Tally data")

                                if move_id and mapping_key:
                                    store.upsert(
                                        "credit_note",
                                        mapping_key,
                                        "account.move",
                                        move_id,
                                        tally_master_id=master_id or None,
                                        tally_record_id=primary_record_id or None,
                                    )
                                # Create receipt picking for credit note (goods returned by customer)
                                if move_id:
                                    try:
                                        picking_id = _create_picking_from_voucher(
                                            odoo, store, v, partner_id, vno, inv_date,
                                            picking_code="incoming",
                                            odoo_company_id=odoo_company_id,
                                            origin_ref=vno,
                                            create_pickings=config.create_pickings if config else True,
                                        )
                                        if picking_id:
                                            print(f"[CREDIT NOTE RECEIPT] Created picking {picking_id} for credit note {move_id}")
                                    except Exception as e:
                                        print(f"[CREDIT NOTE SYNC] WARNING - Could not create receipt picking for credit note {move_id}: {e}")
                                    # Update journal item receivable line to use partner-specific ledger account
                                    try:
                                        _update_partner_ledger_on_move(odoo, move_id, p_name, "receivable", company_id=odoo_company_id)
                                    except Exception as e:
                                        print(f"[CREDIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                                new_move_id = move_id

                            if new_move_id:
                                matched = True
                        except Exception as e:
                            gid = guid or vno or master_id
                            store.dead_letter("credit_note", gid, f"Error creating credit note from matched invoice (wizard path): {e}")
                            print(f"[CREDIT NOTE SYNC] Error in wizard path for voucher {vno_dbg}: {e}")
                except Exception as e:
                    gid = guid or vno or master_id
                    store.dead_letter("credit_note", gid, f"Error creating credit note from matched invoice: {e}")

            if not matched:
                # Fallback: build refund from voucher lines (legacy behavior)
                try:
                    lines = _build_refund_lines(odoo, v, tax_type="sale", company_id=odoo_company_id, account_id=sales_account_id)
                    print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} built {len(lines)} move lines from Tally")
                    if lines:
                        for idx, ln in enumerate(lines, 1):
                            print(f"[CREDIT NOTE SYNC]   Line {idx}: {ln}")

                    if not lines:
                        # Try to extract a numeric amount from ledger allocations and create a single-line credit note
                        amt = _extract_amount_from_voucher(v)
                        if amt and amt > 0.0:
                            print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} has no product lines but extracted amount={amt}; creating single-line credit note")
                            single_line = {"name": f"Credit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                            vals: Dict[str, Any] = {
                                "move_type": "out_refund",
                                "partner_id": partner_id,
                                "invoice_line_ids": [(0, 0, single_line)],
                            }
                            if inv_date:
                                vals["invoice_date"] = inv_date
                            # Prefer using against_ref when available, otherwise fall back to voucher number
                            if against_ref:
                                vals["ref"] = f"Reversal of: {against_ref}, DAMAGE"
                                vals["invoice_origin"] = against_ref
                            elif vno:
                                vals["ref"] = vno
                            # Set journal from Tally ledger mapping
                            if journal_id:
                                vals["journal_id"] = journal_id
                            # Set company_id only for new records
                            if odoo_company_id:
                                vals["company_id"] = int(odoo_company_id)
                            
                            # Check if credit note already exists by mapping BEFORE creating
                            primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                            mapping_key = guid or primary_record_id or master_id or vno
                            mapping = store.resolve("credit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                            move_id = mapping.get("odoo_id") if mapping else None
                            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                            
                            if exists:
                                # Update existing credit note
                                odoo.write("account.move", [move_id], vals)
                                updated += 1
                                print(f"[CREDIT NOTE SYNC] Updated existing single-line credit note {move_id} for voucher {vno_dbg}")
                            else:
                                # Create new credit note
                                move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                created += 1
                                print(f"[CREDIT NOTE SYNC] Created single-line credit note {move_id} for voucher {vno_dbg}")
                            
                            if mapping_key and move_id:
                                store.upsert(
                                    "credit_note",
                                    mapping_key,
                                    "account.move",
                                    move_id,
                                    tally_master_id=master_id or None,
                                    tally_record_id=primary_record_id or None,
                                )
                            # Update journal item receivable line to use partner-specific ledger account
                            if move_id:
                                try:
                                    _update_partner_ledger_on_move(odoo, move_id, p_name, "receivable", company_id=odoo_company_id)
                                except Exception as e:
                                    print(f"[CREDIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                            continue
                        else:
                            gid = guid or vno or master_id
                            store.dead_letter("credit_note", gid, "No valid lines")
                            print(f"[CREDIT NOTE SYNC] Voucher {vno_dbg} has no valid lines and no amount, wrote dead letter")
                            continue

                    # Build refund from voucher product lines
                    base_vals: Dict[str, Any] = {
                        "move_type": "out_refund",
                        "partner_id": partner_id,
                        "invoice_date": inv_date,
                        "ref": (f"Reversal of: {against_ref}, DAMAGE" if against_ref else (vno or None)),
                    }
                    # Set journal from Tally ledger mapping
                    if journal_id:
                        base_vals["journal_id"] = journal_id
                    line_cmds = [(0, 0, ln) for ln in lines]
                    vals = dict(base_vals)
                    vals["invoice_line_ids"] = line_cmds
                    # Set company_id only for new records
                    if odoo_company_id:
                        vals["company_id"] = int(odoo_company_id)
                    
                    # Check if credit note already exists by mapping BEFORE creating
                    primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                    mapping_key = guid or primary_record_id or master_id or vno
                    mapping = store.resolve("credit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                    move_id = mapping.get("odoo_id") if mapping else None
                    exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                    
                    if exists:
                        # Update existing credit note
                        odoo.write("account.move", [move_id], vals)
                        updated += 1
                        print(f"[CREDIT NOTE SYNC] Updated existing credit note {move_id} for voucher {vno_dbg}")
                    else:
                        # Create new credit note
                        move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                        created += 1
                        print(f"[CREDIT NOTE SYNC] Created credit note {move_id} for voucher {vno_dbg}")

                    if mapping_key and move_id:
                        store.upsert(
                            "credit_note",
                            mapping_key,
                            "account.move",
                            move_id,
                            tally_master_id=master_id or None,
                            tally_record_id=primary_record_id or None,
                        )
                    # Create receipt picking for credit note (goods returned by customer)
                    if move_id:
                        try:
                            picking_id = _create_picking_from_voucher(
                                odoo, store, v, partner_id, vno, inv_date,
                                picking_code="incoming",
                                odoo_company_id=odoo_company_id,
                                origin_ref=vno,
                                create_pickings=config.create_pickings if config else True,
                            )
                            if picking_id:
                                print(f"[CREDIT NOTE RECEIPT] Created picking {picking_id} for credit note {move_id}")
                        except Exception as e:
                            print(f"[CREDIT NOTE SYNC] WARNING - Could not create receipt picking for credit note {move_id}: {e}")
                        # Update journal item receivable line to use partner-specific ledger account
                        try:
                            _update_partner_ledger_on_move(odoo, move_id, p_name, "receivable", company_id=odoo_company_id)
                        except Exception as e:
                            print(f"[CREDIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                except Exception as e:
                    gid = guid or vno or master_id
                    store.dead_letter("credit_note", gid, str(e))

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            store.dead_letter("credit_note", gid, str(e))
            
    print(f"\n[CREDIT NOTE SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated
