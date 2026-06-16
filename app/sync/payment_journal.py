import xml.etree.ElementTree as ET
from typing import Tuple, Optional, Dict, Any
import logging # Added import

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore

log = logging.getLogger(__name__) # Added logger instance

def _get_text(node: ET.Element, path: str) -> str:
    """Safely extracts text from an XML node."""
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _generate_journal_code(name: str) -> str:
    """Generates a short code for the journal from its name, ensuring better uniqueness."""
    # Clean the name by removing common separators and converting to uppercase
    cleaned_name = name.replace(" ", "").replace("/", "").replace("&", "").upper()
    
    # Take the first 5 characters as the code
    return cleaned_name[:5]


def sync_payment_journals(tally: TallyClient, odoo: OdooClient, store: MappingStore, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Fetches bank and cash ledgers from Tally and syncs them as Account Journals in Odoo.
    """
    log.info(f"Starting payment journal sync for company: {odoo_company_id or 'default'}") # New log
    try:
        log.info("Fetching payment journals from Tally...") # New log
        root = tally.fetch_payment_journals(company_name=tally_company)
        log.info("Successfully fetched payment journals from Tally. Authenticating Odoo...") # New log
        odoo.authenticate()
        log.info("Odoo authenticated. Processing ledgers...") # New log
        created, updated = 0, 0

        # These are the Tally groups we want to turn into journals
        target_groups = {"Cash-in-Hand", "Bank Accounts", "Bank OCC A/c", "Bank OD A/c"}

        for ledger in root.findall(".//LEDGER"):
            parent_group = _get_text(ledger, "PARENT")
            if parent_group not in target_groups:
                log.info(f"Skipping ledger '{_get_text(ledger, 'NAME')}' because its parent '{parent_group}' is not a target payment journal group.")
                continue

            name = ledger.get("NAME", "").strip()
            if not name:
                log.info(f"Skipping ledger with no name: {ET.tostring(ledger, encoding='unicode')}") # Changed to log.info
                continue
            log.info(f"Processing Tally ledger: '{name}' (Parent: '{parent_group}')")

            guid = _get_text(ledger, "GUID")
            master_id = _get_text(ledger, "MASTERID")
            
            # Determine journal type
            journal_type = "cash" if parent_group == "Cash-in-Hand" else "bank"

            # Prepare values for Odoo
            vals = {
                "name": name,
                "type": journal_type,
                "code": _generate_journal_code(name),
            }
            # Set company_id only for new records
            if odoo_company_id:
                vals["company_id"] = int(odoo_company_id)


            try:
                journal_id: Optional[int] = None
                
                # Make mapping key company-specific
                base_mapping_key = guid or master_id or name
                mapping_key = f"{base_mapping_key}_company_{odoo_company_id}" if odoo_company_id else base_mapping_key
                
                mapping = store.resolve("journal", tally_guid=mapping_key)

                if mapping and mapping.get("odoo_model") == "account.journal":
                    candidate_id = mapping.get("odoo_id")
                    if candidate_id and odoo.search("account.journal", [["id", "=", candidate_id]], limit=1):
                        journal_id = candidate_id
                
                if not journal_id:
                    # If not found by mapping, search by name in the target company
                    search_domain = [["name", "=", name]]
                    if odoo_company_id:
                        search_domain.append(["company_id", "=", int(odoo_company_id)])
                    existing_ids = odoo.search("account.journal", search_domain, limit=1)
                    if existing_ids:
                        journal_id = existing_ids[0]

                if journal_id:
                    odoo.write("account.journal", [journal_id], vals)
                    updated += 1
                    log.info(f"~~ Updated journal '{name}' (Odoo ID {journal_id}) for company {odoo_company_id or 'default'}") # Changed to log.info
                else:
                    journal_id = odoo.create("account.journal", vals, company_id=odoo_company_id if odoo_company_id else None)
                    created += 1
                    log.info(f"++ Created new journal '{name}' (Odoo ID {journal_id}) for company {odoo_company_id or 'default'}") # Changed to log.info

                # Update mapping store with company-specific key
                if mapping_key and journal_id:
                    store.upsert(
                        "journal",
                        mapping_key,
                        "account.journal",
                        journal_id,
                        tally_master_id=master_id,
                        tally_record_id=guid,
                    )

            except Exception as e:
                log.error(f"XX Error processing journal '{name}': {e}", exc_info=True) # Changed to log.error
                store.dead_letter("journal", guid or name, str(e), ET.tostring(ledger, encoding="unicode"))

        log.info(f"Finished processing ledgers. Created: {created}, Updated: {updated}.") # New log
        log.info(f"## Payment Journal sync completed -> Created: {created}, Updated: {updated}") # Changed to log.info
        return created, updated
    except Exception as e:
        log.error(f"Error during payment journal sync: {e}", exc_info=True) # Added exc_info=True
        raise # Re-raise to propagate to FastAPI endpoint
