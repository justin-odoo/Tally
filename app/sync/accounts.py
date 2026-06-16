import xml.etree.ElementTree as ET
import re
from typing import Optional
from ..tally_client import TallyClient
from ..odoo_client import OdooClient

def _parse_accounts_from_xml(xml_root: ET.Element) -> list[dict]:
    accounts = []
    ledgers = xml_root.findall(".//LEDGER")
    print(f"Found {len(ledgers)} ledgers in the Tally response.")
    for i, ledger in enumerate(ledgers):
        name = ledger.get("NAME")
        if not name:
            name_node = ledger.find(".//LANGUAGENAME.LIST/NAME.LIST/NAME")
            if name_node is not None and name_node.text:
                name = name_node.text.strip()
        
        parent_node = ledger.find("PARENT")
        parent = parent_node.text.strip() if parent_node is not None and parent_node.text else ""
        print(f"  Ledger {i+1}: Name='{name}', Parent='{parent}'")
        if name and name != 'None':
            accounts.append({"name": name, "parent": parent})
    return accounts

def _parse_groups_from_xml(xml_root: ET.Element) -> dict[str, str]:
    """
    Parse groups from XML and return a dictionary mapping group name to parent name.
    """
    group_hierarchy = {}
    groups = xml_root.findall(".//GROUP")
    print(f"Found {len(groups)} groups in the Tally response.")
    for group in groups:
        name = group.get("NAME")
        if not name:
            name_node = group.find(".//LANGUAGENAME.LIST/NAME.LIST/NAME")
            if name_node is not None and name_node.text:
                name = name_node.text.strip()
        
        parent_node = group.find("PARENT")
        parent = parent_node.text.strip() if parent_node is not None and parent_node.text else ""
        
        if name and name != 'None':
            group_hierarchy[name] = parent
            print(f"  Group: '{name}' -> Parent: '{parent}'")
    
    return group_hierarchy

def _find_account_type_in_hierarchy(group_name: str, group_hierarchy: dict[str, str], group_to_type_map: dict[str, str], visited: set = None) -> tuple[Optional[str], Optional[str]]:
    """
    Recursively search for account type in group hierarchy.
    Returns (account_type, matched_group_name) or (None, None) if not found.
    """
    if visited is None:
        visited = set()
    
    # Prevent infinite loops in case of circular references
    if group_name in visited or not group_name:
        return None, None
    
    visited.add(group_name)
    
    # Check if current group matches (case-insensitive)
    for key, value in group_to_type_map.items():
        if key.lower() == group_name.lower():
            return value, group_name
    
    # If not found, check parent
    parent_group = group_hierarchy.get(group_name, "")
    if parent_group:
        return _find_account_type_in_hierarchy(parent_group, group_hierarchy, group_to_type_map, visited)
    
    return None, None

def _get_tally_accounts(tally: TallyClient, company_name: Optional[str] = None) -> list[dict]:
    """
    Fetch all ledgers from Tally.
    """
    response_xml = tally.fetch_accounts(company_name=company_name)
    print("Tally XML response for accounts:")
    print(ET.tostring(response_xml, encoding='unicode'))
    return _parse_accounts_from_xml(response_xml)

def _get_tally_groups(tally: TallyClient, company_name: Optional[str] = None) -> dict[str, str]:
    """
    Fetch all groups from Tally and return group hierarchy.
    """
    response_xml = tally.fetch_groups(company_name=company_name)
    print("Tally XML response for groups:")
    print(ET.tostring(response_xml, encoding='unicode'))
    return _parse_groups_from_xml(response_xml)

def sync_accounts(tally: TallyClient, odoo: OdooClient, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None):

    """

    Synchronize Tally Ledgers to Odoo Accounts.

    """

    # Fetch group hierarchy first
    group_hierarchy = _get_tally_groups(tally, company_name=tally_company)
    
    tally_accounts = _get_tally_accounts(tally, company_name=tally_company)

    created_count = 0

    updated_count = 0



    # --- Tally Group to Odoo Account Type Mapping ---

    # This is a critical part of the implementation. You will need to expand this

    # mapping based on your Tally configuration.

    group_to_type_map = {
        'Primary': 'equity',
        'Capital Account': 'equity',
        'Reserves & Surplus': 'equity',
        'Current Liabilities': 'liability_current',
        'Loans (Liability)': 'liability_non_current',
        'Fixed Assets': 'asset_fixed',
        'Investments': 'asset_non_current',
        'Current Assets': 'asset_current',
        'Miscellaneous Expenses (Asset)': 'asset_prepayments',
        'Misc. Expenses (ASSET)': 'asset_prepayments',
        'Branch / Divisions': 'asset_current',
        'Sales Accounts': 'income',
        'Purchase Accounts': 'expense',
        'Direct Income': 'income_other',
        'Direct Incomes': 'income_other',
        'Indirect Income': 'income_other',
        'Indirect Incomes': 'income_other',
        'Direct Expenses': 'expense_direct_cost',
        'Indirect Expenses': 'expense',
        'Bank Accounts': 'asset_cash',
        'Bank OD A/c': 'liability_current',
        'Cash-in-Hand': 'asset_cash',
        'Deposits (Asset)': 'asset_current',
        'Loans & Advances (Asset)': 'asset_receivable',
        'Stock-in-Hand': 'asset_current',
        'Sundry Debtors': 'asset_receivable',
        'Sundry Creditors': 'liability_payable',
        'Duties & Taxes': 'liability_current',
        'Provisions': 'liability_current',
        'Secured Loans': 'liability_non_current',
        'Unsecured Loans': 'liability_non_current',
        'Suspense Account': 'off_balance',
        'Suspense A/c': 'off_balance',
    }

    for account in tally_accounts:
        tally_group = account.get('parent')
        account_name = account.get('name')
        print(f"Processing Tally account: '{account_name}' with group: '{tally_group}'")

        if not tally_group and account_name == 'Profit & Loss A/c':
            tally_group = 'Capital Account'
            print(f"Info: Assigning group '{tally_group}' to account '{account_name}'")

        odoo_type_name = None
        matched_group = None
        if tally_group:
            # Try to find account type in group hierarchy
            odoo_type_name, matched_group = _find_account_type_in_hierarchy(tally_group, group_hierarchy, group_to_type_map)

        if not odoo_type_name:
            print(f"Warning: No Odoo account type mapping found for Tally group '{tally_group}' or its parents. Skipping account '{account_name}'.")
            continue
        
        if matched_group and matched_group.lower() != tally_group.lower():
            print(f"Info: Account '{account_name}' mapped using parent group '{matched_group}' (original group: '{tally_group}')")

        account_vals = {
            'name': account_name,
            'code': re.sub(r'[^a-zA-Z0-9.]', '', account_name).upper(), # Generate a code
            'account_type': odoo_type_name,
            'reconcile': odoo_type_name in ['asset_receivable', 'liability_payable'], # Enable reconciliation for certain types
        }

        # Check if account already exists in the target company - use company context
        if odoo_company_id:
            existing_account = odoo.execute_kw_with_company(
                'account.account', 'search_read', [[('code', '=', account_vals['code'])]], {'fields': ['id']}, company_id=odoo_company_id
            )
        else:
            existing_account = odoo.search_read('account.account', [('code', '=', account_vals['code'])], ['id'])
        
        if existing_account:
            print(f"Updating account: {account_vals['name']}")
            odoo.write('account.account', existing_account[0]['id'], account_vals)
            updated_count += 1
        else:
            print(f"Creating account: {account_vals['name']}")
            # Don't set company_id in vals - account.account doesn't have this field
            # Company context is set via execute_kw_with_company in the create call
            odoo.create('account.account', account_vals, company_id=odoo_company_id if odoo_company_id else None)
            created_count += 1

    print("Chart of Accounts synchronization complete.")
    return created_count, updated_count