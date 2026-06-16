import re
import json
import logging
from typing import Tuple, Optional, Dict, Any, List
from datetime import datetime

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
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


def _resolve_partner_id_no_create(odoo: OdooClient, name: str) -> Optional[int]:
    """
    Resolve partner ID by searching only - does NOT create if not found.
    Used for vendor payments where we want to fallback to journal name instead of auto-creating.
    """
    if not name:
        return None
    ids = odoo.search("res.partner", [["name", "=", name]], limit=1)
    if not ids:
        ids = odoo.search("res.partner", [["name", "ilike", name]], limit=1)
    if ids:
        return ids[0]
    return None


def _find_journal(odoo: OdooClient, types: List[str], odoo_company_id: Optional[int] = None) -> Optional[int]:
    # Try given journal types in order (e.g., ["bank", "cash"])
    for jt in types:
        search_domain = [["type", "=", jt]]
        if odoo_company_id:
            search_domain.append(["company_id", "=", int(odoo_company_id)])
        ids = odoo.search("account.journal", search_domain, limit=1)
        if ids:
            return ids[0]
    # Fallback any journal in the company
    search_domain = []
    if odoo_company_id:
        search_domain.append(["company_id", "=", int(odoo_company_id)])
    ids = odoo.search("account.journal", search_domain, limit=1)
    return ids[0] if ids else None


def _find_payment_method_line(odoo: OdooClient, journal_id: int, payment_type: str) -> Optional[int]:
    # Odoo 15/16+: account.payment.method.line with journal_id and payment_type
    # Try to find a "Manual" method first, else any
    m_ids = odoo.search(
        "account.payment.method.line",
        [["journal_id", "=", journal_id], ["payment_type", "=", payment_type], ["name", "ilike", "Manual"]],
        limit=1,
    )
    if not m_ids:
        m_ids = odoo.search(
            "account.payment.method.line",
            [["journal_id", "=", journal_id], ["payment_type", "=", payment_type]],
            limit=1,
        )
    return m_ids[0] if m_ids else None


def _resolve_journal_from_account(
    odoo: OdooClient,
    store: MappingStore,
    account_name: str,
    prefer_types: List[str],
    odoo_company_id: Optional[int] = None
) -> Optional[int]:
    """
    Resolve Odoo journal ID from Tally account ledger name by EXACT name match only.
    Steps:
    1. Try mapping store lookup
    2. Search account.journal by EXACT name match only
    3. Return None if not found (no fallback, no creation)
    """
    if not account_name:
        print(f"[JOURNAL MAPPING] ✗ No account name provided - SKIPPING")
        return None
    
    print(f"[JOURNAL MAPPING] Searching for journal matching: '{account_name}'")
    
    # Step 1: Try mapping store first
    mapping = store.resolve("journal", tally_record_ids=[account_name])
    if mapping and mapping.get("odoo_id"):
        journal_id = mapping["odoo_id"]
        print(f"[JOURNAL MAPPING] + Found in mapping store → Journal ID {journal_id}")
        return journal_id
    
    # Step 2: Search account.journal by EXACT name match ONLY
    print(f"[JOURNAL MAPPING] Searching account.journal for EXACT match...")
    
    try:
        # Build company filter if provided
        search_domain = [["name", "=", account_name]]
        if odoo_company_id:
            search_domain.append(["company_id", "=", int(odoo_company_id)])
        
        print(f"[JOURNAL MAPPING]   Searching with: name = '{account_name}'")
        journal_ids = odoo.search("account.journal", search_domain, limit=1)
        
        if journal_ids:
            journal_id = journal_ids[0]
            # Read journal details for verification
            journal_data = odoo.read("account.journal", [journal_id], ["name", "type", "code"]) or [{}]
            if journal_data:
                j_name = journal_data[0].get("name", "Unknown")
                j_type = journal_data[0].get("type", "Unknown")
                j_code = journal_data[0].get("code", "Unknown")
                print(f"[JOURNAL MAPPING] + FOUND - Journal '{j_name}' (Code: {j_code}, Type: {j_type}, ID: {journal_id})")
                
                # Store in mapping for future use
                try:
                    store.upsert("journal", account_name, "account.journal", journal_id, tally_record_id=account_name)
                    print(f"[JOURNAL MAPPING]   Stored mapping for future use")
                except Exception as e:
                    print(f"[JOURNAL MAPPING]   Warning: Could not store mapping: {e}")
                
                return journal_id
        
        print(f"[JOURNAL MAPPING] ✗ NOT FOUND - No journal with exact name '{account_name}'")
        print(f"[JOURNAL MAPPING]   Please create a journal in Odoo with this exact name")
        return None
    
    except Exception as e:
        print(f"[JOURNAL MAPPING] ✗ ERROR searching account.journal: {e}")
        import traceback
        traceback.print_exc()
        return None


def _extract_account_ledger(voucher_node, partner_name: str) -> Optional[str]:
    """
    Extract the bank/cash account ledger name from a Tally voucher.
    Returns the non-party ledger entry (e.g., "Bank Account", "Cash", "HDFC Bank")
    """
    ledger_entries = list(voucher_node.findall(".//LEDGERENTRIES.LIST")) + list(voucher_node.findall(".//ALLLEDGERENTRIES.LIST"))
    
    for le in ledger_entries:
        lname = _txt(le, "LEDGERNAME")
        if not lname:
            continue
        
        # Skip the party ledger (customer/supplier)
        if partner_name and lname.strip().lower() == partner_name.strip().lower():
            continue
        
        # This should be the bank/cash account ledger
        # Return the first non-party ledger found
        return lname.strip()
    
    return None


