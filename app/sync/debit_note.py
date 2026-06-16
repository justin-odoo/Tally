from typing import Tuple, Dict, Any, List, Optional

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format

# Reuse helpers from credit_note
from .credit_note import (
    _txt,
    _parse_tally_date,
    _build_refund_lines,
    _resolve_partner_id,
    _parse_rate,
    _extract_amount_from_voucher,
    _find_against_ref,
    _read_invoice_lines_for_ref,
    _resolve_journal_from_account,
)
from .invoices import (_extract_sales_ledger, _resolve_account_id, _create_picking_from_voucher, _set_partner_ledger_account,
                       _update_partner_ledger_on_move)


def sync_debit_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Sync Tally Debit Note vouchers to Odoo vendor refunds (move_type='in_refund').
        Matching logic:
        - Attempt to read the 'against' reference from the voucher (uses same candidates as credit_note)
        - If found, search Odoo for vendor bill (`account.move` where `move_type`='in_invoice') where
            `x_studio_tally_purchase_no == against_ref` and create a vendor refund reversing that bill.
    - If no match or no invoice lines, fallback to creating an `in_refund` using voucher amounts/lines.
    """

    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[DEBIT NOTE SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Debit Note", company_name=tally_company, from_date=from_date, to_date=to_date)

    odoo.authenticate()
    created, updated = 0, 0

    vouchers = root.findall(".//VOUCHER")
    print(f"[DEBIT NOTE SYNC] Fetched {len(vouchers)} total vouchers from Tally for type 'Debit Note'")
    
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
        
        print(f"[DEBIT NOTE SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering (Tally's SVCURRENTVOUCHERTYPE doesn't work reliably)
    debit_note_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "debit note":
                debit_note_vouchers.append(v)
    
        print(f"[DEBIT NOTE SYNC] After voucher type filtering: {len(debit_note_vouchers)} Debit Note vouchers (filtered out {len(vouchers) - len(debit_note_vouchers)} other types)")
        vouchers = debit_note_vouchers

    for v in vouchers:
        try:
            vt = (_txt(v, "VOUCHERTYPENAME") or "").strip().lower()
            vno_dbg = _txt(v, "VOUCHERNUMBER")
            #print(f"[DEBIT NOTE SYNC] Processing voucher {vno_dbg} with VOUCHERTYPENAME='{vt}'")
            if vt != "debit note":
                #print(f"[DEBIT NOTE SYNC] Skipping voucher {vno_dbg} because type != 'debit note'")
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            alter_id = _txt(v, "ALTERID")
            vch_key = _txt(v, "VCHKEY")
            vno = _txt(v, "VOUCHERNUMBER")
            p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            inv_date = _parse_tally_date(_txt(v, "DATE"))

            against_ref = _find_against_ref(v)
            if against_ref:
                print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} against_ref='{against_ref}'")
            else:
                print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} has no against_ref candidates")

            partner_id = _resolve_partner_id(odoo, p_name)
            print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} PARTYNAME='{p_name}' -> partner_id={partner_id}")
            if not partner_id:
                gid = guid or vno or master_id
                store.dead_letter("debit_note", gid, f"Partner not found: {p_name}")
                continue

            # Map partner's payable account to their specific COA ledger (same name as partner)
            # This replaces the generic "Creditors" account in the journal item
            try:
                _set_partner_ledger_account(odoo, partner_id, p_name, "payable", company_id=odoo_company_id)
            except Exception as e:
                print(f"[DEBIT NOTE SYNC] WARNING - Could not set partner ledger account: {e}")

            # Extract purchase ledger from Tally voucher and resolve to Odoo account
            purchase_ledger_name = _extract_sales_ledger(v, p_name, voucher_type="purchase")
            purchase_account_id = None
            journal_id = None
            if purchase_ledger_name:
                purchase_account_id = _resolve_account_id(odoo, purchase_ledger_name, company_id=odoo_company_id)
                if purchase_account_id:
                    print(f"[DEBIT NOTE SYNC] + Resolved purchase account '{purchase_ledger_name}' to account ID {purchase_account_id}")
                    journal_id = _resolve_journal_from_account(odoo, purchase_account_id, company_id=odoo_company_id)
                    if journal_id:
                        print(f"[DEBIT NOTE SYNC] + Mapped journal ID {journal_id} from Tally ledger '{purchase_ledger_name}'")
                else:
                    print(f"[DEBIT NOTE SYNC] ⚠ Purchase ledger '{purchase_ledger_name}' not found in Odoo Chart of Accounts")
            else:
                print(f"[DEBIT NOTE SYNC] ⚠ No purchase ledger found in voucher {vno_dbg}")

            matched = False
            if against_ref:
                try:
                    inv_ids = odoo.search(
                        "account.move",
                        [["x_studio_tally_purchase_no", "=", against_ref], ["move_type", "=", "in_invoice"]],
                        limit=1,
                    )
                    if not inv_ids:
                        print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} against_ref='{against_ref}' DID NOT match any Odoo vendor bill x_studio_tally_purchase_no")
                        # Create a vendor refund using the against_ref as the origin so the ref shows the expected format
                        try:
                            lines = _build_refund_lines(odoo, v, tax_type="purchase", company_id=odoo_company_id, account_id=purchase_account_id)
                            if not lines:
                                amt = _extract_amount_from_voucher(v)
                                if amt and amt > 0.0:
                                    single_line = {"name": f"Debit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                                    if purchase_account_id:
                                        single_line["account_id"] = purchase_account_id
                                    lines = [single_line]

                            invoice_lines_cmds = [(0, 0, ln) for ln in lines] if lines else []
                            vals: Dict[str, Any] = {
                                "move_type": "in_refund",
                                "partner_id": partner_id,
                                "invoice_line_ids": invoice_lines_cmds,
                            }
                            if inv_date:
                                vals["invoice_date"] = inv_date
                            vals["ref"] = f"Reversal of: {against_ref}, DAMAGE"
                            vals["invoice_origin"] = against_ref
                            if journal_id:
                                vals["journal_id"] = journal_id
                            # Set company_id only for new records
                            if odoo_company_id:
                                vals["company_id"] = int(odoo_company_id)
                            
                            # Check if debit note already exists by mapping BEFORE creating
                            primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                            mapping_key = guid or primary_record_id or master_id or vno
                            mapping = store.resolve("debit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                            move_id = mapping.get("odoo_id") if mapping else None
                            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                    
                            if exists:
                                # Update existing debit note
                                odoo.write("account.move", [move_id], vals)
                                updated += 1
                                print(f"[DEBIT NOTE SYNC] Updated existing vendor refund {move_id} for voucher {vno_dbg}")
                            else:
                                # Create new debit note
                                move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                created += 1
                                print(f"[DEBIT NOTE SYNC] Created vendor refund {move_id} for voucher {vno_dbg} using against_ref '{against_ref}'")
                    
                            if move_id and mapping_key:
                                store.upsert(
                                    "debit_note",
                                    mapping_key,
                                    "account.move",
                                    move_id,
                                    tally_master_id=master_id or None,
                                    tally_record_id=primary_record_id or None,
                                )
                            # Create delivery picking for debit note (goods returned to vendor)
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
                                        print(f"[DEBIT NOTE DELIVERY] Created picking {picking_id} for debit note {move_id}")
                                except Exception as e:
                                    print(f"[DEBIT NOTE SYNC] WARNING - Could not create delivery picking for debit note {move_id}: {e}")
                                # Update journal item payable line to use partner-specific ledger account
                                try:
                                    _update_partner_ledger_on_move(odoo, move_id, p_name, "payable", company_id=odoo_company_id)
                                except Exception as e:
                                    print(f"[DEBIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                            continue
                        except Exception as e:
                            gid = guid or vno or master_id
                            store.dead_letter("debit_note", gid, f"Error creating vendor refund from against_ref fallback: {e}")
                            print(f"[DEBIT NOTE SYNC] Error creating vendor refund for voucher {vno_dbg} from against_ref '{against_ref}': {e}")
                        # fall through to normal behavior if creation failed
                    else:
                        inv_id = inv_ids[0]

                        # Read matched vendor bill and attempt to post (confirm) it if it's not already posted.
                        inv_ref_val = None
                        inv_name = None
                        inv_state = None
                        try:
                            inv_read = odoo.read("account.move", [inv_id], ["x_studio_tally_purchase_no", "name", "state"]) or [{}]
                            inv_ref_val = inv_read[0].get("x_studio_tally_purchase_no") if inv_read else None
                            inv_name = inv_read[0].get("name") if inv_read else None
                            inv_state = inv_read[0].get("state") if inv_read else None
                            print(f"[DEBIT NOTE SYNC] Matched Odoo vendor bill id={inv_id}, name={inv_name}, x_studio_tally_purchase_no={inv_ref_val}, state={inv_state}")
                        except Exception as e:
                            print(f"[DEBIT NOTE SYNC] Failed to read matched vendor bill id={inv_id}: {e}")

                        # If the matched vendor bill is not posted, post it so it's confirmed in Odoo.
                        if inv_state and inv_state != "posted":
                            try:
                                print(f"[DEBIT NOTE SYNC] Posting matched vendor bill {inv_id} (state={inv_state})")
                                odoo.execute_kw("account.move", "action_post", [[inv_id]], {})
                                print(f"[DEBIT NOTE SYNC] Posted vendor bill {inv_id}")
                                # Re-read the bill after posting to refresh name/state/ref values
                                try:
                                    inv_read = odoo.read("account.move", [inv_id], ["x_studio_tally_purchase_no", "name", "state"]) or [{}]
                                    inv_ref_val = inv_read[0].get("x_studio_tally_purchase_no") if inv_read else None
                                    inv_name = inv_read[0].get("name") if inv_read else None
                                    inv_state = inv_read[0].get("state") if inv_read else None
                                    print(f"[DEBIT NOTE SYNC] Re-read bill after post id={inv_id}, name={inv_name}, x_studio_tally_purchase_no={inv_ref_val}, state={inv_state}")
                                except Exception:
                                    pass
                            except Exception as e:
                                print(f"[DEBIT NOTE SYNC] Failed to post vendor bill {inv_id}: {e}")

                        # Always use Tally voucher data for exact products, qty, rate, tax, discount
                        # Do NOT copy vendor bill lines — they may have different products/quantities
                        refund_lines = _build_refund_lines(odoo, v, tax_type="purchase", company_id=odoo_company_id, account_id=purchase_account_id)
                        if not refund_lines:
                            amt = _extract_amount_from_voucher(v)
                            if amt and amt > 0.0:
                                single_line = {"name": f"Debit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                                if purchase_account_id:
                                    single_line["account_id"] = purchase_account_id
                                refund_lines = [single_line]

                        # Create vendor refund with exact Tally data
                        try:
                            new_move_id = None

                            if refund_lines:
                                vals: Dict[str, Any] = {
                                    "move_type": "in_refund",
                                    "partner_id": partner_id,
                                    "invoice_line_ids": [(0, 0, ln) for ln in refund_lines],
                                }
                                if inv_date:
                                    vals["invoice_date"] = inv_date
                                origin_val = inv_name or inv_ref_val or against_ref
                                if origin_val:
                                    vals["ref"] = f"Reversal of: {origin_val}, DAMAGE"
                                    vals["invoice_origin"] = origin_val
                                elif vno:
                                    vals["ref"] = vno
                                if journal_id:
                                    vals["journal_id"] = journal_id
                                # Set company_id only for new records
                                if odoo_company_id:
                                    vals["company_id"] = int(odoo_company_id)
                                
                                # Check if debit note already exists by mapping BEFORE creating
                                primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                                mapping_key = guid or primary_record_id or master_id or vno
                                mapping = store.resolve("debit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                                move_id = mapping.get("odoo_id") if mapping else None
                                exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                                
                                if exists:
                                    odoo.write("account.move", [move_id], vals)
                                    updated += 1
                                    matched = True
                                    print(f"[DEBIT NOTE SYNC] Updated existing vendor refund {move_id} for bill {inv_id}")
                                else:
                                    move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                    created += 1
                                    matched = True
                                    print(f"[DEBIT NOTE SYNC] Created vendor refund {move_id} for bill {inv_id} with exact Tally data")

                                if move_id and mapping_key:
                                    store.upsert(
                                        "debit_note",
                                        mapping_key,
                                        "account.move",
                                        move_id,
                                        tally_master_id=master_id or None,
                                        tally_record_id=primary_record_id or None,
                                    )
                                # Create delivery picking for debit note (goods returned to vendor)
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
                                            print(f"[DEBIT NOTE DELIVERY] Created picking {picking_id} for debit note {move_id}")
                                    except Exception as e:
                                        print(f"[DEBIT NOTE SYNC] WARNING - Could not create delivery picking for debit note {move_id}: {e}")
                                    # Update journal item payable line to use partner-specific ledger account
                                    try:
                                        _update_partner_ledger_on_move(odoo, move_id, p_name, "payable", company_id=odoo_company_id)
                                    except Exception as e:
                                        print(f"[DEBIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                                new_move_id = move_id

                            if new_move_id:
                                matched = True
                        except Exception as e:
                            gid = guid or vno or master_id
                            store.dead_letter("debit_note", gid, f"Error creating vendor refund from matched bill: {e}")
                            print(f"[DEBIT NOTE SYNC] Error in vendor refund path for voucher {vno_dbg}: {e}")
                except Exception as e:
                    gid = guid or vno or master_id
                    store.dead_letter("debit_note", gid, f"Error finding matched bill: {e}")

            if not matched:
                # Fallback: create vendor refund from voucher lines or amounts
                try:
                    lines = _build_refund_lines(odoo, v, tax_type="purchase", company_id=odoo_company_id, account_id=purchase_account_id)
                    print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} built {len(lines)} move lines from Tally")
                    if lines:
                        for idx, ln in enumerate(lines, 1):
                            print(f"[DEBIT NOTE SYNC]   Line {idx}: {ln}")
                    if not lines:
                        amt = _extract_amount_from_voucher(v)
                        if amt and amt > 0.0:
                            print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} has no product lines but extracted amount={amt}; creating single-line vendor refund")
                            single_line = {"name": f"Debit Note (Tally {vno or ''})", "quantity": 1, "price_unit": amt}
                            if purchase_account_id:
                                single_line["account_id"] = purchase_account_id
                            vals: Dict[str, Any] = {
                                "move_type": "in_refund",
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
                            if journal_id:
                                vals["journal_id"] = journal_id
                            # Set company_id only for new records
                            if odoo_company_id:
                                vals["company_id"] = int(odoo_company_id)
                            
                            # Check if debit note already exists by mapping BEFORE creating
                            primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                            mapping_key = guid or primary_record_id or master_id or vno
                            mapping = store.resolve("debit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                            move_id = mapping.get("odoo_id") if mapping else None
                            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                            
                            if exists:
                                # Update existing debit note
                                odoo.write("account.move", [move_id], vals)
                                updated += 1
                                print(f"[DEBIT NOTE SYNC] Updated existing single-line vendor refund {move_id} for voucher {vno_dbg}")
                            else:
                                # Create new debit note
                                move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                                created += 1
                                print(f"[DEBIT NOTE SYNC] Created single-line vendor refund {move_id} for voucher {vno_dbg}")
                            
                            if mapping_key and move_id:
                                store.upsert(
                                    "debit_note",
                                    mapping_key,
                                    "account.move",
                                    move_id,
                                    tally_master_id=master_id or None,
                                    tally_record_id=primary_record_id or None,
                                )
                            # Update journal item payable line to use partner-specific ledger account
                            if move_id:
                                try:
                                    _update_partner_ledger_on_move(odoo, move_id, p_name, "payable", company_id=odoo_company_id)
                                except Exception as e:
                                    print(f"[DEBIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                            continue
                        else:
                            gid = guid or vno or master_id
                            store.dead_letter("debit_note", gid, "No valid lines")
                            print(f"[DEBIT NOTE SYNC] Voucher {vno_dbg} has no valid lines and no amount, wrote dead letter")
                            continue

                    base_vals: Dict[str, Any] = {
                        "move_type": "in_refund",
                        "partner_id": partner_id,
                        "invoice_date": inv_date,
                        "ref": (f"Reversal of: {against_ref}, DAMAGE" if against_ref else (vno or None)),
                    }
                    if journal_id:
                        base_vals["journal_id"] = journal_id
                    line_cmds = [(0, 0, ln) for ln in lines]
                    vals = dict(base_vals)
                    vals["invoice_line_ids"] = line_cmds
                    # Set company_id only for new records
                    if odoo_company_id:
                        vals["company_id"] = int(odoo_company_id)
                    
                    # Check if debit note already exists by mapping BEFORE creating
                    primary_record_id = next((rid for rid in [vno, alter_id, vch_key] if rid), None)
                    mapping_key = guid or primary_record_id or master_id or vno
                    mapping = store.resolve("debit_note", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                    move_id = mapping.get("odoo_id") if mapping else None
                    exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None
                    
                    if exists:
                        # Update existing debit note
                        odoo.write("account.move", [move_id], vals)
                        updated += 1
                        print(f"[DEBIT NOTE SYNC] Updated existing vendor refund {move_id} for voucher {vno_dbg}")
                    else:
                        # Create new debit note
                        move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                        created += 1
                        print(f"[DEBIT NOTE SYNC] Created vendor refund {move_id} for voucher {vno_dbg}")

                    if mapping_key and move_id:
                        store.upsert(
                            "debit_note",
                            mapping_key,
                            "account.move",
                            move_id,
                            tally_master_id=master_id or None,
                            tally_record_id=primary_record_id or None,
                        )
                    # Create delivery picking for debit note (goods returned to vendor)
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
                                print(f"[DEBIT NOTE DELIVERY] Created picking {picking_id} for debit note {move_id}")
                        except Exception as e:
                            print(f"[DEBIT NOTE SYNC] WARNING - Could not create delivery picking for debit note {move_id}: {e}")
                        # Update journal item payable line to use partner-specific ledger account
                        try:
                            _update_partner_ledger_on_move(odoo, move_id, p_name, "payable", company_id=odoo_company_id)
                        except Exception as e:
                            print(f"[DEBIT NOTE SYNC] WARNING - Could not update partner ledger on move {move_id}: {e}")
                except Exception as e:
                    gid = guid or vno or master_id
                    print(f"[DEBIT NOTE SYNC] ERROR creating vendor refund for voucher {vno_dbg}: {e}")
                    import traceback
                    traceback.print_exc()
                    store.dead_letter("debit_note", gid, str(e))

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            print(f"[DEBIT NOTE SYNC] ERROR processing voucher {gid}: {e}")
            import traceback
            traceback.print_exc()
            store.dead_letter("debit_note", gid, str(e))

    print(f"\n[DEBIT NOTE SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated
