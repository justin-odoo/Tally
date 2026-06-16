import re
import xml.etree.ElementTree as ET
from typing import Tuple, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig

# UQC to Category Mapping for Odoo 17/18
# Maps UQC codes to their respective category names
UQC_CATEGORY_MAPPING = {
    # Mass Units
    "GMS": "Mass", "KGS": "Mass", "MTS": "Mass", "TON": "Mass", "QTL": "Mass",
    
    # Length Units
    "CMS": "Length", "MTR": "Length", "KME": "Length", "YDS": "Length",
    
    # Area Units
    "SQF": "Area", "SQM": "Area", "SQY": "Area",
    
    # Volume Units
    "CBM": "Volume", "CCM": "Volume", "LTR": "Volume", "MLT": "Volume", 
    "KLR": "Volume", "UGS": "Volume",
    
    # Quantity Units (default for most UQC codes)
    "BAG": "Quantity", "BAL": "Quantity", "BDL": "Quantity", "BKL": "Quantity",
    "BOU": "Quantity", "BOX": "Quantity", "BTL": "Quantity", "BUN": "Quantity",
    "CAN": "Quantity", "CTN": "Quantity", "DOZ": "Quantity", "DRM": "Quantity",
    "GGK": "Quantity", "GRS": "Quantity", "GYD": "Quantity", "NOS": "Quantity",
    "OTH": "Quantity", "PAC": "Quantity", "PCS": "Quantity", "PRS": "Quantity",
    "ROL": "Quantity", "SET": "Quantity", "TBS": "Quantity", "TGM": "Quantity",
    "THD": "Quantity", "TUB": "Quantity", "UNT": "Quantity",
}

def _get_text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""