def _extract_particulars(voucher_node, account_ledger: str, exclude_ledger_names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """
    Extract all particular ledger entries from a Tally voucher.
    Returns list of dicts with 'ledger_name' and 'amount' keys.
    Excludes the bank/cash account ledger and any ledgers in exclude_ledger_names.
    """
    particulars = []
    ledger_entries = list(voucher_node.findall(".//ALLLEDGERENTRIES.LIST")) or list(voucher_node.findall(".//LEDGERENTRIES.LIST"))
    
    # Build lowercase set of excluded ledger names for fast lookup
    excluded = set()
    if exclude_ledger_names:
        excluded = {n.strip().lower() for n in exclude_ledger_names}
    
    for le in ledger_entries:
        lname = _txt(le, "LEDGERNAME")
        amt = _parse_amount(_txt(le, "AMOUNT"))
        
        # Skip the bank/cash account ledger
        if account_ledger and lname and lname.strip().lower() == account_ledger.strip().lower():
            continue
        
        # Skip excluded ledger names (matched particulars already paid separately)
        if lname and lname.strip().lower() in excluded:
            print(f"[EXTRACT PARTICULARS] Excluding matched particular: '{lname.strip()}'")
            continue
        
        # Skip zero amounts
        if amt == 0:
            continue
        
        particulars.append({
            "ledger_name": lname.strip(),
            "amount": amt  # Keep sign for debit/credit determination
        })
    
    return particulars


def _resolve_account_from_ledger(
    odoo: OdooClient,
    store: MappingStore,
    ledger_name: str,
    account_type: str = "expense",  # "expense" or "income"
    odoo_company_id: Optional[int] = None
) -> Optional[int]:
    """
    Resolve Odoo account.account ID from Tally ledger name.
    If not found, creates a default account with the ledger name.
    
    Args:
        odoo: Odoo client
        store: Mapping store
        ledger_name: Tally ledger name
        account_type: "expense" or "income" for default account creation
        odoo_company_id: Company ID
    
    Returns:
        Account ID or None if creation fails
    """
    if not ledger_name:
        return None
    
    print(f"[ACCOUNT MAPPING] Resolving account for ledger: '{ledger_name}'")
    
    # Try mapping store first
    mapping = store.resolve("account", tally_record_ids=[ledger_name])
    if mapping and mapping.get("odoo_id"):
        account_id = mapping["odoo_id"]
        print(f"[ACCOUNT MAPPING] + Found in mapping store → Account ID {account_id}")
        return account_id
    
    # Search account.account by exact name match
    # Note: account.account doesn't have company_id field in some Odoo versions
    search_domain = [["name", "=", ledger_name]]
    
    account_ids = odoo.search("account.account", search_domain, limit=1)
    if account_ids:
        account_id = account_ids[0]
        print(f"[ACCOUNT MAPPING] + Found existing account → ID {account_id}")
        # Store mapping for future use
        try:
            store.upsert("account", ledger_name, "account.account", account_id, tally_record_id=ledger_name)
        except Exception:
            pass
        return account_id
    
    # Not found - create default account
    print(f"[ACCOUNT MAPPING] Account not found, creating default account...")
    
    try:
        # Determine account type and code
        if account_type == "income":
            # Search for income account type
            account_type_ids = odoo.search("account.account.type", [["type", "=", "other"], ["internal_group", "=", "income"]], limit=1)
            if not account_type_ids:
                account_type_ids = odoo.search("account.account.type", [["internal_group", "=", "income"]], limit=1)
            code_prefix = "4"
        else:
            # Default to expense
            account_type_ids = odoo.search("account.account.type", [["type", "=", "other"], ["internal_group", "=", "expense"]], limit=1)
            if not account_type_ids:
                account_type_ids = odoo.search("account.account.type", [["internal_group", "=", "expense"]], limit=1)
            code_prefix = "5"
        
        if not account_type_ids:
            print(f"[ACCOUNT MAPPING] ✗ Could not find account type for {account_type}")
            return None
        
        # Generate unique code
        import random
        code = f"{code_prefix}{random.randint(10000, 99999)}"
        
        # Check if code exists, regenerate if needed
        existing_code = odoo.search("account.account", [["code", "=", code]], limit=1)
        while existing_code:
            code = f"{code_prefix}{random.randint(10000, 99999)}"
            existing_code = odoo.search("account.account", [["code", "=", code]], limit=1)
        
        # Create account
        account_vals = {
            "name": ledger_name,
            "code": code,
            "user_type_id": account_type_ids[0],
            "reconcile": False,
        }
        
        if odoo_company_id:
            account_vals["company_id"] = int(odoo_company_id)
        
        account_id = odoo.create("account.account", account_vals)
        print(f"[ACCOUNT MAPPING] + Created new account '{ledger_name}' (Code: {code}, ID: {account_id})")
        
        # Store mapping
        try:
            store.upsert("account", ledger_name, "account.account", account_id, tally_record_id=ledger_name)
        except Exception:
            pass
        
        return account_id
        
    except Exception as e:
        print(f"[ACCOUNT MAPPING] ✗ Failed to create account: {e}")
        import traceback
        traceback.print_exc()
        return None


def _get_journal_default_account(odoo: OdooClient, journal_id: int, account_type: str = "debit") -> Optional[int]:
    """
    Get the default debit or credit account from a journal.
    
    Args:
        odoo: Odoo client
        journal_id: Journal ID
        account_type: "debit" or "credit"
    
    Returns:
        Account ID or None
    """
    try:
        # Try different possible field names for the default account
        field_names = ["default_account_id", "default_debit_account_id", "default_credit_account_id"]
        
        journal_data = odoo.read("account.journal", [journal_id], field_names) or [{}]
        if journal_data:
            data = journal_data[0]
            
            # Try each field name
            for field_name in field_names:
                default_account = data.get(field_name)
                if default_account:
                    account_id = default_account[0] if isinstance(default_account, (list, tuple)) else default_account
                    print(f"[JOURNAL ACCOUNT] Found default account {account_id} from field '{field_name}'")
                    return account_id
            
            print(f"[JOURNAL ACCOUNT] Warning: No default account found in journal {journal_id}")
            print(f"[JOURNAL ACCOUNT] Available fields: {list(data.keys())}")
    except Exception as e:
        print(f"[JOURNAL ACCOUNT] Warning: Could not get default account from journal: {e}")
    
    return None


def _create_payment_journal_entry(
    odoo: OdooClient,
    journal_id: int,
    date: str,
    ref: str,
    bank_account_id: int,
    particulars: List[Dict[str, Any]],
    payment_type: str,  # "inbound" or "outbound"
    partner_id: Optional[int] = None,
    odoo_company_id: Optional[int] = None,
    tally_receipt_no: Optional[str] = None
) -> int:
    """
    Create a manual journal entry for a payment with multiple particulars.
    
    Args:
        odoo: Odoo client
        journal_id: Odoo journal ID
        date: Payment date
        ref: Reference/voucher number
        bank_account_id: Bank/cash account ID
        particulars: List of dicts with 'account_id', 'amount', 'partner_id', 'name'
        payment_type: "inbound" or "outbound"
        partner_id: Default partner ID
        odoo_company_id: Company ID
        tally_receipt_no: Tally receipt/payment number
    
    Returns:
        Created account.move ID
    """
    print(f"[JOURNAL ENTRY] Creating manual journal entry for {payment_type} payment")
    print(f"[JOURNAL ENTRY] Bank account: {bank_account_id}, Particulars: {len(particulars)}")
    
    # Calculate total amount
    total_amount = sum(abs(p["amount"]) for p in particulars)
    
    # Create journal entry lines
    line_ids = []
    
    # Bank/cash line
    if payment_type == "inbound":
        # Receipt: Bank account DEBIT
        line_ids.append((0, 0, {
            "account_id": bank_account_id,
            "debit": total_amount,
            "credit": 0.0,
            "name": ref or "Payment",
        }))
    else:
        # Payment: Bank account CREDIT
        line_ids.append((0, 0, {
            "account_id": bank_account_id,
            "debit": 0.0,
            "credit": total_amount,
            "name": ref or "Payment",
        }))
    
    # Particular lines
    for particular in particulars:
        particular_name = particular.get("name") or particular.get("ledger_name") or ref or "Payment"
        
        if payment_type == "inbound":
            # Receipt: Particulars CREDIT
            line_ids.append((0, 0, {
                "account_id": particular["account_id"],
                "debit": 0.0,
                "credit": abs(particular["amount"]),
                "name": particular_name,
                "partner_id": particular.get("partner_id") or partner_id,
            }))
        else:
            # Payment: Particulars DEBIT
            line_ids.append((0, 0, {
                "account_id": particular["account_id"],
                "debit": abs(particular["amount"]),
                "credit": 0.0,
                "name": particular_name,
                "partner_id": particular.get("partner_id") or partner_id,
            }))
    
    # Create journal entry
    move_vals = {
        "journal_id": journal_id,
        "date": date,
        "ref": ref,
        "line_ids": line_ids,
        "move_type": "entry",
    }
    
    if odoo_company_id:
        move_vals["company_id"] = int(odoo_company_id)
    
    print(f"[JOURNAL ENTRY] Creating account.move with {len(line_ids)} lines")
    move_id = odoo.create("account.move", move_vals)
    print(f"[JOURNAL ENTRY] Created journal entry ID: {move_id}")
    
    # Set custom field if available
    if tally_receipt_no:
        try:
            odoo.write("account.move", [move_id], {"x_studio_tally_receipt_no": tally_receipt_no})
        except Exception:
            pass
    
    # Post the journal entry
    try:
        odoo.execute_kw("account.move", "action_post", [[move_id]], {})
        print(f"[JOURNAL ENTRY] + Posted journal entry {move_id}")
    except Exception as e:
        print(f"[JOURNAL ENTRY] ✗ Failed to post journal entry: {e}")
        raise
    
    return move_id


def _update_payment_journal_entry_with_particulars(
    odoo: OdooClient,
    store: MappingStore,
    payment_id: int,
    voucher_node,
    account_ledger: str,
    payment_type: str,  # "inbound" or "outbound"
    odoo_company_id: Optional[int] = None,
    skip_receivable_update: bool = False,
    exclude_ledger_names: Optional[List[str]] = None
) -> bool:
    """
    Update an existing payment's journal entry to replace generic debtor/creditor accounts
    with specific Tally particular accounts.
    
    Args:
        odoo: Odoo client
        store: Mapping store
        payment_id: ID of the account.payment record
        voucher_node: Tally voucher XML node
        account_ledger: Bank/cash account ledger name
        payment_type: "inbound" or "outbound"
        odoo_company_id: Company ID
    
    Returns:
        True if successful, False otherwise
    """
    try:
        print(f"[JOURNAL UPDATE] Updating payment {payment_id} journal entry with Tally particulars")
        
        # Get the payment's move_id (journal entry)
        payment_data = odoo.read("account.payment", [payment_id], ["move_id", "state"]) or [{}]
        if not payment_data:
            print(f"[JOURNAL UPDATE] Payment {payment_id} not found")
            return False
        
        move_id_data = payment_data[0].get("move_id")
        if not move_id_data:
            print(f"[JOURNAL UPDATE] No journal entry found for payment {payment_id}")
            return False
        
        move_id = move_id_data[0] if isinstance(move_id_data, (list, tuple)) else move_id_data
        payment_state = payment_data[0].get("state")
        
        print(f"[JOURNAL UPDATE] Found journal entry {move_id}, state: {payment_state}")
        
        # Extract particulars from Tally voucher
        particulars = _extract_particulars(voucher_node, account_ledger, exclude_ledger_names=exclude_ledger_names)
        if not particulars:
            print(f"[JOURNAL UPDATE] No particulars found in Tally voucher")
            return False
        
        print(f"[JOURNAL UPDATE] Extracted {len(particulars)} particulars from Tally")
        
        # Map particulars to Odoo accounts
        mapped_particulars = []
        account_type = "income" if payment_type == "inbound" else "expense"
        
        for particular in particulars:
            ledger_name = particular["ledger_name"]
            account_id = _resolve_account_from_ledger(odoo, store, ledger_name, account_type, odoo_company_id)
            
            if not account_id:
                print(f"[JOURNAL UPDATE] Could not resolve account for '{ledger_name}'")
                continue
            
            mapped_particulars.append({
                "account_id": account_id,
                "amount": particular["amount"],
                "ledger_name": ledger_name,
            })
        
        if not mapped_particulars:
            print(f"[JOURNAL UPDATE] No particulars could be mapped to accounts")
            return False
        
        # Read the journal entry lines
        move_data = odoo.read("account.move", [move_id], ["line_ids", "state"]) or [{}]
        if not move_data:
            print(f"[JOURNAL UPDATE] Journal entry {move_id} not found")
            return False
        
        line_ids = move_data[0].get("line_ids", [])
        move_state = move_data[0].get("state")
        
        print(f"[JOURNAL UPDATE] Journal entry has {len(line_ids)} lines, state: {move_state}")
        
        # If posted, reset to draft first
        if move_state == "posted":
            print(f"[JOURNAL UPDATE] Resetting journal entry to draft")
            odoo.execute_kw("account.move", "button_draft", [[move_id]], {})
        
        # Read all line details
        line_data = odoo.read("account.move.line", line_ids, ["account_id", "debit", "credit", "name"]) or []
        
        print(f"[JOURNAL UPDATE] Line details:")
        for line in line_data:
            acc_id = line["account_id"][0] if isinstance(line["account_id"], (list, tuple)) else line["account_id"]
            acc_name = line["account_id"][1] if isinstance(line["account_id"], (list, tuple)) and len(line["account_id"]) > 1 else "Unknown"
            print(f"[JOURNAL UPDATE]   Line {line['id']}: Account {acc_id} ({acc_name}), Debit={line['debit']}, Credit={line['credit']}")
        
        # Get journal_id properly
        journal_id_data = payment_data[0].get("journal_id")
        journal_id = journal_id_data[0] if isinstance(journal_id_data, (list, tuple)) else journal_id_data
        
        # Find the debtor/creditor line(s) to replace
        # Strategy: Look for receivable/payable account types
        lines_to_update = []
        
        for line in line_data:
            line_account_id = line["account_id"][0] if isinstance(line["account_id"], (list, tuple)) else line["account_id"]
            line_account_name = line["account_id"][1] if isinstance(line["account_id"], (list, tuple)) and len(line["account_id"]) > 1 else ""
            
            # Read the account to check its type
            try:
                # Only read account_type field (internal_type doesn't exist in newer Odoo versions)
                account_data = odoo.read("account.account", [line_account_id], ["account_type", "code"]) or [{}]
                if account_data:
                    acc_type = account_data[0].get("account_type")
                    acc_code = account_data[0].get("code", "")
                    
                    print(f"[JOURNAL UPDATE]   Line {line['id']}: Account {line_account_id} ({line_account_name}), Type: {acc_type}, Code: {acc_code}")
                    
                    # Check if this is a receivable or payable account (debtor/creditor)
                    if acc_type in ["receivable", "payable", "asset_receivable", "liability_payable"]:
                        if skip_receivable_update:
                            print(f"[JOURNAL UPDATE]   Skipping line {line['id']} (receivable/payable - skip for reconciliation)")
                        else:
                            print(f"[JOURNAL UPDATE]   + Marking line {line['id']} for update (receivable/payable account)")
                            lines_to_update.append(line)
                    else:
                        print(f"[JOURNAL UPDATE]   Skipping line {line['id']} (not receivable/payable)")
            except Exception as e:
                print(f"[JOURNAL UPDATE]   Warning: Could not read account {line_account_id}: {e}")
                # Fallback: if we can't read the account, skip this line
                continue
        
        print(f"[JOURNAL UPDATE] Found {len(lines_to_update)} debtor/creditor lines to update")
        
        # If we have exactly one line to update and one particular, simple replacement
        if len(lines_to_update) == 1 and len(mapped_particulars) == 1:
            line_id = lines_to_update[0]["id"]
            particular = mapped_particulars[0]
            
            update_vals = {
                "account_id": particular["account_id"],
                "name": particular["ledger_name"],
            }
            
            print(f"[JOURNAL UPDATE] Updating line {line_id} with account ID {particular['account_id']} ('{particular['ledger_name']}')")
            odoo.write("account.move.line", [line_id], update_vals)
            print(f"[JOURNAL UPDATE] + Updated line {line_id} with account '{particular['ledger_name']}'")

        
        # If multiple particulars, update first line and add additional lines
        elif len(mapped_particulars) > 1:
            print(f"[JOURNAL UPDATE] Multiple particulars detected ({len(mapped_particulars)} particulars) - updating and adding lines")
            
            if not lines_to_update:
                print(f"[JOURNAL UPDATE] ✗ No debtor/creditor line found to update")
                return False
            
            # Update the first existing debtor/creditor line with the first particular
            first_line_id = lines_to_update[0]["id"]
            first_particular = mapped_particulars[0]
            
            if payment_type == "inbound":
                # Receipt: Particulars CREDIT
                update_vals = {
                    "account_id": first_particular["account_id"],
                    "partner_id": first_particular.get("partner_id"),
                    "name": first_particular["ledger_name"],
                    "debit": 0.0,
                    "credit": abs(first_particular["amount"]),
                }
            else:
                # Payment: Particulars DEBIT
                update_vals = {
                    "account_id": first_particular["account_id"],
                    "partner_id": first_particular.get("partner_id"),
                    "name": first_particular["ledger_name"],
                    "debit": abs(first_particular["amount"]),
                    "credit": 0.0,
                }
            
            try:
                # Use context to skip balance validation during update
                odoo.execute_kw("account.move.line", "write", [[first_line_id], update_vals], {"context": {"check_move_validity": False}})
                print(f"[JOURNAL UPDATE] + Updated line 1/{len(mapped_particulars)}: '{first_particular['ledger_name']}' - Debit: {update_vals['debit']}, Credit: {update_vals['credit']}")
            except Exception as e:
                print(f"[JOURNAL UPDATE] ✗ Failed to update first line: {e}")
                return False
            
            # Add additional lines for remaining particulars
            for idx, particular in enumerate(mapped_particulars[1:], 2):
                if payment_type == "inbound":
                    # Receipt: Particulars CREDIT
                    line_vals = {
                        "move_id": move_id,
                        "account_id": particular["account_id"],
                        "partner_id": particular.get("partner_id"),
                        "debit": 0.0,
                        "credit": abs(particular["amount"]),
                        "name": particular["ledger_name"],
                    }
                else:
                    # Payment: Particulars DEBIT
                    line_vals = {
                        "move_id": move_id,
                        "account_id": particular["account_id"],
                        "partner_id": particular.get("partner_id"),
                        "debit": abs(particular["amount"]),
                        "credit": 0.0,
                        "name": particular["ledger_name"],
                    }
                
                try:
                    # Use context to skip balance validation during creation
                    new_line_id = odoo.execute_kw("account.move.line", "create", [line_vals], {"context": {"check_move_validity": False}})
                    print(f"[JOURNAL UPDATE] + Created line {idx}/{len(mapped_particulars)}: '{particular['ledger_name']}' - Debit: {line_vals['debit']}, Credit: {line_vals['credit']}")
                except Exception as e:
                    print(f"[JOURNAL UPDATE] ✗ Failed to create line for '{particular['ledger_name']}': {e}")



        
        # Re-post the journal entry
        if move_state == "posted":
            print(f"[JOURNAL UPDATE] Re-posting journal entry")
            odoo.execute_kw("account.move", "action_post", [[move_id]], {})
        
        print(f"[JOURNAL UPDATE] + Successfully updated journal entry {move_id}")
        return True
        
    except Exception as e:
        print(f"[JOURNAL UPDATE] ✗ Failed to update journal entry: {e}")
        import traceback
        traceback.print_exc()
        return False






def _sync_payment_like(
    tally: TallyClient,
    odoo: OdooClient,
    store: MappingStore,
    voucher_type: str,
    payment_type: str,  # inbound|outbound
    partner_type: str,  # customer|supplier
    prefer_journal_types: List[str],
    entity: str,
    config=None,
) -> Tuple[int, int]:
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[{entity.upper()} SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers(voucher_type, from_date=from_date, to_date=to_date)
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
            vno = _txt(v, "VOUCHERNUMBER")
            date_iso = _parse_date(_txt(v, "DATE"))
            partner_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            partner_id = _resolve_partner_id(odoo, partner_name)
            if not partner_id:
                store.dead_letter(entity, guid or vno or master_id, f"Partner not resolved: {partner_name}")
                continue

            # Determine amount: pick the absolute of the PARTY ledger amount if present; otherwise sum of amounts with sign heuristics
            amount = 0.0
            party_amount = None
            for le in v.findall(".//LEDGERENTRIES.LIST"):
                lname = _txt(le, "LEDGERNAME")
                amt = _parse_amount(_txt(le, "AMOUNT"))
                if lname and partner_name and lname.strip().lower() == partner_name.strip().lower():
                    party_amount = abs(amt)
                    break
            if party_amount is not None and party_amount > 0:
                amount = party_amount
            else:
                # fallback: absolute of first amount
                for le in v.findall(".//LEDGERENTRIES.LIST"):
                    amt = _parse_amount(_txt(le, "AMOUNT"))
                    if amt:
                        amount = abs(amt)
                        break
            if amount <= 0:
                store.dead_letter(entity, guid or vno or master_id, "Zero amount")
                continue

            journal_id = _find_journal(odoo, prefer_journal_types) or _find_journal(odoo, ["bank", "cash"])  # final fallback
            if not journal_id:
                store.dead_letter(entity, guid or vno or master_id, "No journal found")
                continue
            method_line_id = _find_payment_method_line(odoo, journal_id, payment_type)

            base_vals: Dict[str, Any] = {
                "payment_type": payment_type,
                "partner_type": partner_type,
                "partner_id": partner_id,
                "amount": amount,
                "date": date_iso,
                "ref": vno or None,
                "journal_id": journal_id,
            }
            if method_line_id:
                base_vals["payment_method_line_id"] = method_line_id

            mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            pay_id = mapping.get("odoo_id") if mapping else None
            exists = odoo.search("account.payment", [["id", "=", pay_id]], limit=1) if pay_id else None

            if exists:
                odoo.write("account.payment", [pay_id], base_vals)
                updated += 1
            else:
                pay_id = odoo.create("account.payment", base_vals)
                created += 1
                
                # Auto-post the payment
                try:
                    odoo.execute_kw("account.payment", "action_post", [[pay_id]], {})
                    print(f"[{entity.upper()} SYNC] Posted payment {pay_id}")
                except Exception as e:
                    print(f"[{entity.upper()} SYNC] Warning: Could not post payment {pay_id}: {e}")

            key = guid or vno or master_id
            if key and pay_id:
                store.upsert(entity, key, "account.payment", pay_id, tally_master_id=master_id, tally_record_id=vno)
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            store.dead_letter(entity, gid, str(e))

    return created, updated


def sync_receipts(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Sync Tally Receipt vouchers as Odoo customer payments, matching each bill allocation's
    'Agst Ref' (against reference number) with the invoice field x_studio_tally_sales_no.

    For each bill allocation matched to an invoice:
    - Register an inbound payment on the invoice for the allocated amount using account.payment.register
    - Set account.payment.x_studio_tally_receipt_no = Tally VOUCHERNUMBER
    - Idempotency: skip if a payment already exists with x_studio_tally_receipt_no = voucher number
      and same partner and amount
    """
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[RECEIPT SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Receipt", from_date=from_date, to_date=to_date)
    odoo.authenticate()
    
    vouchers = root.findall(".//VOUCHER")
    print(f"[RECEIPT SYNC] Fetched {len(vouchers)} total vouchers from Tally")
    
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
        
        print(f"[RECEIPT SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering
    receipt_vouchers = []
    for v in vouchers:
        vt_raw = _txt(v, "VOUCHERTYPENAME")
        vt_lower = vt_raw.lower()
        if vt_lower == "receipt":
            receipt_vouchers.append(v)
    
    print(f"[RECEIPT SYNC] After voucher type filtering: {len(receipt_vouchers)} Receipt vouchers")
    vouchers = receipt_vouchers
    
    created, updated = 0, 0
    entity = "receipt"

    def _get_partner_bill_allocations(voucher_node, partner_name: str) -> List[Dict[str, Any]]:
        allocs: List[Dict[str, Any]] = []
        # Find the LEDGERENTRIES for the partner and collect BILLALLOCATIONS
        for le in list(voucher_node.findall(".//LEDGERENTRIES.LIST")) + list(voucher_node.findall(".//ALLLEDGERENTRIES.LIST")):
            lname = _txt(le, "LEDGERNAME")
            if not lname:
                continue
            if partner_name and lname.strip().lower() != partner_name.strip().lower():
                # only collect from the party ledger section to avoid bank/cash lines
                continue
            for ba in le.findall(".//BILLALLOCATIONS.LIST"):
                billtype = (_txt(ba, "BILLTYPE") or "").strip().lower()
                name = _txt(ba, "NAME") or _txt(ba, "BILLREF")
                amt = _parse_amount(_txt(ba, "AMOUNT"))
                if not name:
                    continue
                # Only consider allocations against existing references; 'New Ref' usually means advance
                if billtype and billtype not in ("agst ref", "against ref", "against reference", "against"):
                    # Keep 'agst ref' variants only
                    continue
                if amt == 0:
                    continue
                allocs.append({"ref": name.strip(), "amount": abs(amt)})
        return allocs


    for v in vouchers:
        try:
            vt = (_txt(v, "VOUCHERTYPENAME") or "").lower()
            # Only process "Receipt" vouchers, not "Receipt Note"
            if vt != "receipt":
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            vno = _txt(v, "VOUCHERNUMBER")
            date_iso = _parse_date(_txt(v, "DATE"))
            partner_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            try:
                print(f"[RECEIPT SYNC] Processing voucher vno='{vno}' vt='{vt}' partner='{partner_name}' date='{date_iso}' guid='{guid}'")
            except Exception:
                pass
            partner_id = _resolve_partner_id(odoo, partner_name)
            if not partner_id:
                store.dead_letter(entity, guid or vno or master_id, f"Partner not resolved: {partner_name}")
                continue

            # Extract account ledger name from voucher (bank/cash account)
            account_ledger = _extract_account_ledger(v, partner_name)
            if account_ledger:
                print(f"[RECEIPT SYNC] Extracted account ledger: '{account_ledger}'")
            
            # Determine journal using account ledger mapping
            journal_id = _resolve_journal_from_account(odoo, store, account_ledger, ["bank", "cash"], odoo_company_id)
            
            # Swap detection: if journal lookup fails for account_ledger but
            # partner_name looks like a bank account (has a journal), swap them.
            # This handles Tally vouchers where PARTYNAME = bank and ledger = customer.
            if not journal_id and account_ledger:
                swap_journal_id = _resolve_journal_from_account(odoo, store, partner_name, ["bank", "cash"], odoo_company_id)
                if swap_journal_id:
                    print(f"[RECEIPT SYNC] ⚠ Detected partner/ledger swap: PARTYNAME='{partner_name}' is a bank, actual partner='{account_ledger}'")
                    # Swap: partner_name becomes the account_ledger's value, account_ledger becomes partner_name
                    real_partner_name = account_ledger
                    account_ledger = partner_name
                    partner_name = real_partner_name
                    journal_id = swap_journal_id
                    # Re-resolve partner with the correct name
                    partner_id = _resolve_partner_id(odoo, partner_name)
                    if not partner_id:
                        store.dead_letter(entity, guid or vno or master_id, f"Partner not resolved after swap: {partner_name}")
                        continue
                    print(f"[RECEIPT SYNC]   Swapped → partner='{partner_name}', account_ledger='{account_ledger}', journal={journal_id}")
            
            if not journal_id:
                store.dead_letter(entity, guid or vno or master_id, "No journal found")
                continue
            method_line_id = _find_payment_method_line(odoo, journal_id, "inbound")

            # Collect bill allocations for the partner line
            allocations = _get_partner_bill_allocations(v, partner_name) or []
            try:
                print(f"[RECEIPT SYNC]   Found {len(allocations)} bill allocations for partner '{partner_name}'")
                if allocations:
                    for a in allocations:
                        print(f"[RECEIPT SYNC]     Agst Ref='{a.get('ref')}', amount={a.get('amount')}")
            except Exception:
                pass
            
            # Compute amount - SUM ALL particulars (excluding bank/cash account)
            # This ensures we capture the TOTAL receipt amount, not just one line item
            party_amount = 0.0
            ledger_entries = list(v.findall(".//ALLLEDGERENTRIES.LIST")) or list(v.findall(".//LEDGERENTRIES.LIST"))
            if not ledger_entries:
                ledger_entries = v.findall(".//LEDGERENTRIES.LIST")
            
            # Sum all ledger entries EXCEPT the bank/cash account ledger
            for le in ledger_entries:
                lname = _txt(le, "LEDGERNAME")
                amt = _parse_amount(_txt(le, "AMOUNT"))
                
                # Skip the bank/cash account ledger (identified by matching account_ledger)
                if account_ledger and lname and lname.strip().lower() == account_ledger.strip().lower():
                    continue
                
                # Sum all other ledger entries (particulars/customers)
                if amt != 0:
                    party_amount += abs(amt)
            
            if not party_amount or party_amount <= 0:
                print("[RECEIPT SYNC]   Skipping voucher due to zero amount")
                continue
            
            if not allocations:
                # Attempt to derive an 'Agst Ref' style reference directly from REFERENCE or VOUCHERNUMBER
                # to link payment to a single invoice even if no bill allocations.
                raw_ref = _txt(v, "REFERENCE") or None
                # Since invoices now store VOUCHERNUMBER in x_studio_tally_sales_no, prefer vno for matching
                fallback_ref = vno or raw_ref
                invoice_match_ids: List[int] = []
                if fallback_ref and partner_id:
                    try:
                        invoice_match_ids = odoo.search(
                            "account.move",
                            [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["x_studio_tally_sales_no", "=", fallback_ref]],
                            limit=1,
                        ) or []
                        if not invoice_match_ids:
                            invoice_match_ids = odoo.search(
                                "account.move",
                                [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["x_studio_tally_sales_no", "ilike", fallback_ref]],
                                limit=1,
                            ) or []
                        if invoice_match_ids:
                            print(f"[RECEIPT SYNC]   Fallback matched invoice {invoice_match_ids[0]} via x_studio_tally_sales_no='{fallback_ref}'")
                    except Exception as e_ref:
                        print(f"[RECEIPT SYNC]   Fallback invoice match failed: {e_ref}")

                if invoice_match_ids:
                    # Register payment against matched invoice via wizard for linkage
                    inv_id = invoice_match_ids[0]
                    
                    # Check if payment already exists by mapping BEFORE creating via wizard
                    mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                    existing_pay_id = mapping.get("odoo_id") if mapping else None
                    existing_payment = odoo.search("account.payment", [["id", "=", existing_pay_id]], limit=1) if existing_pay_id else None
                    
                    if existing_payment:
                        # Update existing payment instead of creating via wizard
                        update_vals = {
                            "amount": party_amount,
                            "date": date_iso or None,
                            "journal_id": journal_id,
                        }
                        if method_line_id:
                            update_vals["payment_method_line_id"] = method_line_id
                        
                        odoo.write("account.payment", [existing_pay_id], update_vals)
                        if vno:
                            try:
                                odoo.write("account.payment", [existing_pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        updated += 1
                        print(f"[RECEIPT SYNC]   Fallback updated existing payment {existing_pay_id} for invoice {inv_id}, amount={party_amount}")
                        continue
                    
                    # No existing payment, create directly (NOT via wizard - wizard ignores amount)
                    try:
                        inv_state = (odoo.read("account.move", [inv_id], ["state"]) or [{}])[0].get("state")
                        if inv_state != "posted":
                            odoo.execute_kw("account.move", "action_post", [[inv_id]], {})
                    except Exception:
                        pass
                    
                    pay_vals = {
                        "payment_type": "inbound",
                        "partner_type": "customer",
                        "partner_id": partner_id,
                        "amount": party_amount,
                        "date": date_iso or None,
                        "journal_id": journal_id,
                    }
                    if method_line_id:
                        pay_vals["payment_method_line_id"] = method_line_id
                    if vno:
                        pay_vals["memo"] = f"Tally Receipt {vno}"
                    if odoo_company_id:
                        pay_vals["company_id"] = int(odoo_company_id)
                    
                    try:
                        print(f"[RECEIPT SYNC]   Fallback creating direct payment for invoice {inv_id}, amount={party_amount}")
                        new_pay_id = odoo.create("account.payment", pay_vals, company_id=odoo_company_id if odoo_company_id else None)
                        if vno:
                            try:
                                odoo.write("account.payment", [new_pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        
                        # Post the payment
                        odoo.execute_kw("account.payment", "action_post", [[new_pay_id]], {})
                        print(f"[RECEIPT SYNC]   Created and posted payment {new_pay_id}")
                        
                        # Reconcile with invoice
                        pay_move_data = odoo.read("account.payment", [new_pay_id], ["move_id"]) or [{}]
                        pay_move_id = pay_move_data[0].get("move_id")
                        if isinstance(pay_move_id, (list, tuple)):
                            pay_move_id = pay_move_id[0]
                        
                        if pay_move_id:
                            pay_lines = odoo.execute_kw("account.move.line", "search_read", [
                                [["move_id", "=", pay_move_id],
                                 ["account_id.account_type", "=", "asset_receivable"]]
                            ], {"fields": ["id", "debit", "credit"]})
                            inv_lines = odoo.execute_kw("account.move.line", "search_read", [
                                [["move_id", "=", inv_id],
                                 ["account_id.account_type", "=", "asset_receivable"],
                                 ["reconciled", "=", False]]
                            ], {"fields": ["id", "debit", "credit"]})
                            print(f"[RECEIPT SYNC]   Pay receivable lines: {[l['id'] for l in pay_lines]}")
                            print(f"[RECEIPT SYNC]   Invoice receivable lines: {[l['id'] for l in inv_lines]}")
                            if pay_lines and inv_lines:
                                all_ids = [l["id"] for l in pay_lines] + [l["id"] for l in inv_lines]
                                try:
                                    odoo.execute_kw("account.move.line", "reconcile", [all_ids], {})
                                    print(f"[RECEIPT SYNC]   + Reconciled payment {new_pay_id} with invoice {inv_id}")
                                except Exception as e:
                                    print(f"[RECEIPT SYNC]   Warning: Could not reconcile: {e}")
                        
                        created += 1
                        key = guid or vno or master_id
                        if key:
                            try:
                                store.upsert(entity, key, "account.payment", new_pay_id, tally_master_id=master_id, tally_record_id=vno)
                                print(f"[RECEIPT SYNC]   Stored mapping for fallback voucher {vno} -> payment {new_pay_id}")
                            except Exception as e:
                                print(f"[RECEIPT SYNC]   Failed to store mapping: {e}")
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   ✗ Fallback payment creation failed: {e}")
                        created += 1  # Count as processed
                    continue

                else:
                    # Create standalone payment (no invoice match)
                    # Check if payment already exists by mapping
                    mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
                    pay_id = mapping.get("odoo_id") if mapping else None
                    exists = odoo.search("account.payment", [["id", "=", pay_id]], limit=1) if pay_id else None
                    
                    base_vals: Dict[str, Any] = {
                        "payment_type": "inbound",
                        "partner_type": "customer",
                        "partner_id": partner_id,
                        "amount": party_amount,
                        "date": date_iso,
                        "journal_id": journal_id,
                    }
                    if method_line_id:
                        base_vals["payment_method_line_id"] = method_line_id
                    
                    if exists:
                        odoo.write("account.payment", [pay_id], base_vals)
                        if vno:
                            try:
                                odoo.write("account.payment", [pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        updated += 1
                        print(f"[RECEIPT SYNC]   Updated existing payment {pay_id}")
                        
                        # Update journal entry with particulars
                        try:
                            _update_payment_journal_entry_with_particulars(
                                odoo=odoo,
                                store=store,
                                payment_id=pay_id,
                                voucher_node=v,
                                account_ledger=account_ledger,
                                payment_type="inbound",
                                odoo_company_id=odoo_company_id
                            )
                        except Exception as e:
                            print(f"[RECEIPT SYNC]   Warning: Could not update journal entry: {e}")
                        
                    else:
                        # Set company_id only for new records
                        if odoo_company_id:
                             base_vals["company_id"] = int(odoo_company_id)
                        pay_id = odoo.create("account.payment", base_vals, company_id=odoo_company_id if odoo_company_id else None)
                        if vno:
                            try:
                                odoo.write("account.payment", [pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        created += 1
                        print(f"[RECEIPT SYNC]   Created new payment {pay_id}")
                        
                        # Auto-post the payment
                        try:
                            odoo.execute_kw("account.payment", "action_post", [[pay_id]], {})
                            print(f"[RECEIPT SYNC]   Posted payment {pay_id}")
                        except Exception as e:
                            print(f"[RECEIPT SYNC]   Warning: Could not post payment {pay_id}: {e}")
                        
                        # Update journal entry with particulars
                        try:
                            _update_payment_journal_entry_with_particulars(
                                odoo=odoo,
                                store=store,
                                payment_id=pay_id,
                                voucher_node=v,
                                account_ledger=account_ledger,
                                payment_type="inbound",
                                odoo_company_id=odoo_company_id
                            )
                        except Exception as e:
                            print(f"[RECEIPT SYNC]   Warning: Could not update journal entry: {e}")
                    
                        # Store mapping
                        key = guid or vno or master_id
                        if key and pay_id:
                            store.upsert(entity, key, "account.payment", pay_id, tally_master_id=master_id, tally_record_id=vno)

                    continue


            # Check if payment already exists by mapping BEFORE processing allocations
            mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            existing_pay_id = mapping.get("odoo_id") if mapping else None
            existing_payment = odoo.search("account.payment", [["id", "=", existing_pay_id]], limit=1) if existing_pay_id else None
            
            # Idempotency check: if payment exists with same receipt no + partner + total amount, skip
            if existing_payment and vno:
                try:
                    existing_data = odoo.read("account.payment", [existing_pay_id], ["partner_id", "amount"]) or [{}]
                    if existing_data:
                        existing_partner = existing_data[0].get("partner_id")
                        existing_partner_id = existing_partner[0] if isinstance(existing_partner, (list, tuple)) else existing_partner
                        existing_amount = float(existing_data[0].get("amount") or 0.0)
                        if existing_partner_id == partner_id and existing_amount == party_amount:
                            print(f"[RECEIPT SYNC]   Skipping voucher {vno} - payment {existing_pay_id} already exists with correct amount {party_amount}")
                            continue
                except Exception:
                    pass
            
            # Collect all matching invoice+amount pairs from allocations
            matched_allocations: List[Dict[str, Any]] = []
            unmatched_refs: List[str] = []
            
            for alloc in allocations:
                agst_ref = alloc.get("ref")
                alloc_amount = float(alloc.get("amount") or 0.0)
                if not agst_ref or alloc_amount <= 0:
                    continue

                try:
                    print(f"[RECEIPT SYNC]   Processing allocation: Agst Ref='{agst_ref}', amount={alloc_amount}")
                except Exception:
                    pass

                # Find invoice by x_studio_tally_sales_no and partner
                try:
                    print(f"[RECEIPT SYNC]   Searching invoices: partner_id={partner_id}, agst_ref='{agst_ref}'")
                except Exception:
                    pass
                
                inv_ids = []
                # Try custom field first
                try:
                    inv_ids = odoo.search(
                        "account.move",
                        [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["x_studio_tally_sales_no", "=", agst_ref]],
                        limit=1,
                    ) or []
                    if inv_ids:
                        try:
                            print(f"[RECEIPT SYNC]   Found invoice {inv_ids[0]} by x_studio_tally_sales_no exact match")
                        except Exception:
                            pass
                except Exception as e:
                    try:
                        print(f"[RECEIPT SYNC]   x_studio_tally_sales_no field search failed: {e}")
                    except Exception:
                        pass
                
                if not inv_ids:
                    # try ilike as fallback on the custom field
                    try:
                        inv_ids = odoo.search(
                            "account.move",
                            [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["x_studio_tally_sales_no", "ilike", agst_ref]],
                            limit=1,
                        ) or []
                        if inv_ids:
                            try:
                                print(f"[RECEIPT SYNC]   Found invoice {inv_ids[0]} by x_studio_tally_sales_no ilike")
                            except Exception:
                                pass
                    except Exception:
                        pass
                
                if not inv_ids:
                    # Fallback: try matching by standard invoice 'ref' or 'name' fields if custom field not set
                    try:
                        fb = odoo.search(
                            "account.move",
                            [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["ref", "=", agst_ref]],
                            limit=1,
                        ) or []
                        if not fb:
                            fb = odoo.search(
                                "account.move",
                                [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["ref", "ilike", agst_ref]],
                                limit=1,
                            ) or []
                        if not fb:
                            fb = odoo.search(
                                "account.move",
                                [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["name", "=", agst_ref]],
                                limit=1,
                            ) or []
                        if not fb:
                            fb = odoo.search(
                                "account.move",
                                [["move_type", "=", "out_invoice"], ["partner_id", "=", partner_id], ["name", "ilike", agst_ref]],
                                limit=1,
                            ) or []
                        if fb:
                            inv_ids = fb
                            try:
                                print(f"[RECEIPT SYNC]   Fallback found invoice {inv_ids[0]} by ref/name match (partner-limited)")
                            except Exception:
                                pass
                    except Exception:
                        pass

                    # Final broad fallback: try matching invoice anywhere (no partner filter)
                    if not inv_ids:
                        try:
                            broad = odoo.search(
                                "account.move",
                                [["move_type", "=", "out_invoice"], ["x_studio_tally_sales_no", "=", agst_ref]],
                                limit=1,
                            ) or []
                            if not broad:
                                broad = odoo.search(
                                    "account.move",
                                    [["move_type", "=", "out_invoice"], ["ref", "=", agst_ref]],
                                    limit=1,
                                ) or []
                            if not broad:
                                broad = odoo.search(
                                    "account.move",
                                    [["move_type", "=", "out_invoice"], ["name", "=", agst_ref]],
                                    limit=1,
                                ) or []
                            if broad:
                                inv_ids = broad
                                try:
                                    print(f"[RECEIPT SYNC]   Broad fallback found invoice {inv_ids[0]} by global search (no partner filter)")
                                except Exception:
                                    pass
                        except Exception:
                            pass

                if inv_ids:
                    matched_allocations.append({"invoice_id": inv_ids[0], "amount": alloc_amount, "ref": agst_ref})
                else:
                    unmatched_refs.append(agst_ref)
                    try:
                        print(f"[RECEIPT SYNC]   No invoice match for Agst Ref='{agst_ref}'")
                    except Exception:
                        pass

            # Summary of matching results
            try:
                print(f"[RECEIPT SYNC]   Matched {len(matched_allocations)} invoices out of {len(allocations)} allocations")
                if unmatched_refs:
                    print(f"[RECEIPT SYNC]   Unmatched refs: {', '.join(unmatched_refs)}")
            except Exception:
                pass

            # Create SEPARATE payments for each matched allocation
            if matched_allocations:
                new_payment_ids = []
                
                for alloc_info in matched_allocations:
                    alloc_inv_id = alloc_info["invoice_id"]
                    alloc_amount = alloc_info["amount"]
                    alloc_ref = alloc_info["ref"]
                    
                    # Ensure invoice is posted
                    try:
                        inv_state = (odoo.read("account.move", [alloc_inv_id], ["state"]) or [{}])[0].get("state")
                        if inv_state != "posted":
                            odoo.execute_kw("account.move", "action_post", [[alloc_inv_id]], {})
                    except Exception:
                        pass
                    
                    # Create payment for this allocation
                    pay_vals = {
                        "payment_type": "inbound",
                        "partner_type": "customer",
                        "partner_id": partner_id,
                        "amount": alloc_amount,
                        "date": date_iso or None,
                        "journal_id": journal_id,
                    }
                    if method_line_id:
                        pay_vals["payment_method_line_id"] = method_line_id
                    if vno:
                        pay_vals["memo"] = f"Tally Receipt {vno} - {alloc_ref}"
                    if odoo_company_id:
                        pay_vals["company_id"] = int(odoo_company_id)
                    
                    try:
                        print(f"[RECEIPT SYNC]   Creating payment for invoice {alloc_inv_id} (ref={alloc_ref}), amount={alloc_amount}")
                        new_pay_id = odoo.create("account.payment", pay_vals, company_id=odoo_company_id if odoo_company_id else None)
                        if vno:
                            try:
                                odoo.write("account.payment", [new_pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        
                        # Post the payment
                        odoo.execute_kw("account.payment", "action_post", [[new_pay_id]], {})
                        print(f"[RECEIPT SYNC]   Created and posted payment {new_pay_id} for amount={alloc_amount}")
                        
                        # Update journal entry with Tally particulars (resets to draft then re-posts)
                        # skip_receivable_update=True keeps receivable line on Debtors account
                        # so it matches the invoice's receivable line for reconciliation
                        _update_payment_journal_entry_with_particulars(
                            odoo=odoo,
                            store=store,
                            payment_id=new_pay_id,
                            voucher_node=v,
                            account_ledger=account_ledger,
                            payment_type="inbound",
                            odoo_company_id=odoo_company_id,
                            skip_receivable_update=True
                        )
                        
                        # Reconcile AFTER journal update
                        pay_move_data = odoo.read("account.payment", [new_pay_id], ["move_id"]) or [{}]
                        pay_move_id = pay_move_data[0].get("move_id")
                        if isinstance(pay_move_id, (list, tuple)):
                            pay_move_id = pay_move_id[0]
                        
                        if pay_move_id:
                            pay_lines = odoo.execute_kw("account.move.line", "search_read", [
                                [["move_id", "=", pay_move_id],
                                 ["account_id.account_type", "=", "asset_receivable"]]
                            ], {"fields": ["id"]})
                            inv_lines = odoo.execute_kw("account.move.line", "search_read", [
                                [["move_id", "=", alloc_inv_id],
                                 ["account_id.account_type", "=", "asset_receivable"],
                                 ["reconciled", "=", False]]
                            ], {"fields": ["id"]})
                            
                            if pay_lines and inv_lines:
                                all_line_ids = [l["id"] for l in pay_lines] + [l["id"] for l in inv_lines]
                                try:
                                    odoo.execute_kw("account.move.line", "reconcile", [all_line_ids], {})
                                    print(f"[RECEIPT SYNC]   + Reconciled payment {new_pay_id} with invoice {alloc_inv_id}")
                                except Exception as e:
                                    print(f"[RECEIPT SYNC]   Warning: Could not reconcile: {e}")
                            else:
                                print(f"[RECEIPT SYNC]   Warning: No lines to reconcile (pay={len(pay_lines)}, inv={len(inv_lines)})")
                        
                        new_payment_ids.append(new_pay_id)
                        created += 1
                        print(f"[RECEIPT SYNC]   + Payment {new_pay_id} created for invoice {alloc_inv_id}, amount={alloc_amount}")
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   ✗ Failed to create payment for ref={alloc_ref}: {e}")
                
                # Store mapping using the first payment ID
                key = guid or vno or master_id
                if key and new_payment_ids:
                    try:
                        store.upsert(entity, key, "account.payment", new_payment_ids[0], tally_master_id=master_id, tally_record_id=vno)
                        print(f"[RECEIPT SYNC]   Stored mapping for voucher {vno} -> payment(s) {new_payment_ids}")
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   Failed to store mapping: {e}")
            else:
                # No invoices matched - create standalone payment
                print(f"[RECEIPT SYNC]   No invoice matches found - creating standalone payment")
                
                # Check if payment already exists
                if existing_payment:
                    print(f"[RECEIPT SYNC]   Payment already exists (ID: {existing_pay_id}), updating")
                    
                    base_vals: Dict[str, Any] = {
                        "payment_type": "inbound",
                        "partner_type": "customer",
                        "partner_id": partner_id,
                        "amount": party_amount,
                        "date": date_iso,
                        "journal_id": journal_id,
                    }
                    if method_line_id:
                        base_vals["payment_method_line_id"] = method_line_id
                    
                    odoo.write("account.payment", [existing_pay_id], base_vals)
                    if vno:
                        try:
                            odoo.write("account.payment", [existing_pay_id], {"x_studio_tally_receipt_no": vno})
                        except Exception:
                            pass
                    updated += 1
                    
                    # Update journal entry with particulars
                    try:
                        _update_payment_journal_entry_with_particulars(
                            odoo=odoo,
                            store=store,
                            payment_id=existing_pay_id,
                            voucher_node=v,
                            account_ledger=account_ledger,
                            payment_type="inbound",
                            odoo_company_id=odoo_company_id
                        )
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   Warning: Could not update journal entry: {e}")
                    
                    continue
                
                # Create new payment
                base_vals: Dict[str, Any] = {
                    "payment_type": "inbound",
                    "partner_type": "customer",
                    "partner_id": partner_id,
                    "amount": party_amount,
                    "date": date_iso,
                    "journal_id": journal_id,
                }
                if method_line_id:
                    base_vals["payment_method_line_id"] = method_line_id
                if odoo_company_id:
                    base_vals["company_id"] = int(odoo_company_id)
                
                try:
                    pay_id = odoo.create("account.payment", base_vals, company_id=odoo_company_id if odoo_company_id else None)
                    if vno:
                        try:
                            odoo.write("account.payment", [pay_id], {"x_studio_tally_receipt_no": vno})
                        except Exception:
                            pass
                    created += 1
                    print(f"[RECEIPT SYNC]   Created new payment {pay_id}")
                    
                    # Auto-post the payment
                    try:
                        odoo.execute_kw("account.payment", "action_post", [[pay_id]], {})
                        print(f"[RECEIPT SYNC]   Posted payment {pay_id}")
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   Warning: Could not post payment {pay_id}: {e}")
                    
                    # Update journal entry with particulars
                    try:
                        _update_payment_journal_entry_with_particulars(
                            odoo=odoo,
                            store=store,
                            payment_id=pay_id,
                            voucher_node=v,
                            account_ledger=account_ledger,
                            payment_type="inbound",
                            odoo_company_id=odoo_company_id
                        )
                    except Exception as e:
                        print(f"[RECEIPT SYNC]   Warning: Could not update journal entry: {e}")
                    
                    # Store mapping
                    key = guid or vno or master_id
                    if key and pay_id:
                        store.upsert(entity, key, "account.payment", pay_id, tally_master_id=master_id, tally_record_id=vno)
                
                except Exception as e_create:
                    print(f"[RECEIPT SYNC]   Failed to create payment: {e_create}")
                    import traceback
                    traceback.print_exc()
                    store.dead_letter(entity, guid or vno or master_id, f"Failed to create payment: {e_create}")



        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            try:
                print(f"[RECEIPT SYNC] ERROR processing voucher {gid}: {e}")
                import traceback
                traceback.print_exc()
            except Exception:
                pass
            store.dead_letter(entity, gid, str(e))

    return created, updated


def _get_vendor_bill_allocations(voucher_node, partner_name: str) -> List[Dict[str, Any]]:
    """
    Extract all vendor bill allocations from a Payment voucher.
    Returns a list of dicts with 'ref' (bill reference) and 'amount' keys.
    """
    allocs: List[Dict[str, Any]] = []
    # Find the LEDGERENTRIES for the partner and collect BILLALLOCATIONS
    ledger_entries = list(voucher_node.findall(".//ALLLEDGERENTRIES.LIST")) or list(voucher_node.findall(".//LEDGERENTRIES.LIST"))
    
    for le in ledger_entries:
        lname = _txt(le, "LEDGERNAME")
        if not lname:
            continue
        if partner_name and lname.strip().lower() != partner_name.strip().lower():
            # only collect from the party ledger section to avoid bank/cash lines
            continue
        for ba in le.findall(".//BILLALLOCATIONS.LIST"):
            billtype = (_txt(ba, "BILLTYPE") or "").strip().lower()
            name = _txt(ba, "NAME") or _txt(ba, "BILLREF")
            amt = _parse_amount(_txt(ba, "AMOUNT"))
            if not name:
                continue
            # Only consider allocations against existing references
            if billtype and billtype not in ("agst ref", "against ref", "against reference", "against", "agst"):
                continue
            if amt == 0:
                continue
            # Normalize and ignore placeholders
            name_normalized = str(name).strip()
            if name_normalized.upper() in {"N/A", "NA", "NOT APPLICABLE", "NONE", "-", ""}:
                continue
            allocs.append({"ref": name_normalized, "amount": abs(amt)})
    return allocs


def sync_vendor_payments(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Sync Tally Payment vouchers to Odoo vendor payments with vendor bill matching.
    - Fetches Payment vouchers from Tally
    - Extracts Agst (Against) reference from BILLALLOCATIONS
    - Matches against Odoo vendor bills by x_studio_tally_purchase_no field
    - If matched: Creates payment from the matched vendor bill using register payment wizard
    - If not matched: Creates payment directly
    """
    print("[VENDOR PAYMENT SYNC] Starting sync_vendor_payments process...")
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[VENDOR PAYMENT SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Payment", from_date=from_date, to_date=to_date)
    odoo.authenticate()
    
    vouchers = root.findall(".//VOUCHER")
    print(f"[VENDOR PAYMENT SYNC] Fetched {len(vouchers)} total vouchers from Tally")
    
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
        
        print(f"[VENDOR PAYMENT SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering
    payment_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "payment":
                payment_vouchers.append(v)

        print(f"[VENDOR PAYMENT SYNC] After voucher type filtering: {len(payment_vouchers)} Payment vouchers")
        vouchers = payment_vouchers
    
    created, updated = 0, 0

    for v in vouchers:
        try:
            vt = (_txt(v, "VOUCHERTYPENAME") or "").strip().lower()
            if vt != "payment":
                print(f"[VENDOR PAYMENT SYNC] Skipping non-payment voucher type: {vt}")
                continue

            guid = _txt(v, "GUID")
            master_id = _txt(v, "MASTERID")
            vno = _txt(v, "VOUCHERNUMBER")
            date_iso = _parse_date(_txt(v, "DATE"))
            
            # ── Collect ALL particulars (negative amounts) and the bank account (positive) ──
            ledger_entries = list(v.findall(".//ALLLEDGERENTRIES.LIST")) or list(v.findall(".//LEDGERENTRIES.LIST"))
            
            account_ledger = None
            particulars_list: List[Dict[str, Any]] = []  # Each: {ledger_name, amount}
            
            for le in ledger_entries:
                lname = _txt(le, "LEDGERNAME")
                amount_text = _txt(le, "AMOUNT")
                if not lname:
                    continue
                try:
                    amt = _parse_amount(amount_text) if amount_text else 0
                    if amt > 0:
                        account_ledger = lname.strip()
                        print(f"[VENDOR PAYMENT SYNC] Identified Account (positive amount): '{account_ledger}' (Amount: {amt})")
                    elif amt < 0:
                        particulars_list.append({
                            "ledger_name": lname.strip(),
                            "amount": abs(amt),
                        })
                        print(f"[VENDOR PAYMENT SYNC] Identified Particular (negative amount): '{lname.strip()}' (Amount: {amt})")
                except Exception as e:
                    print(f"[VENDOR PAYMENT SYNC] Warning: Could not parse amount for ledger '{lname}': {e}")
                    continue

            # Fallback: if zero particulars found, use PARTYNAME
            if not particulars_list:
                fallback_partner = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
                if fallback_partner:
                    print(f"[VENDOR PAYMENT SYNC] Using PARTYNAME as fallback particular: '{fallback_partner}'")
                    # Try to compute amount from total
                    total_amt = 0.0
                    for le in ledger_entries:
                        lname = _txt(le, "LEDGERNAME")
                        amt = _parse_amount(_txt(le, "AMOUNT"))
                        if account_ledger and lname and lname.strip().lower() == account_ledger.strip().lower():
                            continue
                        if amt != 0:
                            total_amt += abs(amt)
                    particulars_list.append({"ledger_name": fallback_partner.strip(), "amount": total_amt or 0.0})

            total_voucher_amount = sum(p["amount"] for p in particulars_list)

            print(f"\n[VENDOR PAYMENT SYNC] Processing payment voucher {vno}")
            print(f"[VENDOR PAYMENT SYNC] GUID: {guid}, Account Ledger: {account_ledger}, Date: {date_iso}")
            print(f"[VENDOR PAYMENT SYNC] Total particulars: {len(particulars_list)}, Total amount: {total_voucher_amount}")

            if total_voucher_amount <= 0:
                print(f"[VENDOR PAYMENT SYNC] SKIPPING - Zero amount")
                store.dead_letter("vendor_payment", guid or vno, "Zero amount")
                continue

            # ── Determine journal ──
            journal_id = _resolve_journal_from_account(odoo, store, account_ledger, ["bank", "cash"], odoo_company_id)
            if not journal_id:
                print(f"[VENDOR PAYMENT SYNC] ERROR - No journal found")
                store.dead_letter("vendor_payment", guid or vno, "No journal found")
                continue

            try:
                journal_details = odoo.read("account.journal", [journal_id], ["name", "code", "type"]) or [{}]
                if journal_details:
                    j_name = journal_details[0].get("name", "Unknown")
                    j_code = journal_details[0].get("code", "Unknown")
                    j_type = journal_details[0].get("type", "Unknown")
                    print(f"[VENDOR PAYMENT SYNC] + Resolved Journal: '{j_name}' (Code: {j_code}, Type: {j_type}, ID: {journal_id})")
            except Exception as e:
                print(f"[VENDOR PAYMENT SYNC] Warning: Could not verify journal details: {e}")

            # ── For each particular, resolve partner, get bill allocations, classify as matched/unmatched ──
            matched_particulars: List[Dict[str, Any]] = []   # Each: {particular, partner_id, partner_name, bill_ids, amount}
            unmatched_particulars: List[Dict[str, Any]] = []  # Each: {particular, partner_id, partner_name, amount}

            for particular in particulars_list:
                p_name = particular["ledger_name"]
                p_amount = particular["amount"]

                # Resolve partner for THIS particular
                p_partner_id = _resolve_partner_id_no_create(odoo, p_name)
                if not p_partner_id:
                    # Fallback: try account ledger name as partner
                    if account_ledger:
                        p_partner_id = _resolve_partner_id_no_create(odoo, account_ledger)
                    if not p_partner_id:
                        # Last resort: create the partner
                        p_partner_id = _resolve_partner_id(odoo, p_name)
                    if not p_partner_id:
                        print(f"[VENDOR PAYMENT SYNC] WARNING - Could not resolve partner for '{p_name}', adding to unmatched")
                        unmatched_particulars.append({
                            "particular": particular,
                            "partner_id": None,
                            "partner_name": p_name,
                            "amount": p_amount,
                        })
                        continue

                # Get bill allocations for THIS particular's ledger name
                p_allocations = _get_vendor_bill_allocations(v, p_name)
                print(f"[VENDOR PAYMENT SYNC] Particular '{p_name}': {len(p_allocations)} bill allocations, amount={p_amount}")

                # Match bills for this particular
                p_matched_bill_ids: List[int] = []
                for alloc in p_allocations:
                    agst_ref = alloc.get("ref")
                    alloc_amount = float(alloc.get("amount") or 0.0)
                    if not agst_ref or alloc_amount <= 0:
                        continue

                    print(f"[VENDOR PAYMENT SYNC]   Processing allocation: Agst Ref='{agst_ref}', amount={alloc_amount}")

                    bill_ids = []
                    try:
                        bill_ids = odoo.search("account.move", [
                            ["move_type", "=", "in_invoice"],
                            ["x_studio_tally_purchase_no", "=", agst_ref],
                            ["partner_id", "=", p_partner_id],
                        ], limit=1)

                        if not bill_ids:
                            bill_ids = odoo.search("account.move", [
                                ["move_type", "=", "in_invoice"],
                                ["x_studio_tally_purchase_no", "=", agst_ref]
                            ], limit=1)

                        if bill_ids:
                            bill_id = bill_ids[0]
                            print(f"[VENDOR PAYMENT SYNC]   Found bill ID: {bill_id} for Agst Ref '{agst_ref}'")

                            bill_data = odoo.read("account.move", [bill_id], ["name", "state", "partner_id", "amount_residual", "amount_total"]) or [{}]
                            bill_partner_id = bill_data[0].get("partner_id")
                            if isinstance(bill_partner_id, list):
                                bill_partner_id = bill_partner_id[0]

                            if bill_partner_id != p_partner_id:
                                print(f"[VENDOR PAYMENT SYNC]   WARNING - Bill {bill_id} belongs to different partner")
                            else:
                                bill_state = bill_data[0].get("state")
                                bill_residual = bill_data[0].get("amount_residual", 0)

                                if bill_state != "posted":
                                    try:
                                        bill_date_check = odoo.read("account.move", [bill_id], ["invoice_date"]) or [{}]
                                        current_invoice_date = bill_date_check[0].get("invoice_date") if bill_date_check else None
                                        if not current_invoice_date:
                                            fallback_date = date_iso or datetime.now().date().isoformat()
                                            odoo.write("account.move", [bill_id], {"invoice_date": fallback_date})
                                        odoo.execute_kw("account.move", "action_post", [[bill_id]])
                                        print(f"[VENDOR PAYMENT SYNC]   Bill {bill_id} posted successfully")
                                    except Exception as e:
                                        print(f"[VENDOR PAYMENT SYNC]   FAILED - Could not post bill {bill_id}: {e}")
                                        continue

                                if bill_residual <= 0:
                                    print(f"[VENDOR PAYMENT SYNC]   WARNING - Bill {bill_id} already fully paid")
                                else:
                                    p_matched_bill_ids.append(bill_id)
                                    print(f"[VENDOR PAYMENT SYNC]   Bill {bill_id} validated and added to matched bills")
                        else:
                            print(f"[VENDOR PAYMENT SYNC]   No vendor bill found for Agst Ref '{agst_ref}'")
                    except Exception as e:
                        print(f"[VENDOR PAYMENT SYNC]   Error during bill matching for '{agst_ref}': {e}")

                if p_matched_bill_ids:
                    matched_particulars.append({
                        "particular": particular,
                        "partner_id": p_partner_id,
                        "partner_name": p_name,
                        "bill_ids": p_matched_bill_ids,
                        "amount": p_amount,
                    })
                    print(f"[VENDOR PAYMENT SYNC] + Particular '{p_name}' MATCHED with {len(p_matched_bill_ids)} bills, amount={p_amount}")
                else:
                    unmatched_particulars.append({
                        "particular": particular,
                        "partner_id": p_partner_id,
                        "partner_name": p_name,
                        "amount": p_amount,
                    })
                    print(f"[VENDOR PAYMENT SYNC] ✗ Particular '{p_name}' UNMATCHED, amount={p_amount}")

            # ── Summary ──
            print(f"[VENDOR PAYMENT SYNC] === Summary for voucher {vno} ===")
            print(f"[VENDOR PAYMENT SYNC]   Matched particulars: {len(matched_particulars)}")
            print(f"[VENDOR PAYMENT SYNC]   Unmatched particulars: {len(unmatched_particulars)}")

            # ══════════════════════════════════════════════════════════════════
            # PASS 1: Create SEPARATE payments for each MATCHED particular
            # ══════════════════════════════════════════════════════════════════
            for mp in matched_particulars:
                mp_name = mp["partner_name"]
                mp_partner_id = mp["partner_id"]
                mp_amount = mp["amount"]
                mp_bill_ids = mp["bill_ids"]

                try:
                    print(f"[VENDOR PAYMENT SYNC] Creating separate payment for MATCHED particular '{mp_name}', amount={mp_amount}, bills={mp_bill_ids}")

                    wizard_vals = {
                        "payment_date": date_iso,
                        "journal_id": journal_id,
                        "amount": mp_amount,
                    }

                    wizard_id = odoo.execute_kw(
                        "account.payment.register",
                        "create",
                        [wizard_vals],
                        {"context": {"active_model": "account.move", "active_ids": mp_bill_ids}})

                    print(f"[VENDOR PAYMENT SYNC]   Wizard created ID: {wizard_id}, executing action_create_payments...")

                    result = odoo.execute_kw(
                        "account.payment.register",
                        "action_create_payments",
                        [[wizard_id]],
                        {}
                    )

                    print(f"[VENDOR PAYMENT SYNC]   Payment creation result: {result}")
                    created += 1
                    print(f"[VENDOR PAYMENT SYNC]   *** SUCCESS - Registered payment for '{mp_name}': {len(mp_bill_ids)} bills, amount={mp_amount} ***")

                    # Try to find the created payment ID
                    payment_id = None
                    if isinstance(result, dict):
                        if result.get("res_id"):
                            payment_id = result["res_id"]
                        elif result.get("domain"):
                            # Extract from domain like [['id', 'in', [2222, 2223]]]
                            for domain_item in result.get("domain", []):
                                if isinstance(domain_item, list) and len(domain_item) == 3 and domain_item[0] == "id" and domain_item[1] == "in":
                                    pay_ids_from_domain = domain_item[2]
                                    if pay_ids_from_domain:
                                        payment_id = pay_ids_from_domain[0]
                                    break

                    if not payment_id:
                        recent_payments = odoo.search("account.payment", [
                            ["partner_id", "=", mp_partner_id],
                            ["payment_type", "=", "outbound"],
                            ["amount", "=", mp_amount]
                        ], limit=1)
                        if recent_payments:
                            payment_id = recent_payments[0]

                    if payment_id:
                        if vno:
                            try:
                                odoo.write("account.payment", [payment_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        print(f"[VENDOR PAYMENT SYNC]   Payment ID: {payment_id}")

                    key = guid or vno or master_id
                    if key and payment_id:
                        try:
                            store.upsert("vendor_payment", f"{key}_matched_{mp_name}", "account.payment", payment_id,
                                        tally_master_id=master_id, tally_record_id=vno)
                        except Exception as e:
                            print(f"[VENDOR PAYMENT SYNC]   Failed to store mapping: {e}")

                except Exception as e:
                    print(f"[VENDOR PAYMENT SYNC]   FAILED - Could not create payment for matched particular '{mp_name}': {e}")
                    import traceback
                    traceback.print_exc()

            # ══════════════════════════════════════════════════════════════════
            # PASS 2: Create ONE combined payment for ALL UNMATCHED particulars
            # ══════════════════════════════════════════════════════════════════
            if unmatched_particulars:
                total_unmatched = sum(up["amount"] for up in unmatched_particulars)
                unmatched_names = [up["partner_name"] for up in unmatched_particulars]
                print(f"[VENDOR PAYMENT SYNC] Creating ONE combined payment for {len(unmatched_particulars)} unmatched particulars, total={total_unmatched}")
                print(f"[VENDOR PAYMENT SYNC]   Particulars: {unmatched_names}")

                # Use the first unmatched particular's partner, or the first available partner
                combined_partner_id = None
                combined_partner_name = None
                for up in unmatched_particulars:
                    if up.get("partner_id"):
                        combined_partner_id = up["partner_id"]
                        combined_partner_name = up["partner_name"]
                        break

                if not combined_partner_id:
                    # Fallback: use first particular name or PARTYNAME
                    fallback_name = unmatched_particulars[0]["partner_name"]
                    combined_partner_id = _resolve_partner_id(odoo, fallback_name)
                    combined_partner_name = fallback_name

                if not combined_partner_id:
                    print(f"[VENDOR PAYMENT SYNC] WARNING - Could not resolve any partner for combined payment, skipping")
                    store.dead_letter("vendor_payment", guid or vno, f"No partner for unmatched particulars: {unmatched_names}")
                else:
                    try:
                        method_line_id = _find_payment_method_line(odoo, journal_id, "outbound")

                        base_vals: Dict[str, Any] = {
                            "payment_type": "outbound",
                            "partner_type": "supplier",
                            "partner_id": combined_partner_id,
                            "amount": total_unmatched,
                            "date": date_iso,
                            "journal_id": journal_id,
                        }
                        if method_line_id:
                            base_vals["payment_method_line_id"] = method_line_id
                        if odoo_company_id:
                            base_vals["company_id"] = int(odoo_company_id)

                        pay_id = odoo.create("account.payment", base_vals, company_id=odoo_company_id if odoo_company_id else None)
                        if vno:
                            try:
                                odoo.write("account.payment", [pay_id], {"x_studio_tally_receipt_no": vno})
                            except Exception:
                                pass
                        created += 1
                        print(f"[VENDOR PAYMENT SYNC] Created combined payment {pay_id} for {len(unmatched_particulars)} unmatched, total={total_unmatched}")

                        # Auto-post the payment
                        try:
                            odoo.execute_kw("account.payment", "action_post", [[pay_id]], {})
                            print(f"[VENDOR PAYMENT SYNC] Posted combined payment {pay_id}")
                        except Exception as e:
                            print(f"[VENDOR PAYMENT SYNC] Warning: Could not post payment {pay_id}: {e}")

                        # Update journal entry with ONLY unmatched particular line items
                        # Exclude matched particulars that were already paid separately
                        matched_names = [mp["partner_name"] for mp in matched_particulars]
                        try:
                            _update_payment_journal_entry_with_particulars(
                                odoo=odoo,
                                store=store,
                                payment_id=pay_id,
                                voucher_node=v,
                                account_ledger=account_ledger,
                                payment_type="outbound",
                                odoo_company_id=odoo_company_id,
                                exclude_ledger_names=matched_names
                            )
                        except Exception as e:
                            print(f"[VENDOR PAYMENT SYNC] Warning: Could not update journal entry: {e}")

                        # Store mapping
                        key = guid or vno or master_id
                        if key and pay_id:
                            try:
                                store.upsert("vendor_payment", f"{key}_unmatched", "account.payment", pay_id,
                                           tally_master_id=master_id, tally_record_id=vno)
                                print(f"[VENDOR PAYMENT SYNC] Mapping stored for combined payment {pay_id}")
                            except Exception as e:
                                print(f"[VENDOR PAYMENT SYNC] Failed to store mapping: {e}")

                    except Exception as e:
                        print(f"[VENDOR PAYMENT SYNC] FAILED - Could not create combined payment: {e}")
                        import traceback
                        traceback.print_exc()
                        store.dead_letter("vendor_payment", guid or vno, f"Failed to create combined payment: {e}")

            # If no particulars at all (shouldn't happen), log it
            if not matched_particulars and not unmatched_particulars:
                print(f"[VENDOR PAYMENT SYNC] WARNING - No particulars found in voucher {vno}")
                store.dead_letter("vendor_payment", guid or vno, "No particulars found")

        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            print(f"[VENDOR PAYMENT SYNC] ERROR processing voucher {gid}: {e}")
            import traceback
            traceback.print_exc()
            store.dead_letter("vendor_payment", gid, str(e))

    print(f"\n[VENDOR PAYMENT SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated


def sync_cash_receipts(tally: TallyClient, odoo: OdooClient, store: MappingStore) -> Tuple[int, int]:
    # Cash-specific receipts → inbound payment, prefer cash journal
    return _sync_payment_like(
        tally,
        odoo,
        store,
        voucher_type="Receipt",  # Tally may distinguish; if separate "Cash Receipt" exists, change here
        payment_type="inbound",
        partner_type="customer",
        prefer_journal_types=["cash", "bank"],
        entity="cash_receipt",
    )

def sync_cash_payments(tally: TallyClient, odoo: OdooClient, store: MappingStore) -> Tuple[int, int]:
    # Cash-specific payments → outbound payment, prefer cash journal
    return _sync_payment_like(
        tally,
        odoo,
        store,
        voucher_type="Cash Payment" if False else "Payment",  # adjust if separate voucher name used
        payment_type="outbound",
        partner_type="supplier",
        prefer_journal_types=["cash", "bank"],
        entity="cash_payment",
    )