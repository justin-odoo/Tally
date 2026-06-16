import xml.etree.ElementTree as ET
from typing import Tuple, Dict, Optional, List

from ..tally_client import TallyClient, sanitize_tally_xml
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore


def _get_text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _recursively_get_or_create_location(
    odoo: OdooClient,
    location_name: str,
    tally_hierarchy: Dict[str, Dict[str, str]],
    odoo_id_cache: Dict[str, int],
    store: MappingStore,
    warehouse_location_id: int,
    odoo_company_id: Optional[int] = None,
) -> Tuple[Optional[int], bool]:
    """
    Recursively ensures a location and its parents exist in Odoo.
    Returns the Odoo ID of the location and a boolean indicating if it was newly created.
    
    Locations without a parent in Tally will be created under the warehouse location.
    Locations with a parent in Tally will be created under their parent, which itself
    will be under the warehouse location.
    """
    if not location_name:
        return None, False

    if location_name in odoo_id_cache:
        return odoo_id_cache[location_name], False

    location_data = tally_hierarchy.get(location_name)
    if not location_data:
        # This case should not happen if the hierarchy is built correctly
        return None, False

    parent_name = location_data.get("parent")
    parent_id: Optional[int] = None
    created = False

    if parent_name and parent_name.lower() != "primary":
        # Recursive call to ensure the parent exists first
        parent_id, p_created = _recursively_get_or_create_location(
            odoo, parent_name, tally_hierarchy, odoo_id_cache, store, warehouse_location_id, odoo_company_id
        )
        if p_created:
            # We don't double-count creations here; the main loop does it.
            pass
    else:
        # No parent in Tally (or parent is "Primary"), use warehouse location as parent
        parent_id = warehouse_location_id

    # Now, find or create the current location with its correct parent
    search_domain = [("name", "=", location_name)]
    if parent_id:
        search_domain.append(("location_id", "=", parent_id))
    else:
        search_domain.append(("location_id", "=", False))
    # Add company filter to ensure we only find locations in the target company
    if odoo_company_id:
        search_domain.append(("company_id", "=", int(odoo_company_id)))

    existing_ids = odoo.search("stock.location", search_domain, limit=1)

    if existing_ids:
        location_id = existing_ids[0]
    else:
        create_vals = {"name": location_name, "usage": "internal"}
        if parent_id:
            create_vals["location_id"] = parent_id
        # Set company_id only for new records
        if odoo_company_id:
            create_vals["company_id"] = int(odoo_company_id)
        location_id = odoo.create("stock.location", create_vals, company_id=odoo_company_id if odoo_company_id else None)
        created = True

    # Cache the Odoo ID against the Tally name
    odoo_id_cache[location_name] = location_id

    # Update the central mapping store
    guid = location_data.get("guid")
    key = guid or location_name
    if key and location_id:
        store.upsert(
            "location",
            key,
            "stock.location",
            location_id,
            tally_master_id=None,
            tally_record_id=key,
        )

    return location_id, created


def sync_locations(
    tally: TallyClient, odoo: OdooClient, store: MappingStore, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None
) -> Tuple[int, int]:
    """
    Fetches Godowns (locations) from Tally and syncs them as Stock Locations in Odoo.
    Handles parent-child relationships recursively to prevent duplicates.
    All locations are created under the warehouse location.
    """
    root = tally.fetch_godowns(company_name=tally_company)

    odoo.authenticate()
    
    # Get the warehouse location (WH/Stock) to use as root parent
    # Filter by company to ensure we get the correct warehouse
    search_domain = []
    if odoo_company_id:
        search_domain.append(["company_id", "=", int(odoo_company_id)])
    
    wh_ids = odoo.search("stock.warehouse", search_domain, limit=1)
    if not wh_ids:
        company_msg = f" for company ID {odoo_company_id}" if odoo_company_id else ""
        raise Exception(f"No warehouse found in Odoo{company_msg}. Please create a warehouse first.")
    
    wh_data = odoo.read("stock.warehouse", wh_ids, ["lot_stock_id"])
    warehouse_location_id = wh_data[0]["lot_stock_id"][0]
    
    print(f"[LOCATION SYNC] Using warehouse location ID: {warehouse_location_id} (company: {odoo_company_id or 'default'})")
    
    created_count, updated_count = 0, 0
    
    # Step 1: Build a map of the Tally hierarchy {name: {parent:..., guid:...}}
    tally_hierarchy: Dict[str, Dict[str, str]] = {}
    all_godown_nodes = root.findall(".//GODOWN")
    for node in all_godown_nodes:
        name = node.get("NAME", "").strip()
        if not name:
            continue
        parent = _get_text(node, "PARENT")
        guid = _get_text(node, "GUID")
        tally_hierarchy[name] = {"parent": parent, "guid": guid}

    # This cache will store Odoo IDs against Tally names, e.g., {"gudownA": 123}
    odoo_id_cache: Dict[str, int] = {}

    # Step 2: Iterate through all Tally locations and ensure they are created
    for name, data in tally_hierarchy.items():
        try:
            loc_id, was_created = _recursively_get_or_create_location(
                odoo, name, tally_hierarchy, odoo_id_cache, store, warehouse_location_id, odoo_company_id
            )
            if was_created:
                created_count += 1
            else:
                # If it wasn't created now, it either existed before or was created
                # as a dependency. We can count it as an update.
                updated_count += 1
        except Exception as e:
            guid = data.get("guid")
            store.dead_letter(
                "location", guid or name, f"Failed to sync location '{name}': {e}", ""
            )

    # The recursive function handles updates, so we adjust the counts.
    # Total items processed is the size of our hierarchy map.
    total_processed = len(tally_hierarchy)
    # Updated is total minus newly created.
    updated_count = total_processed - created_count

    return created_count, updated_count