def _parse_number(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    cleaned = re.sub(r"[^\d.\-]", "", str(value))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None

def _derive_unit_from_rate(rate_text: Optional[str]) -> Optional[str]:
    if not rate_text or "/" not in rate_text:
        return None
    unit = rate_text.split("/", 1)[1]
    return re.sub(r"[^A-Za-z]", "", unit).strip() or None

def _prepare_lookup_context() -> Dict[str, Any]:
    return {"uoms": {}, "defaults": {}, "categories": {}}

def _get_default_uom_id(odoo: OdooClient, ctx: Dict[str, Any]) -> Optional[int]:
    if "uom" not in ctx["defaults"]:
        # Search for the "Unit(s)" UoM, which is typically the reference UoM
        ids = odoo.search("uom.uom", [["name", "ilike", "Unit(s)"]], limit=1)
        ctx["defaults"]["uom"] = ids[0] if ids else None
    return ctx["defaults"]["uom"]

def _get_or_create_category(odoo: OdooClient, ctx: Dict[str, Any], category_name: str) -> Optional[int]:
    """
    Get existing or create new UOM category for Odoo 17/18.
    Returns the category ID or None if creation fails.
    """
    # Check cache first
    if category_name in ctx["categories"]:
        return ctx["categories"][category_name]
    
    # Search for existing category
    try:
        cat_ids = odoo.search("uom.category", [["name", "=", category_name]], limit=1)
        if cat_ids:
            ctx["categories"][category_name] = cat_ids[0]
            print(f"   📁 Found existing category: {category_name} (ID: {cat_ids[0]})")
            return cat_ids[0]
        
        # Create new category
        cat_id = odoo.create("uom.category", {"name": category_name})
        ctx["categories"][category_name] = cat_id
        print(f"   ➕ Created category: {category_name} (ID: {cat_id})")
        return cat_id
    except Exception as e:
        print(f"   ❌ Error creating/finding category '{category_name}': {e}")
        return None

def _ensure_uom(odoo: OdooClient, ctx: Dict[str, Any], tally_uom_name: str, uqc_code: Optional[str] = None, odoo_version: int = 19) -> Tuple[Optional[int], bool]:
    """
    Ensures a UoM exists in Odoo, creating it if necessary.
    It prioritizes the exact Tally UoM name.
    If uqc_code is provided, it will be set in the l10n_in_code field for Indian GST compliance.
    For Odoo 17/18, also sets the category_id based on UQC code.
    Returns a tuple: (odoo_uom_id, was_created)
    """
    tally_uom_name = (tally_uom_name or "").strip()
    if not tally_uom_name:
        return _get_default_uom_id(odoo, ctx), False

    cache = ctx["uoms"]
    uqc_code = (uqc_code or "").strip() if uqc_code else None
    
    # 1. Check cache for the exact name
    if tally_uom_name.lower() in cache:
        uom_id = cache[tally_uom_name.lower()]
        # Update l10n_in_code if UQC is provided and UOM exists
        if uqc_code:
            try:
                odoo.write("uom.uom", [uom_id], {"l10n_in_code": uqc_code})
                print(f"   🔄 Updated l10n_in_code='{uqc_code}' for existing UoM: {tally_uom_name} (ID: {uom_id})")
            except Exception as e:
                print(f"   ⚠️ Could not update l10n_in_code for {tally_uom_name}: {e}")
        return uom_id, False

    # 2. Search for the exact name in Odoo
    ids = odoo.search("uom.uom", [["name", "=", tally_uom_name]], limit=1)
    if ids:
        uom_id = ids[0]
        cache[tally_uom_name.lower()] = uom_id
        # Update l10n_in_code if UQC is provided
        if uqc_code:
            try:
                odoo.write("uom.uom", [uom_id], {"l10n_in_code": uqc_code})
                print(f"   🔄 Updated l10n_in_code='{uqc_code}' for existing UoM: {tally_uom_name} (ID: {uom_id})")
            except Exception as e:
                print(f"   ⚠️ Could not update l10n_in_code for {tally_uom_name}: {e}")
        return uom_id, False

    # 3. Create a new UoM with the exact Tally name and UQC code
    default_uom = _get_default_uom_id(odoo, ctx)
    rounding = 0.01
    if default_uom:
        data = odoo.read("uom.uom", [default_uom], ["rounding"])
        if data:
            rounding = data[0].get("rounding") or rounding
    
    # Prepare UoM creation data
    uom_data = {"name": tally_uom_name, "rounding": rounding, "active": True}
    
    # Add l10n_in_code if UQC is provided
    if uqc_code:
        uom_data["l10n_in_code"] = uqc_code
    
    # For Odoo 17/18, add category_id (required field)
    if odoo_version in (17, 18):
        # Determine category from UQC code
        category_name = "Quantity"  # Default category
        if uqc_code:
            # Extract just the UQC code part (e.g., "UNT-UNITS" -> "UNT")
            uqc_prefix = uqc_code.split("-")[0] if "-" in uqc_code else uqc_code
            category_name = UQC_CATEGORY_MAPPING.get(uqc_prefix, "Quantity")
        
        # Get or create the category
        category_id = _get_or_create_category(odoo, ctx, category_name)
        if category_id:
            uom_data["category_id"] = category_id
            
            # Check if this category already has a reference unit
            # Each category can only have ONE reference unit (uom_type='reference')
            # All other units must be 'bigger' or 'smaller'
            try:
                existing_ref = odoo.search("uom.uom", [
                    ["category_id", "=", category_id],
                    ["uom_type", "=", "reference"]
                ], limit=1)
                
                if existing_ref:
                    # Category already has a reference unit, make this one 'bigger'
                    uom_data["uom_type"] = "bigger"
                    uom_data["factor"] = 1.0  # Same as reference for now
                    uom_data["rounding"] = 0.01
                    print(f"   ℹ️ Category '{category_name}' already has reference unit, creating as 'bigger' type")
                else:
                    # This will be the reference unit for the category
                    uom_data["uom_type"] = "reference"
                    uom_data["factor"] = 1.0
                    print(f"   ℹ️ Creating as reference unit for category '{category_name}'")
            except Exception as e:
                print(f"   ⚠️ Could not check for reference unit: {e}, defaulting to 'bigger'")
                uom_data["uom_type"] = "bigger"
                uom_data["factor"] = 1.0
        else:
            print(f"   ⚠️ Could not get/create category '{category_name}' for UoM {tally_uom_name}")
            # For Odoo 17/18, category is required, so we can't create the UOM without it
            return None, False
        
    uom_id = odoo.create("uom.uom", uom_data)
    cache[tally_uom_name.lower()] = uom_id
    return uom_id, True

def sync_units_of_measure(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, tally_company: Optional[str] = None) -> Tuple[int, int]:
    """
    Fetches all Units of Measure directly from Tally and syncs them to Odoo.
    Also fetches the UQC (Unit Quantity Code) from Tally and maps it to l10n_in_code field for Indian GST compliance.
    For Odoo 17/18, also creates and assigns UOM categories based on UQC codes.
    """
    odoo.authenticate()
    ctx = _prepare_lookup_context()
    created_count, updated_count = 0, 0
    
    # Detect Odoo version for category support (required in Odoo 17/18)
    odoo_version = 19  # Default to 19 (no category required)
    try:
        version_info = odoo.fetch_version()
        version_str = version_info.get("server_version", "") or version_info.get("version", "")
        if version_str:
            # Parse version string (e.g., "18.0" -> 18)
            odoo_version = int(version_str.split(".")[0])
            print(f"[UOM SYNC] Detected Odoo version: {odoo_version}")
    except Exception as e:
        print(f"[UOM SYNC] Could not fetch Odoo version, defaulting to 19: {e}")

    # Fetch all defined Units of Measure directly from Tally (including REPORTINGUQCDETAILS.LIST)
    root = tally.fetch_units(company_name=tally_company)
    
    # Ensure all collected Tally UoMs exist in Odoo
    for uom_node in root.findall(".//UNIT"):
        uom_name = uom_node.get("NAME", "").strip()
        if not uom_name:
            continue
        
        # Extract UQC code from Tally (REPORTINGUQCDETAILS.LIST field)
        # The UQC is stored in REPORTINGUQCNAME within the list
        uqc_code = None
        
        # Try to find REPORTINGUQCDETAILS.LIST
        uqc_details_list = uom_node.find("REPORTINGUQCDETAILS.LIST")
        if uqc_details_list is not None:
            # Look for REPORTINGUQCNAME child element (not REPORTINGUQC)
            uqc_element = uqc_details_list.find("REPORTINGUQCNAME")
            if uqc_element is not None and uqc_element.text:
                uqc_code = uqc_element.text.strip() or None
        
        # Debug logging
        print(f"[DEBUG] UoM: {uom_name}, UQC: {uqc_code}")
        
        if uqc_code:
            print(f"   📋 Found UQC code '{uqc_code}' for UoM: {uom_name}")

        try:
            uom_id, was_created = _ensure_uom(odoo, ctx, uom_name, uqc_code, odoo_version)
            if uom_id:
                if was_created:
                    created_count += 1
                    uqc_info = f" with UQC '{uqc_code}'" if uqc_code else ""
                    print(f"   ➕ Created UoM: {uom_name} (ID: {uom_id}){uqc_info}")
                else:
                    updated_count += 1
                    uqc_info = f" (UQC: {uqc_code})" if uqc_code else ""
                    print(f"   ✅ Ensured existing UoM: {uom_name} (ID: {uom_id}){uqc_info}")
        except Exception as exc:
            store.dead_letter("uom", uom_name, str(exc), f"Error ensuring UoM {uom_name}")
            print(f"   ❌ Error syncing UoM {uom_name}: {exc}")

    return created_count, updated_count
