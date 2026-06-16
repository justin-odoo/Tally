import xml.etree.ElementTree as ET
from typing import Tuple, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from .accounts import _parse_groups_from_xml


def _get_text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _validate_pan(pan: str) -> bool:
    """Validates a PAN number."""
    if not pan:
        return False
    pan = pan.upper()
    if len(pan) != 10:
        return False
    if not pan[0:5].isalpha():
        return False
    if not pan[5:9].isdigit():
        return False
    if not pan[9].isalpha():
        return False
    return True


def _validate_gstin(gst: str) -> bool:
    """Validates a GSTIN number."""
    if not gst:
        return False
    gst = gst.upper()

    # 1) Must be 15 characters
    if len(gst) != 15:
        return False

    # 2) First 2 should be digits
    if not gst[0:2].isdigit():
        return False

    # 3) 3rd to 12th → PAN (10 characters)
    pan_part = gst[2:12]
    if not (pan_part[0:5].isalpha() and pan_part[5:9].isdigit() and pan_part[9].isalpha()):
        return False

    # 4) 13th should be digit
    if not gst[12].isdigit():
        return False

    # 5) 14th should be char
    if not gst[13].isalpha():
        return False

    # 6) 15th should be digit or char (alphanumeric)
    if not gst[14].isalnum():
        return False

    return True


def _is_debtor_or_creditor_in_hierarchy(group_name: str, group_hierarchy: dict[str, str], visited: set = None) -> bool:
    """
    Recursively check if group or any of its parents is Sundry Debtors or Sundry Creditors.
    Returns True if found, False otherwise.
    """
    if visited is None:
        visited = set()
    
    # Prevent infinite loops
    if group_name in visited or not group_name:
        return False
    
    visited.add(group_name)
    
    # Check if current group matches (case-insensitive)
    if group_name.lower() in ("sundry debtors", "sundry creditors"):
        return True
    
    # Check parent
    parent_group = group_hierarchy.get(group_name, "")
    if parent_group:
        return _is_debtor_or_creditor_in_hierarchy(parent_group, group_hierarchy, visited)
    
    return False



def _is_debtor_or_creditor_in_hierarchy(group_name: str, group_hierarchy: dict, visited: set = None) -> bool:
    """
    Recursively check if group or any of its parents is Sundry Debtors or Sundry Creditors.
    Returns True if found, False otherwise.
    """
    if visited is None:
        visited = set()

    # Prevent infinite loops
    if group_name in visited or not group_name:
        return False

    visited.add(group_name)

    # Check if current group matches (case-insensitive)
    if group_name.lower() in ("sundry debtors", "sundry creditors"):
        return True

    # Check parent
    parent_group = group_hierarchy.get(group_name, "")
    if parent_group:
        return _is_debtor_or_creditor_in_hierarchy(parent_group, group_hierarchy, visited)

    return False


def _prepare_lookup_context() -> Dict[str, Any]:


    """Initializes a cache for Odoo lookups."""


    return {"countries": {}, "states": {}}








def _ensure_country(odoo: OdooClient, ctx: Dict[str, Any], name: str) -> Optional[int]:


    label = (name or "").strip()


    if not label:


        return None


    cache = ctx["countries"]


    key = label.lower()


    if key in cache:


        return cache[key]


    ids = odoo.search("res.country", [["name", "=", label]], limit=1)


    if ids:


        cache[key] = ids[0]


        return ids[0]


    return None








def _ensure_state(odoo: OdooClient, ctx: Dict[str, Any], name: str, country_id: Optional[int]) -> Optional[int]:


    label = (name or "").strip()


    if not label:


        return None


    cache = ctx["states"]


    key = label.lower()


    if key in cache:


        return cache[key]


    domain = [["name", "=", label]]


    if country_id:


        domain.append(["country_id", "=", country_id])


    ids = odoo.search("res.country.state", domain, limit=1)


    if ids:


        cache[key] = ids[0]


        return ids[0]


    return None











