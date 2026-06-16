import re
import logging
from typing import Tuple, Optional, Dict, Any, List
from datetime import datetime
import xml.etree.ElementTree as ET

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format

log = logging.getLogger(__name__)

def _txt(node, path: str) -> str:
    f = node.find(path)
    return (f.text or "").strip() if f is not None else ""


def _parse_amount(val: str) -> float:
    if not val:
        return 0.0
    try:
        return float(str(val).replace(",", "").strip())
    except Exception:
        m = re.search(r"[-+]?\d*\.?\d+", str(val))
        return float(m.group()) if m else 0.0


def _parse_date(val: str) -> Optional[str]:
    s = (val or "").strip()
    if s.isdigit() and len(s) == 8:
        try:
            return datetime.strptime(s, "%Y%m%d").date().isoformat()
        except Exception:
            return None
    return None


def _resolve_partner_id(odoo: OdooClient, name: str) -> Optional[int]:
    if not name:
        return None
    ids = odoo.search("res.partner", [["name", "=", name]], limit=1)
    if not ids:
        ids = odoo.search("res.partner", [["name", "ilike", name]], limit=1)
    if ids:
        return ids[0]
    try:
        return odoo.create("res.partner", {"name": name})
    except Exception:
        return None


def _get_or_create_misc_journal(odoo: OdooClient, company_id: Optional[int] = None) -> Optional[int]:
    """
    Get or create a 'Miscellaneous Operations' journal for journal entries.
    This is required because account.move records must have a journal_id.
    """
    try:
        # Search for existing miscellaneous journal
        domain = [["type", "=", "general"]]
        if company_id:
            journal_ids = odoo.execute_kw_with_company(
                "account.journal", "search", [domain], {"limit": 1}, company_id=company_id
            )
        else:
            journal_ids = odoo.search("account.journal", domain, limit=1)
        
        if journal_ids:
            log.debug(f"Found existing miscellaneous journal: {journal_ids[0]}")
            return journal_ids[0]
        
        # Create a new miscellaneous journal if none exists
        log.info("Creating new 'Miscellaneous Operations' journal for journal entries")
        journal_vals = {
            "name": "Miscellaneous Operations",
            "code": "MISC",
            "type": "general",
        }
        if company_id:
            journal_vals["company_id"] = company_id
        
        journal_id = odoo.create("account.journal", journal_vals, company_id=company_id if company_id else None)
        log.info(f"Created miscellaneous journal with ID: {journal_id}")
        return journal_id
    except Exception as e:
        log.error(f"Failed to get or create miscellaneous journal: {e}", exc_info=True)
        return None

