import xml.etree.ElementTree as ET
from typing import Tuple, Dict, Optional, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore

def _get_text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""

def _get_or_create_category(odoo: OdooClient, category_name: str, parent_id: Optional[int] = None, cache: Dict[str, int] = None) -> Tuple[int, bool]:
    """
    Get or create a product category in Odoo.
    Uses a cache to avoid repeated database lookups.
    Returns a tuple: (category_id, was_created).
    """
    if cache is None:
        cache = {}
    
    cache_key = f"{parent_id}-{category_name}"
    if cache_key in cache:
        return cache[cache_key], False

    search_domain = [("name", "=", category_name)]
    if parent_id:
        search_domain.append(("parent_id", "=", parent_id))
    else:
        # Handle cases where we are looking for a root category
        search_domain.append(("parent_id", "=", False))

    existing_ids = odoo.search("product.category", search_domain, limit=1)
    
    if existing_ids:
        category_id = existing_ids[0]
        created = False
    else:
        create_vals = {"name": category_name}
        if parent_id:
            create_vals["parent_id"] = parent_id
        category_id = odoo.create("product.category", create_vals)
        created = True
    
    cache[cache_key] = category_id
    return category_id, created

def sync_categories(tally: TallyClient, odoo: OdooClient, store: MappingStore, tally_company: Optional[str] = None) -> Tuple[int, int]:
    """
    Fetches Stock Categories from Tally and syncs them as Product Categories in Odoo.
    If no Stock Categories exist in Tally, falls back to syncing Stock Groups instead.
    Handles parent-child relationships.
    """
    odoo.authenticate()
    
    # First, try to fetch Stock Categories
    print("[CATEGORY SYNC] Fetching Stock Categories from Tally...")
    root = tally.fetch_stock_categories(company_name=tally_company)
    all_categories = root.findall(".//STOCKCATEGORY")
    
    # Debug: Show all category names
    print(f"[CATEGORY SYNC] DEBUG - All categories from Tally: {[cat.get('NAME', '').strip() for cat in all_categories]}")
    
    # Filter out "Primary" category and empty names - these are default/invalid Tally categories
    categories = [
        cat for cat in all_categories 
        if cat.get("NAME", "").strip() and cat.get("NAME", "").strip().lower() != "primary"
    ]
    
    print(f"[CATEGORY SYNC] DEBUG - After filtering 'Primary' and empty names: {[cat.get('NAME', '').strip() for cat in categories]}")
    
    use_stock_groups = False
    
    if len(categories) > 0:
        print(f"[CATEGORY SYNC] Found {len(categories)} Stock Categories in Tally (excluding Primary), syncing as Product Categories...")
        items_to_process = categories
        item_tag = "STOCKCATEGORY"
    else:
        print("[CATEGORY SYNC] No Stock Categories found in Tally (excluding Primary and empty names), falling back to Stock Groups...")
        root = tally.fetch_stock_groups(company_name=tally_company)
        all_groups = root.findall(".//STOCKGROUP")
        # Also filter out "Primary" and empty names from stock groups
        groups = [
            grp for grp in all_groups 
            if grp.get("NAME", "").strip() and grp.get("NAME", "").strip().lower() != "primary"
        ]
        print(f"[CATEGORY SYNC] Found {len(groups)} Stock Groups in Tally (excluding Primary and empty names), syncing as Product Categories...")
        items_to_process = groups
        item_tag = "STOCKGROUP"
        use_stock_groups = True
    
    created_count = 0
    updated_count = 0
    
    category_cache: Dict[str, int] = {}
    # A set to track which categories (by their unique cache key) have been accounted for.
    counted_keys = set()

    for item_node in items_to_process:
        item_name = item_node.get("NAME", "").strip()
        if not item_name:
            continue

        parent_name = _get_text(item_node, "PARENT")
        
        parent_id = None
        if parent_name and parent_name.lower() != "primary":
            # Get or create the parent category first.
            p_id, p_created = _get_or_create_category(odoo, parent_name, cache=category_cache)
            parent_id = p_id
            
            # Count the parent if it hasn't been counted yet.
            parent_key = f"None-{parent_name}" # Assuming parents are resolved as root for counting
            if parent_key not in counted_keys:
                if p_created:
                    created_count += 1
                    print(f"[CATEGORY SYNC] Created parent category: {parent_name}")
                else:
                    updated_count += 1
                counted_keys.add(parent_key)

        # Now, get or create the main category with its parent.
        cat_key = f"{parent_id}-{item_name}"
        if cat_key not in counted_keys:
            cat_id, cat_created = _get_or_create_category(odoo, item_name, parent_id=parent_id, cache=category_cache)
            if cat_created:
                created_count += 1
                source = "Stock Group" if use_stock_groups else "Stock Category"
                print(f"[CATEGORY SYNC] Created category: {item_name} (from {source})")
            else:
                updated_count += 1
            counted_keys.add(cat_key)

    source_type = "Stock Groups" if use_stock_groups else "Stock Categories"
    print(f"[CATEGORY SYNC] Finished syncing {source_type}. Created: {created_count}, Updated: {updated_count}")
    return created_count, updated_count