def sync_partners(tally: TallyClient, odoo: OdooClient, store: MappingStore, config=None, tally_company: Optional[str] = None) -> Tuple[int, int]:
    """Syncs Ledgers from Tally to res.partner in Odoo."""
    root = tally.fetch_partners(company_name=tally_company)

    # Fetch group hierarchy for parent lookup
    print("[PARTNER SYNC] Fetching group hierarchy from Tally...")
    try:
        groups_xml = tally.fetch_groups(company_name=tally_company)
        group_hierarchy = _parse_groups_from_xml(groups_xml)
        print(f"[PARTNER SYNC] Loaded {len(group_hierarchy)} groups into hierarchy")
    except Exception as e:
        print(f"[PARTNER SYNC] Warning: Failed to fetch group hierarchy: {e}. Will use direct matching only.")
        group_hierarchy = {}

    odoo.authenticate()
    lookup_ctx = _prepare_lookup_context()

    # Detect Odoo version
    odoo_version = 19  # Default to 19
    if config and hasattr(config, 'odoo_version'):
        try:
            version_str = config.odoo_version
            odoo_version = int(version_str.split(".")[0])
            print(f"[PARTNER SYNC] Detected Odoo version: {odoo_version}")
        except Exception as e:
            print(f"[PARTNER SYNC] Failed to parse Odoo version: {e}, defaulting to 19")

    created, updated = 0, 0

    for led in root.findall(".//LEDGER"):
        name = ""
        try:
            parent_group = _get_text(led, "PARENT")

            
            # Check if parent group or any of its parents is Sundry Debtors/Creditors
            is_valid_partner = False
            if parent_group in ("Sundry Debtors", "Sundry Creditors"):
                # Direct match
                is_valid_partner = True
            elif group_hierarchy:
                # Check parent hierarchy
                is_valid_partner = _is_debtor_or_creditor_in_hierarchy(parent_group, group_hierarchy)
                if is_valid_partner:
                    print(f">> Partner ledger '{parent_group}' matched via parent hierarchy")
            
            if not is_valid_partner:
                print(f">> Skipping ledger with parent group: {parent_group} (not Sundry Debtors/Creditors or their children)")
                continue

            name = led.get("NAME") or _get_text(led, "LANGUAGENAME.LIST/NAME.LIST/NAME")
            if not name:
                print(">> Skipping ledger with no name")
                continue

            guid = _get_text(led, "GUID")
            master_id = _get_text(led, "MASTERID")

            # Address parsing
            addresses = [a.text.strip() for a in led.findall("ADDRESS.LIST/ADDRESS") if a is not None and a.text and a.text.strip()]
            street, street2, city = "", "", ""
            if addresses:
                if len(addresses) >= 3:
                    street = ", ".join(addresses[:-2])
                    street2 = addresses[-2]
                    city = addresses[-1]
                elif len(addresses) == 2:
                    street, city = addresses
                else:
                    street = addresses[0]

            country_name = _get_text(led, "COUNTRYNAME")
            state_name = _get_text(led, "LEDSTATENAME")
            country_id = _ensure_country(odoo, lookup_ctx, country_name)
            state_id = _ensure_state(odoo, lookup_ctx, state_name, country_id)

            gstin = _get_text(led, ".//LEDGSTREGDETAILS.LIST/GSTIN")
            print(f"Found GSTIN for partner {name}: '{gstin}'")
            if not _validate_gstin(gstin):
                gstin = None
            vat = gstin # Use the validated GSTIN for VAT

            pan_no = _get_text(led, "INCOMETAXNUMBER")
            phone = _get_text(led, "LEDGERPHONE")
            email = _get_text(led, "EMAIL")
            website = _get_text(led, "WEBSITE")

            vals = {
                "name": name,
                "street": street or None,
                "street2": street2 or None,
                "city": city or None,
                "zip": _get_text(led, "PINCODE") or None,
                "state_id": state_id,
                "country_id": country_id,
                "vat": vat or None,
                "phone": phone or None,
                "email": email or None,
                "website": website or None,
                "function": parent_group,
            }

            # PAN mapping - directly use l10n_in_pan char field
            if _validate_pan(pan_no):
                vals["l10n_in_pan"] = pan_no.upper()
                print(f"[PARTNER SYNC] Mapped PAN to l10n_in_pan: {pan_no.upper()}")

            # --- Attempt to extract a pricelist assigned to this partner in Tally ---
            # Try several possible element names/paths that might contain a pricelist/pricelevel
            price_name = ""
            for p in ("PRICELEVEL", "PRICELEVELNAME", "PRICELIST", ".//PRICELEVEL", ".//PRICELIST", "FULLPRICELIST.LIST/PRICELEVEL", "FULLPRICELIST/PRICELEVEL"):
                val = _get_text(led, p)
                if val:
                    price_name = val
                    break

            if price_name:
                try:
                    pl_ids = odoo.search("product.pricelist", [["name", "ilike", price_name]], limit=1)
                    if pl_ids:
                        pl_id = pl_ids[0]
                        vals["property_product_pricelist"] = pl_id
                    else:
                        print(f"!! Pricelist '{price_name}' not found in Odoo for partner {name}. Skipping assignment.")
                except Exception as e:
                    print(f"!! Pricelist mapping error for partner {name}: {e}")

            # OK Resolve partner via SQLite mapping
            mapping = store.resolve("partner", tally_guid=guid, tally_master_id=master_id)
            partner_id = None

            if mapping and mapping.get("odoo_model") == "res.partner":
                candidate = mapping.get("odoo_id")
                print(f"i Candidate Odoo ID from SQLite mapping: {candidate}")
                if candidate:
                    found = odoo.search("res.partner", [["id", "=", candidate]], limit=1)
                    print(f"?? Odoo search for ID {candidate}: {found}")
                    if found:
                        partner_id = candidate
                    else:
                        print(f"!! Odoo record ID {candidate} does not exist -> will create new partner")

            # OK Create or update partner
            if partner_id:
                print(f"OK Updating existing partner ID {partner_id}")
                odoo.write("res.partner", [partner_id], vals)
                updated += 1
            else:
                # Search by name in Odoo before creating
                existing_by_name = odoo.search("res.partner", [["name", "=", name]], limit=1)
                if existing_by_name:
                    partner_id = existing_by_name[0]
                    print(f"OK Found existing partner by name '{name}' (ID {partner_id}) -> updating")
                    odoo.write("res.partner", [partner_id], vals)
                    updated += 1
                else:
                    partner_id = odoo.create("res.partner", vals)
                    print(f"OK Created new partner ID {partner_id}")
                    created += 1

            # OK Update mapping store
            store.upsert(
                "partner",
                guid or master_id or name,
                "res.partner",
                partner_id,
                tally_master_id=master_id,
                tally_record_id=guid,
            )

        except Exception as e:
            print(f"XX Error syncing partner {name}: {e}")

    print(f"\n## Partner sync completed -> Created: {created}, Updated: {updated}")
    return created, updated