def sync_journals(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    # Create account.move entries for Journal vouchers; requires matching accounts by name
    log.info("Starting sync of Tally Journal Vouchers to Odoo Journal Entries.")
    
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        log.info(f"[JOURNAL SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Journal", from_date=from_date, to_date=to_date)
    odoo.authenticate()
    
    # Get or create miscellaneous journal for journal entries
    journal_id = _get_or_create_misc_journal(odoo, company_id=odoo_company_id)
    if not journal_id:
        log.error("Failed to get or create miscellaneous journal. Cannot proceed with journal sync.")
        return 0, 0
    created, updated = 0, 0

    all_vouchers = root.findall(".//VOUCHER")
    log.info(f"[JOURNAL SYNC] Fetched {len(all_vouchers)} total vouchers from Tally")
    
    # Client-side date filtering
    if from_date or to_date:
        filtered_vouchers = []
        for v in all_vouchers:
            vdate = _txt(v, "DATE")
            if vdate:
                include = True
                if from_date and vdate < from_date:
                    include = False
                if to_date and vdate > to_date:
                    include = False
                if include:
                    filtered_vouchers.append(v)
        
        log.info(f"[JOURNAL SYNC] After date filtering: {len(filtered_vouchers)} of {len(all_vouchers)} vouchers")
        all_vouchers = filtered_vouchers
    
    # Client-side voucher type filtering (Tally's SVCURRENTVOUCHERTYPE doesn't work reliably)
    journal_vouchers = []
    if all_vouchers:
        for v in all_vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "journal":
                journal_vouchers.append(v)
        
        log.info(f"[JOURNAL SYNC] After voucher type filtering: {len(journal_vouchers)} Journal vouchers (filtered out {len(all_vouchers) - len(journal_vouchers)} other types)")
        all_vouchers = journal_vouchers
    
    vouchers = all_vouchers

    for v in vouchers:
        try:
            guid = _txt(v, "GUID")
            vno = _txt(v, "VOUCHERNUMBER")
            log.debug(f"Processing voucher GUID: {guid}, VNO: {vno}")

            # Voucher type already filtered above, so this check is redundant but kept for safety
            vt = (_txt(v, "VOUCHERTYPENAME") or "").lower()
            if vt != "journal":
                continue

            master_id = _txt(v, "MASTERID")
            date_iso = _parse_date(_txt(v, "DATE"))

            lines: List[Dict[str, Any]] = []
            has_error = False
            ledger_entry_nodes = v.findall(".//LEDGERENTRIES.LIST") + v.findall(".//ALLLEDGERENTRIES.LIST")
            for le in ledger_entry_nodes:
                lname = _txt(le, "LEDGERNAME")
                amt = _parse_amount(_txt(le, "AMOUNT"))
                
                log.debug(f"  Processing ledger entry: Name='{lname}', Amount={amt}")

                if not lname or amt == 0:
                    log.debug(f"    Skipping ledger entry due to empty name or zero amount. Name='{lname}', Amount={amt}")
                    continue
                
                # find account by name - use company context instead of filter since account.account doesn't have company_id field
                if odoo_company_id:
                    acc_ids = odoo.execute_kw_with_company(
                        "account.account", "search", [[["name", "=", lname]]], {"limit": 1}, company_id=odoo_company_id
                    )
                else:
                    acc_ids = odoo.search("account.account", [["name", "=", lname]], limit=1)
                log.debug(f"    Odoo search for account '{lname}' (exact match) returned: {acc_ids}")

                if not acc_ids:
                    log.warning(f"    Account '{lname}' not found by exact name, trying 'ilike'")
                    if odoo_company_id:
                        acc_ids = odoo.execute_kw_with_company(
                            "account.account", "search", [[["name", "ilike", lname]]], {"limit": 1}, company_id=odoo_company_id
                        )
                    else:
                        acc_ids = odoo.search("account.account", [["name", "ilike", lname]], limit=1)
                    log.debug(f"    Odoo search for account '{lname}' (ilike match) returned: {acc_ids}")
                
                if not acc_ids:
                    log.warning(f"    Account '{lname}' not found. Trying to resolve as a partner.")
                    # try partner receivable/payable if a partner matches the ledger name
                    pid = _resolve_partner_id(odoo, lname)
                    log.debug(f"    _resolve_partner_id for '{lname}' returned: {pid}")
                    if pid:
                        log.debug(f"    Resolved '{lname}' to partner ID {pid}.")
                        part = odoo.read("res.partner", [pid], ["property_account_receivable_id", "property_account_payable_id"]) or [{}]
                        log.debug(f"    Partner {pid} details: {part}")
                        rece = part[0].get("property_account_receivable_id")
                        paya = part[0].get("property_account_payable_id")
                        log.debug(f"    Partner receivable_id: {rece}, payable_id: {paya}")
                        acc_id = None
                        if amt > 0 and rece:  # debit receivable
                            acc_id = rece[0] if isinstance(rece, (list, tuple)) else rece
                        elif amt < 0 and paya:  # credit payable
                            acc_id = paya[0] if isinstance(paya, (list, tuple)) else paya
                        
                        if acc_id:
                            log.debug(f"    Using partner account {acc_id} for '{lname}'.")
                            lines.append({
                                "name": lname,
                                "account_id": acc_id,
                                "debit": max(-amt, 0.0),
                                "credit": max(amt, 0.0),
                                "partner_id": pid,
                            })
                            continue
                
                    # if still not resolved, dead-letter and skip voucher
                    log.error(f"    Could not resolve account for ledger '{lname}'. Skipping voucher {vno}.")
                    store.dead_letter("journal", guid or vno or master_id, f"Account not found for ledger '{lname}'")
                    has_error = True
                    break # break from lines loop
                
                acc_id = acc_ids[0]
                log.debug(f"    Found account ID {acc_id} for ledger '{lname}'.")
                lines.append({
                    "name": lname,
                    "account_id": acc_id,
                    "debit": max(-amt, 0.0),
                    "credit": max(amt, 0.0),
                })

            if has_error or not lines:
                log.warning(f"Skipping voucher {vno} due to errors or no lines. has_error={has_error}, lines_count={len(lines)}")
                continue

            vals = {
                "move_type": "entry",
                "journal_id": journal_id,
                "date": date_iso,
                "ref": vno or None,
                "line_ids": [(0, 0, ln) for ln in lines],
            }

            mapping = store.resolve("journal", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            move_id = mapping.get("odoo_id") if mapping else None
            exists = odoo.search("account.move", [["id", "=", move_id]], limit=1) if move_id else None

            if exists:
                log.info(f"Updating existing journal entry {move_id} for Tally voucher {vno}.")
                odoo.write("account.move", [move_id], {k: v for k, v in vals.items() if k != "line_ids"})
                odoo.write("account.move", [move_id], {"line_ids": [(5, 0, 0)] + vals["line_ids"]})
                updated += 1
            else:
                log.info(f"Creating new journal entry for Tally voucher {vno}.")
                # Set company_id only for new records
                if odoo_company_id:
                    vals["company_id"] = int(odoo_company_id)
                move_id = odoo.create("account.move", vals, company_id=odoo_company_id if odoo_company_id else None)
                created += 1
                log.info(f"Created account.move {move_id} for Tally voucher {vno}.")
            
            # Post the journal entry to move it from draft to posted state
            try:
                odoo.execute_kw("account.move", "action_post", [[move_id]])
                log.info(f"Posted journal entry {move_id} for Tally voucher {vno}.")
            except Exception as post_error:
                log.warning(f"Failed to post journal entry {move_id}: {post_error}")

            key = guid or vno or master_id
            if key and move_id:
                store.upsert("journal", key, "account.move", move_id, tally_master_id=master_id, tally_record_id=vno)
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            log.error(f"Failed to process voucher {gid}: {e}", exc_info=True)
            store.dead_letter("journal", gid, str(e))

    log.info(f"Finished sync of Tally Journal Vouchers. Created: {created}, Updated: {updated}")
    return created, updated
