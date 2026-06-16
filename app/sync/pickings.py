import re
from typing import Tuple, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format


def _txt(node, path: str) -> str:
    f = node.find(path)
    return (f.text or "").strip() if f is not None else ""


def _parse_qty(val: str) -> float:
    if not val:
        return 0.0
    try:
        return float(str(val).split()[0])
    except Exception:
        return 0.0


def _resolve_variant_id(odoo: OdooClient, prod_name: str) -> Optional[int]:
    product_ids = odoo.search("product.product", [["name", "=", prod_name]], limit=1)
    if not product_ids:
        product_ids = odoo.search("product.product", [["name", "ilike", prod_name]], limit=1)
    if product_ids:
        return product_ids[0]
    # fallback: create template if missing
    tmpl_ids = odoo.search("product.template", [["name", "=", prod_name]], limit=1)
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "ilike", prod_name]], limit=1)
    if not tmpl_ids:
        try:
            tmpl_id = odoo.create("product.template", {"name": prod_name, "detailed_type": "product"})
            tmpl_ids = [tmpl_id]
        except Exception:
            return None
    data = odoo.read("product.template", tmpl_ids, ["product_variant_id"]) or []
    if not data:
        return None
    v = data[0].get("product_variant_id")
    if isinstance(v, (list, tuple)) and v:
        return v[0]
    if isinstance(v, int):
        return v
    return None


def _get_picking_type(odoo: OdooClient, code: str, odoo_company_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    # Search for picking type within the target company context
    search_domain = [["code", "=", code]]
    if odoo_company_id:
        # Use company context to find picking type in the target company
        pt_ids = odoo.execute_kw_with_company(
            "stock.picking.type", "search", [search_domain], 
            {"limit": 1}, 
            company_id=odoo_company_id
        )
    else:
        pt_ids = odoo.search("stock.picking.type", search_domain, limit=1)
    
    if not pt_ids:
        return None
    
    # Read the picking type data with company context
    if odoo_company_id:
        data = odoo.execute_kw_with_company(
            "stock.picking.type",
            "read",
            [pt_ids, ["default_location_src_id", "default_location_dest_id", "warehouse_id"]],
            {},
            company_id=odoo_company_id
        )
    else:
        data = odoo.read(
            "stock.picking.type",
            pt_ids,
            ["default_location_src_id", "default_location_dest_id", "warehouse_id"],
        )
    return data[0] if data else None


def _build_move_line(
    odoo: OdooClient, 
    variant_id: int, 
    qty: float, 
    src_id: int, 
    dest_id: int,
    store: Optional[MappingStore] = None,
    godown_name: Optional[str] = None,
    update_destination: bool = False,
    odoo_version: int = 19,
    odoo_company_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    Build a stock move line dictionary.
    If godown_name is provided and a mapping exists:
    - If update_destination=False (delivery): use mapped location as SOURCE
    - If update_destination=True (receipt): use mapped location as DESTINATION
    Otherwise, fall back to the default src_id/dest_id.
    """
    prod = odoo.read("product.product", [variant_id], ["uom_id", "display_name"]) or [{}]
    uom_id = None
    product_name = prod[0].get("display_name", "Product") if prod else "Product"
    u = prod[0].get("uom_id")
    if isinstance(u, (list, tuple)) and u:
        uom_id = u[0]
    elif isinstance(u, int):
        uom_id = u
    
    # Map Tally godown to Odoo location if available
    actual_src_id = src_id
    actual_dest_id = dest_id
    
    if godown_name and store:
        # First, try to resolve from mapping store
        mapping = store.resolve("location", tally_record_ids=[godown_name])
        mapped_location_id = None
        
        if mapping and mapping.get("odoo_id"):
            mapped_location_id = mapping["odoo_id"]
            print(f"[LOCATION MAPPING] Mapped Tally godown '{godown_name}' to Odoo location ID {mapped_location_id} (from mapping store)")
        else:
            # Fallback: search Odoo directly by location name with company context
            print(f"[LOCATION MAPPING] No mapping found for godown '{godown_name}', searching Odoo directly...")
            try:
                # Search for location by exact name first, using company context if available
                search_domain = [["name", "=", godown_name]]
                if odoo_company_id:
                    loc_ids = odoo.execute_kw_with_company(
                        "stock.location", "search", [search_domain], 
                        {"limit": 1}, 
                        company_id=odoo_company_id
                    )
                else:
                    loc_ids = odoo.search("stock.location", search_domain, limit=1)
                
                if not loc_ids:
                    # Try case-insensitive search with company context
                    search_domain = [["name", "ilike", godown_name]]
                    if odoo_company_id:
                        loc_ids = odoo.execute_kw_with_company(
                            "stock.location", "search", [search_domain], 
                            {"limit": 1}, 
                            company_id=odoo_company_id
                        )
                    else:
                        loc_ids = odoo.search("stock.location", search_domain, limit=1)
                
                if loc_ids:
                    mapped_location_id = loc_ids[0]
                    # Read the complete location path for logging
                    loc_data = odoo.read("stock.location", [mapped_location_id], ["complete_name"]) or [{}]
                    complete_name = loc_data[0].get("complete_name", "Unknown") if loc_data else "Unknown"
                    print(f"[LOCATION MAPPING] Found Odoo location '{complete_name}' (ID: {mapped_location_id}) for godown '{godown_name}'")
                else:
                    print(f"[LOCATION MAPPING] No Odoo location found for godown '{godown_name}', using default locations")
            except Exception as e:
                print(f"[LOCATION MAPPING] Error searching for location '{godown_name}': {e}, using default locations")
        
        # Apply the mapped location to either source or destination
        if mapped_location_id:
            if update_destination:
                actual_dest_id = mapped_location_id
                print(f"[LOCATION MAPPING] Using godown as DESTINATION location (Reciept Note)")
            else:
                actual_src_id = mapped_location_id
                print(f"[LOCATION MAPPING] Using godown as SOURCE location (delivery)")
    
    # Build stock.move dictionary
    # Note: 'name' field is required in Odoo 17/18 but not in Odoo 19
    move_dict = {
        "product_id": variant_id,
        # In stock.move the UoM field is often named 'product_uom' (Many2one to uom.uom)
        "product_uom": uom_id,
        "product_uom_qty": qty,
        "location_id": actual_src_id,
        "location_dest_id": actual_dest_id,
    }
    
    # Only include 'name' field for Odoo 17/18 (required), not for Odoo 19
    if odoo_version in (17, 18):
        move_dict["name"] = product_name
    print(f"[LOCATION MAPPING] Created move with location_id={actual_src_id}, location_dest_id={actual_dest_id}")
    return move_dict


def _sync_pickings(tally: TallyClient, odoo: OdooClient, store: MappingStore, voucher_type: str, code: str, entity: str, config: Optional[AppConfig] = None) -> Tuple[int, int]:
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    
    root = tally.fetch_vouchers(voucher_type, from_date=from_date, to_date=to_date)
    odoo.authenticate()
    created, updated = 0, 0
    
    # Detect Odoo version for stock.move field compatibility
    odoo_version = 19  # Default to 19
    try:
        version_info = odoo.fetch_version()
        version_str = version_info.get("server_version", "") or version_info.get("version", "")
        if version_str:
            # Parse version string (e.g., "18.0" -> 18)
            odoo_version = int(version_str.split(".")[0])
            print(f"[PICKING SYNC] Detected Odoo version: {odoo_version}")
    except Exception as e:
        print(f"[PICKING SYNC] Could not fetch Odoo version, defaulting to 19: {e}")

    pt = _get_picking_type(odoo, code)
    if not pt:
        store.dead_letter(entity, "-", f"No picking type for code {code}")
        return (0, 0)
    src = pt.get("default_location_src_id"); dest = pt.get("default_location_dest_id")
    src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
    dest_id = dest[0] if isinstance(dest, (list, tuple)) and dest else (dest if isinstance(dest, int) else None)
    if not (src_id and dest_id):
        store.dead_letter(entity, "-", f"Picking type {code} has no default locations")
        return (0, 0)

    for v in root.findall(".//VOUCHER"):
        try:
            vt = (_txt(v, "VOUCHERTYPENAME") or "").lower()
            if vt != voucher_type.lower():
                continue
            guid = _txt(v, "GUID"); master_id = _txt(v, "MASTERID"); vno = _txt(v, "VOUCHERNUMBER")
            partner_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")

            partner_id = None
            if partner_name:
                found = odoo.search("res.partner", [["name", "=", partner_name]], limit=1)
                if not found:
                    found = odoo.search("res.partner", [["name", "ilike", partner_name]], limit=1)
                partner_id = found[0] if found else None

            # Build move lines
            moves = []
            for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                prod_name = _txt(e, "STOCKITEMNAME")
                qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY"))
                if not prod_name or qty == 0:
                    continue
                variant_id = _resolve_variant_id(odoo, prod_name)
                if not variant_id:
                    continue
                moves.append(_build_move_line(odoo, variant_id, qty, src_id, dest_id, odoo_version=odoo_version))

            if not moves:
                gid = guid or vno or master_id
                store.dead_letter(entity, gid, "No valid lines")
                continue

            base_vals = {
                "picking_type_id": pt.get("id") if pt.get("id") else None,
                "partner_id": partner_id,
                "origin": vno or None,
                # Odoo 19: use 'move_ids' (m2o stock.move)
                "move_ids": [(0, 0, mv) for mv in moves],
            }

            mapping = store.resolve(entity, tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            picking_id = mapping.get("odoo_id") if mapping else None
            exists = odoo.search("stock.picking", [["id", "=", picking_id]], limit=1) if picking_id else None

            if exists:
                # Avoid changing picking_type_id on existing pickings (Odoo forbids changing operation type)
                update_vals = {k: v for k, v in base_vals.items() if k not in ("move_ids", "picking_type_id")}
                if update_vals:
                    odoo.write("stock.picking", [picking_id], update_vals)
                # Replace move lines if possible; wrap in try/except to capture permission/state errors
                try:
                    odoo.write("stock.picking", [picking_id], {"move_ids": [(5, 0, 0)] + base_vals["move_ids"]})
                except Exception as me:
                    # record but continue; changing moves may be forbidden depending on picking state
                    store.dead_letter(entity, picking_id or vno or guid, f"Failed to write moves: {me}")
                updated += 1
            else:
                picking_id = odoo.create("stock.picking", base_vals)
                created += 1

            key = guid or vno or master_id
            if key and picking_id:
                store.upsert(entity, key, "stock.picking", picking_id, tally_master_id=master_id, tally_record_id=vno)
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
            store.dead_letter(entity, gid, str(e))
    return created, updated


def sync_delivery_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Custom sync for Delivery Notes with the following logic:
    - Read Delivery Note Reference number from Tally (REFERENCE)
    - If a Sale Order exists in Odoo with x_studio_tally_order_no (or client_order_ref) matching this reference, skip
    - If no match, create a delivery (stock.picking) of type 'outgoing'
    - Store the delivery reference number in x_studio_delivery_ref_no on the picking
    """
    print("[DELIVERY SYNC] Fetching 'Delivery Note' vouchers from Tally…")
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[DELIVERY SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    root = tally.fetch_vouchers("Delivery Note", from_date=from_date, to_date=to_date)
    odoo.authenticate()
    
    vouchers = root.findall(".//VOUCHER")
    print(f"[DELIVERY SYNC] Fetched {len(vouchers)} total vouchers from Tally")
    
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
        
        print(f"[DELIVERY SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    
    # Client-side voucher type filtering
    delivery_vouchers = []
    for v in vouchers:
        vt_raw = _txt(v, "VOUCHERTYPENAME")
        vt_lower = vt_raw.lower()
        if vt_lower == "delivery note":
            delivery_vouchers.append(v)
    
    print(f"[DELIVERY SYNC] After voucher type filtering: {len(delivery_vouchers)} Delivery Note vouchers")
    vouchers = delivery_vouchers
    
    created, updated = 0, 0
    
    # Detect Odoo version for stock.move field compatibility
    odoo_version = 19  # Default to 19
    try:
        version_info = odoo.fetch_version()
        version_str = version_info.get("server_version", "") or version_info.get("version", "")
        if version_str:
            # Parse version string (e.g., "18.0" -> 18)
            odoo_version = int(version_str.split(".")[0])
            print(f"[DELIVERY SYNC] Detected Odoo version: {odoo_version}")
    except Exception as e:
        print(f"[DELIVERY SYNC] Could not fetch Odoo version, defaulting to 19: {e}")

    # Resolve picking type and default locations
    pt = _get_picking_type(odoo, "outgoing", odoo_company_id)
    if not pt:
        print("[DELIVERY SYNC] ERROR: No picking type for code 'outgoing'")
        store.dead_letter("delivery", "-", "No picking type for code outgoing")
        return (0, 0)
    src = pt.get("default_location_src_id"); dest = pt.get("default_location_dest_id")
    src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
    dest_id = dest[0] if isinstance(dest, (list, tuple)) and dest else (dest if isinstance(dest, int) else None)
    if not (src_id and dest_id):
        print("[DELIVERY SYNC] ERROR: Picking type 'outgoing' has no default locations")
        store.dead_letter("delivery", "-", "Picking type outgoing has no default locations")
        return (0, 0)
    
    # Verify destination location belongs to correct company
    # For outgoing/delivery, destination is usually "Customers" location
    if odoo_company_id and dest_id:
        try:
            dest_loc_data = odoo.read("stock.location", [dest_id], ["company_id", "complete_name"]) or [{}]
            if dest_loc_data:
                dest_company = dest_loc_data[0].get("company_id")
                dest_name = dest_loc_data[0].get("complete_name", "Unknown")
                if isinstance(dest_company, (list, tuple)):
                    dest_company_id = dest_company[0] if dest_company else None
                else:
                    dest_company_id = dest_company
                
                print(f"[DELIVERY SYNC] Default destination location '{dest_name}' (ID: {dest_id}) belongs to company ID: {dest_company_id}")
                
                # If destination location belongs to wrong company, search for correct one
                if dest_company_id and dest_company_id != odoo_company_id:
                    print(f"[DELIVERY SYNC] WARNING: Destination location {dest_id} belongs to company {dest_company_id}, but we need company {odoo_company_id}")
                    # Search for "Customers" or "Partners" location in the correct company
                    search_domain = [["usage", "=", "customer"]]
                    correct_dest_ids = odoo.execute_kw_with_company(
                        "stock.location", "search", [search_domain],
                        {"limit": 1},
                        company_id=odoo_company_id
                    )
                    if correct_dest_ids:
                        dest_id = correct_dest_ids[0]
                        correct_dest_data = odoo.read("stock.location", [dest_id], ["complete_name"]) or [{}]
                        correct_dest_name = correct_dest_data[0].get("complete_name", "Unknown") if correct_dest_data else "Unknown"
                        print(f"[DELIVERY SYNC] Using correct destination location '{correct_dest_name}' (ID: {dest_id}) for company {odoo_company_id}")
                    else:
                        print(f"[DELIVERY SYNC] WARNING: Could not find customer location for company {odoo_company_id}, using default {dest_id}")
        except Exception as e:
            print(f"[DELIVERY SYNC] Error validating destination location company: {e}")


    total = 0
    for v in vouchers:
        try:
            total += 1
            guid = _txt(v, "GUID"); master_id = _txt(v, "MASTERID"); vno = _txt(v, "VOUCHERNUMBER")
            delivery_ref = _txt(v, "REFERENCE")
            partner_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            print(f"[DELIVERY SYNC] Processing voucher: VNo={vno} GUID={guid} Ref='{delivery_ref}' Partner='{partner_name}'")

            # If reference matches an existing Sale Order's Tally Order No, skip creating picking
            skip = False
            if delivery_ref:
                # Try matching against custom field first (case-insensitive)
                so_ids = odoo.search(
                    "sale.order",
                    ["|", ["x_studio_tally_order_no", "ilike", delivery_ref], ["client_order_ref", "ilike", delivery_ref]],
                    limit=1,
                )
                if so_ids:
                    skip = True
                print(f"[DELIVERY SYNC] Match check for ref '{delivery_ref}': so_ids={so_ids} -> skip={skip}")
            else:
                print("[DELIVERY SYNC] No REFERENCE provided in Tally voucher; will not skip on SO match.")

            if skip:
                # If reference matched an existing Sale Order, attempt to confirm that Sale Order
                try:
                    so_id = so_ids[0]
                    so_state = None
                    try:
                        so_read = odoo.read("sale.order", [so_id], ["state"]) or []
                        if so_read:
                            so_state = so_read[0].get("state")
                    except Exception:
                        pass
                    if so_state in ("sale", "done"):
                        print(f"[DELIVERY SYNC] Sale Order {so_id} already confirmed/state={so_state}")
                    else:
                        confirmed = False
                        for method in ("action_confirm", "action_confirm_order", "button_confirm"):
                            try:
                                odoo.execute_kw("sale.order", method, [[so_id]])
                                confirmed = True
                                print(f"[DELIVERY SYNC] Confirmed Sale Order {so_id} via {method}")
                                break
                            except Exception as e:
                                # try next method
                                print(f"[DELIVERY SYNC] sale.order.{method} failed for {so_id}: {e}")
                        if not confirmed:
                            print(f"[DELIVERY SYNC] Could not auto-confirm Sale Order {so_id}; manual confirmation may be required")
                    # Attach the delivery_ref to any pickings related to this sale order so the middleware
                    # knows the Tally reference and the UI shows it on the picking.
                    # Also update stock move locations based on Tally godown data before validating.
                    try:
                        so_rec = odoo.read("sale.order", [so_id], ["name"]) or []
                        so_name = so_rec[0].get("name") if so_rec else None
                        if so_name:
                            pick_cand = odoo.search("stock.picking", [["origin", "ilike", so_name]]) or []
                            for pid in pick_cand:
                                try:
                                    odoo.write("stock.picking", [pid], {"x_studio_delivery_ref_no": delivery_ref or None})
                                    print(f"[DELIVERY SYNC] Wrote x_studio_delivery_ref_no='{delivery_ref}' on picking {pid}")
                                    # add mapping so we don't recreate this picking for the voucher
                                    key = guid or vno or master_id
                                    if key:
                                        store.upsert("delivery", key, "stock.picking", pid, tally_master_id=master_id, tally_record_id=vno)
                                    
                                    # Update stock move locations based on Tally godown data
                                    # Extract godown information from the Tally voucher
                                    print(f"[DELIVERY SYNC] Updating stock move locations for picking {pid} based on Tally godown data")
                                    picking_data = odoo.read("stock.picking", [pid], ["move_ids"]) or []
                                    if picking_data and picking_data[0].get("move_ids"):
                                        move_ids = picking_data[0]["move_ids"]
                                        print(f"[DELIVERY SYNC] Found {len(move_ids)} stock moves in picking {pid}")
                                        
                                        # Build a map of product_id to godown_name from Tally voucher
                                        product_godown_map = {}
                                        for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                                            prod_name = _txt(e, "STOCKITEMNAME")
                                            godown_name = _txt(e, "GODOWNNAME")
                                            
                                            # Try BATCHALLOCATIONS if GODOWNNAME is empty
                                            if not godown_name:
                                                batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                                                if batch_nodes:
                                                    for batch in batch_nodes:
                                                        batch_godown = _txt(batch, "GODOWNNAME")
                                                        if batch_godown:
                                                            godown_name = batch_godown
                                                            print(f"[DELIVERY SYNC] Found godown '{godown_name}' in BATCHALLOCATIONS for SO-linked picking")
                                                            break
                                            
                                            if prod_name and godown_name:
                                                # Resolve product variant ID
                                                variant_id = _resolve_variant_id(odoo, prod_name)
                                                if variant_id:
                                                    product_godown_map[variant_id] = godown_name
                                                    print(f"[DELIVERY SYNC] Mapped product '{prod_name}' (ID: {variant_id}) to godown '{godown_name}'")
                                        
                                        # Update each stock move with the correct source location
                                        for move_id in move_ids:
                                            try:
                                                move_data = odoo.read("stock.move", [move_id], ["product_id", "location_id"]) or []
                                                if move_data:
                                                    product_id = move_data[0].get("product_id")
                                                    if isinstance(product_id, (list, tuple)):
                                                        product_id = product_id[0]
                                                    
                                                    if product_id in product_godown_map:
                                                        godown_name = product_godown_map[product_id]
                                                        # Map godown to Odoo location
                                                        new_location_id = None
                                                        
                                                        # Try mapping store first
                                                        mapping = store.resolve("location", tally_record_ids=[godown_name])
                                                        if mapping and mapping.get("odoo_id"):
                                                            new_location_id = mapping["odoo_id"]
                                                            print(f"[DELIVERY SYNC] Mapped godown '{godown_name}' to location ID {new_location_id} (from mapping store)")
                                                        else:
                                                            # Search Odoo directly
                                                            loc_ids = odoo.search("stock.location", [["name", "=", godown_name]], limit=1)
                                                            if not loc_ids:
                                                                loc_ids = odoo.search("stock.location", [["name", "ilike", godown_name]], limit=1)
                                                            if loc_ids:
                                                                new_location_id = loc_ids[0]
                                                                loc_data = odoo.read("stock.location", [new_location_id], ["complete_name"]) or [{}]
                                                                complete_name = loc_data[0].get("complete_name", "Unknown") if loc_data else "Unknown"
                                                                print(f"[DELIVERY SYNC] Found location '{complete_name}' (ID: {new_location_id}) for godown '{godown_name}'")
                                                        
                                                        if new_location_id:
                                                            # Update the stock move location
                                                            odoo.write("stock.move", [move_id], {"location_id": new_location_id})
                                                            print(f"[DELIVERY SYNC] Updated stock move {move_id} source location to {new_location_id}")
                                            except Exception as move_error:
                                                print(f"[DELIVERY SYNC] Error updating stock move {move_id}: {move_error}")
                                        
                                        # Note: We do NOT update the picking's location_id here
                                        # The picking will show the default warehouse location (WH/Stock)
                                        # while individual moves retain their detailed godown locations
                                        print(f"[DELIVERY SYNC] Keeping picking {pid} location_id as default warehouse location")
                                    
                                    # Check availability / reserve stock before validation
                                    try:
                                        odoo.execute_kw("stock.picking", "action_assign", [[pid]])
                                        print(f"[DELIVERY SYNC] Reserved stock for SO-linked picking {pid}")
                                    except Exception as assign_error:
                                        print(f"[DELIVERY SYNC] Could not reserve stock for picking {pid}: {assign_error}")
                                    
                                    # Auto-validate the picking (handle Odoo 19 wizard)
                                    validated = False
                                    try:
                                        # Call button_validate - in Odoo 19 this may return a wizard
                                        result = odoo.execute_kw("stock.picking", "button_validate", [[pid]])
                                        print(f"[DELIVERY SYNC] button_validate result for SO-linked picking {pid}: {result}")
                                        
                                        # Check if a wizard was returned
                                        if isinstance(result, dict) and result.get("res_model"):
                                            wizard_model = result.get("res_model")
                                            wizard_id = result.get("res_id")
                                            wizard_context = result.get("context", {})
                                            
                                            if wizard_model == "stock.immediate.transfer" and wizard_id:
                                                # Immediate transfer wizard
                                                print(f"[DELIVERY SYNC] Processing immediate transfer wizard {wizard_id} for picking {pid}")
                                                try:
                                                    odoo.execute_kw("stock.immediate.transfer", "process", [[wizard_id]])
                                                    print(f"[DELIVERY SYNC] Processed immediate transfer wizard for picking {pid}")
                                                except Exception as wizard_error:
                                                    print(f"[DELIVERY SYNC] Wizard processing failed for picking {pid}: {wizard_error}")
                                            
                                            elif wizard_model == "confirm.stock.sms":
                                                # SMS confirmation wizard - skip it, the picking should already be validated
                                                # The wizard is just for sending SMS notifications
                                                print(f"[DELIVERY SYNC] SMS wizard returned for picking {pid}, skipping SMS and checking validation status")
                                                # The picking should already be validated when the SMS wizard appears
                                            else:
                                                print(f"[DELIVERY SYNC] Unknown wizard model '{wizard_model}' returned for picking {pid}")
                                        
                                        # Check if the picking is actually validated by reading its state
                                        picking_state = odoo.read("stock.picking", [pid], ["state"]) or []
                                        if picking_state and picking_state[0].get("state") == "done":
                                            validated = True
                                            print(f"[DELIVERY SYNC] SO-linked picking {pid} is now in 'done' state")
                                        else:
                                            current_state = picking_state[0].get("state") if picking_state else "unknown"
                                            print(f"[DELIVERY SYNC] SO-linked picking {pid} is in state '{current_state}', not 'done'")
                                            
                                            # If not done and SMS wizard was shown, try to force validate
                                            if isinstance(result, dict) and result.get("res_model") == "confirm.stock.sms":
                                                print(f"[DELIVERY SYNC] Attempting to force validate picking {pid} by calling button_validate again")
                                                try:
                                                    # Sometimes we need to call button_validate twice when SMS wizard appears
                                                    odoo.execute_kw("stock.picking", "button_validate", [[pid]])
                                                    # Check state again
                                                    picking_state = odoo.read("stock.picking", [pid], ["state"]) or []
                                                    if picking_state and picking_state[0].get("state") == "done":
                                                        validated = True
                                                        print(f"[DELIVERY SYNC] SO-linked picking {pid} validated on second attempt")
                                                except Exception as retry_error:
                                                    print(f"[DELIVERY SYNC] Second validation attempt failed for picking {pid}: {retry_error}")
                                            
                                    except Exception as e:
                                        print(f"[DELIVERY SYNC] Validation of SO-linked picking {pid} failed: {e}")
                                    
                                    if not validated:
                                        print(f"[DELIVERY SYNC] Could not auto-validate SO-linked picking {pid}; manual validation may be required")
                                        store.dead_letter("delivery", pid, "SO-linked delivery failed to auto-validate; manual validation may be required")
                                except Exception as e:
                                    print(f"[DELIVERY SYNC] Failed to write delivery_ref on picking {pid}: {e}")
                        else:
                            print(f"[DELIVERY SYNC] Could not read sale.order name for {so_id}; skipping writing delivery_ref")
                    except Exception as e:
                        print(f"[DELIVERY SYNC] Error while attaching delivery_ref to pickings: {e}")
                except Exception as e:
                    print(f"[DELIVERY SYNC] Error while attempting to confirm matched Sale Order: {e}")
                # Do not create a new picking when DN reference matches an existing SO
                continue

            # Resolve partner if present (best-effort)
            partner_id = None
            if partner_name:
                found = odoo.search("res.partner", [["name", "=", partner_name]], limit=1)
                if not found:
                    found = odoo.search("res.partner", [["name", "ilike", partner_name]], limit=1)
                partner_id = found[0] if found else None
            print(f"[DELIVERY SYNC] Resolved partner_id={partner_id}")

            # Build stock moves from voucher lines
            moves = []
            for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                prod_name = _txt(e, "STOCKITEMNAME")
                qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY") or _txt(e, "BILLEDQTY"))
                # Use absolute quantity to avoid negative lines from Tally
                qty = abs(qty)
                # Extract godown (location) name from Tally
                godown_name = _txt(e, "GODOWNNAME")
                print(f"[DELIVERY SYNC] Extracted GODOWNNAME='{godown_name}' for product '{prod_name}'")
                
                # Try alternative godown fields
                if not godown_name:
                    # Check BATCHALLOCATIONS for godown info (used in products sync)
                    batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                    if batch_nodes:
                        for batch in batch_nodes:
                            batch_godown = _txt(batch, "GODOWNNAME")
                            if batch_godown:
                                godown_name = batch_godown
                                print(f"[DELIVERY SYNC] Found godown '{godown_name}' in BATCHALLOCATIONS")
                                break
                
                if not prod_name or qty == 0:
                    continue
                variant_id = _resolve_variant_id(odoo, prod_name)
                if not variant_id:
                    continue
                # Pass godown_name to enable location mapping
                moves.append(_build_move_line(odoo, variant_id, qty, src_id, dest_id, store, godown_name, odoo_version=odoo_version, odoo_company_id=odoo_company_id))
            print(f"[DELIVERY SYNC] Built {len(moves)} move line(s) for VNo={vno}")

            if not moves:
                key = guid or vno or master_id
                store.dead_letter("delivery", key, "No valid lines")
                print(f"[DELIVERY SYNC] No valid move lines; recorded dead letter for {key}")
                continue

            base_vals = {
                "picking_type_id": pt.get("id") if pt.get("id") else None,
                "partner_id": partner_id,
                "origin": vno or None,
                "x_studio_delivery_ref_no": delivery_ref or None,
                # Odoo 19: use 'move_ids' (m2o stock.move); 'move_ids_without_package' is invalid
                "move_ids": [(0, 0, mv) for mv in moves],
            }

            # Check mapping or existing picking by guid/master/voucher number to avoid duplicates
            mapping = store.resolve("delivery", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            picking_id = mapping.get("odoo_id") if mapping else None
            exists = odoo.search("stock.picking", [["id", "=", picking_id]], limit=1) if picking_id else None

            # Fallback: if no mapping found, search for existing picking by origin (voucher number) or reference
            if not exists and (vno or delivery_ref):
                search_domain = []
                if vno and delivery_ref:
                    # Search by both origin and reference
                    search_domain = [
                        "|",
                        ["origin", "=", vno],
                        ["x_studio_delivery_ref_no", "=", delivery_ref]
                    ]
                elif vno:
                    search_domain = [["origin", "=", vno]]
                elif delivery_ref:
                    search_domain = [["x_studio_delivery_ref_no", "=", delivery_ref]]
                
                if search_domain:
                    # Add picking type filter to ensure we only match delivery pickings
                    search_domain.append(["picking_type_id", "=", pt.get("id")])
                    
                    # Search with company context if available
                    if odoo_company_id:
                        existing_ids = odoo.execute_kw_with_company(
                            "stock.picking", "search", [search_domain],
                            {"limit": 1},
                            company_id=odoo_company_id
                        )
                    else:
                        existing_ids = odoo.search("stock.picking", search_domain, limit=1)
                    
                    if existing_ids:
                        picking_id = existing_ids[0]
                        exists = existing_ids
                        print(f"[DELIVERY SYNC] Found existing picking {picking_id} by origin/reference (no mapping), will update instead of creating")
                        # Update the mapping store for future syncs
                        key = guid or vno or master_id
                        if key:
                            store.upsert("delivery", key, "stock.picking", picking_id, tally_master_id=master_id, tally_record_id=vno)
                            print(f"[DELIVERY SYNC] Created mapping for existing picking {picking_id}")


            if exists:
                # Check if existing picking belongs to the correct company
                company_mismatch = False
                if odoo_company_id:
                    try:
                        existing_picking_data = odoo.read("stock.picking", [picking_id], ["company_id", "state"]) or [{}]
                        if existing_picking_data:
                            existing_company = existing_picking_data[0].get("company_id")
                            existing_state = existing_picking_data[0].get("state")
                            if isinstance(existing_company, (list, tuple)):
                                existing_company_id = existing_company[0] if existing_company else None
                            else:
                                existing_company_id = existing_company
                            
                            if existing_company_id and existing_company_id != odoo_company_id:
                                company_mismatch = True
                                print(f"[DELIVERY SYNC] WARNING: Existing picking {picking_id} belongs to company {existing_company_id}, but we need company {odoo_company_id}")
                                print(f"[DELIVERY SYNC] Cannot update picking across companies. Will create new picking instead.")
                                # Clear the exists flag so a new picking is created
                                exists = None
                                picking_id = None
                    except Exception as e:
                        print(f"[DELIVERY SYNC] Error checking existing picking company: {e}")
                
                if exists and not company_mismatch:
                    # Avoid changing picking_type_id (operation type) on existing pickings
                    update_vals = {k: v for k, v in base_vals.items() if k not in ("move_ids", "picking_type_id", "company_id")}
                    if update_vals:
                        odoo.write("stock.picking", [picking_id], update_vals)
                    try:
                        odoo.write("stock.picking", [picking_id], {"move_ids": [(5, 0, 0)] + base_vals["move_ids"]})
                    except Exception as me:
                        store.dead_letter("delivery", picking_id or vno or guid, f"Failed to write moves: {me}")
                    updated += 1
                    print(f"[DELIVERY SYNC] Updated existing picking ID={picking_id} for VNo={vno}")
            
            if not exists:
                # Set company_id only for new records
                if odoo_company_id:
                    base_vals["company_id"] = int(odoo_company_id)
                    print(f"[DELIVERY SYNC] Setting company_id to {odoo_company_id} for new delivery picking")
                picking_id = odoo.create("stock.picking", base_vals, company_id=odoo_company_id if odoo_company_id else None)
                created += 1
                print(f"[DELIVERY SYNC] Created picking ID={picking_id} for VNo={vno}")
                
                # Verify and update stock move locations after creation
                # Sometimes Odoo overrides the location_id with picking type defaults
                try:
                    picking_data = odoo.read("stock.picking", [picking_id], ["move_ids"]) or []
                    if picking_data and picking_data[0].get("move_ids"):
                        move_ids = picking_data[0]["move_ids"]
                        print(f"[DELIVERY SYNC] Verifying locations for {len(move_ids)} move(s) in picking {picking_id}")
                        
                        # Re-extract godown info and update moves
                        product_godown_map = {}
                        for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                            prod_name = _txt(e, "STOCKITEMNAME")
                            godown_name = _txt(e, "GODOWNNAME")
                            
                            # Try BATCHALLOCATIONS if GODOWNNAME is empty
                            if not godown_name:
                                batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                                if batch_nodes:
                                    for batch in batch_nodes:
                                        batch_godown = _txt(batch, "GODOWNNAME")
                                        if batch_godown:
                                            godown_name = batch_godown
                                            break
                            
                            if prod_name and godown_name:
                                variant_id = _resolve_variant_id(odoo, prod_name)
                                if variant_id:
                                    product_godown_map[variant_id] = godown_name
                        
                        # Update each move's location
                        for move_id in move_ids:
                            try:
                                move_data = odoo.read("stock.move", [move_id], ["product_id", "location_id"]) or []
                                if move_data:
                                    product_id = move_data[0].get("product_id")
                                    current_location = move_data[0].get("location_id")
                                    if isinstance(product_id, (list, tuple)):
                                        product_id = product_id[0]
                                    if isinstance(current_location, (list, tuple)):
                                        current_location_id = current_location[0]
                                    else:
                                        current_location_id = current_location
                                    
                                    print(f"[DELIVERY SYNC] Move {move_id} current location_id={current_location_id}")
                                    
                                    if product_id in product_godown_map:
                                        godown_name = product_godown_map[product_id]
                                        new_location_id = None
                                        
                                        # Map godown to location
                                        mapping = store.resolve("location", tally_record_ids=[godown_name])
                                        if mapping and mapping.get("odoo_id"):
                                            new_location_id = mapping["odoo_id"]
                                            print(f"[DELIVERY SYNC] Mapped godown '{godown_name}' to location ID {new_location_id} (from mapping store)")
                                        else:
                                            # Search with company context
                                            search_domain = [["name", "=", godown_name]]
                                            if odoo_company_id:
                                                loc_ids = odoo.execute_kw_with_company(
                                                    "stock.location", "search", [search_domain],
                                                    {"limit": 1},
                                                    company_id=odoo_company_id
                                                )
                                            else:
                                                loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                            
                                            if not loc_ids:
                                                # Try case-insensitive search with company context
                                                search_domain = [["name", "ilike", godown_name]]
                                                if odoo_company_id:
                                                    loc_ids = odoo.execute_kw_with_company(
                                                        "stock.location", "search", [search_domain],
                                                        {"limit": 1},
                                                        company_id=odoo_company_id
                                                    )
                                                else:
                                                    loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                            
                                            if loc_ids:
                                                new_location_id = loc_ids[0]
                                                loc_data = odoo.read("stock.location", [new_location_id], ["complete_name"]) or [{}]
                                                complete_name = loc_data[0].get("complete_name", "Unknown") if loc_data else "Unknown"
                                                print(f"[DELIVERY SYNC] Found location '{complete_name}' (ID: {new_location_id}) for godown '{godown_name}'")
                                        
                                        if new_location_id and new_location_id != current_location_id:
                                            odoo.write("stock.move", [move_id], {"location_id": new_location_id})
                                            print(f"[DELIVERY SYNC] Updated move {move_id} location from {current_location_id} to {new_location_id}")
                                        elif new_location_id == current_location_id:
                                            print(f"[DELIVERY SYNC] Move {move_id} already has correct location {new_location_id}")
                            except Exception as move_error:
                                print(f"[DELIVERY SYNC] Error updating move {move_id}: {move_error}")
                        
                        # Note: We do NOT update the picking's location_id here
                        # The picking will show the default warehouse location (WH/Stock)
                        # while individual moves retain their detailed godown locations
                        print(f"[DELIVERY SYNC] Keeping picking {picking_id} location_id as default warehouse location")
                except Exception as e:
                    print(f"[DELIVERY SYNC] Error verifying/updating move locations: {e}")

            # Auto-validate the delivery picking
            validated = False
            for method in ("button_validate", "action_validate"):
                try:
                    odoo.execute_kw("stock.picking", method, [[picking_id]])
                    validated = True
                    print(f"[DELIVERY SYNC] Validated delivery picking {picking_id} using {method}")
                    break
                except Exception as e:
                    print(f"[DELIVERY SYNC] Validation of delivery {picking_id} failed with {method}: {e}")
                    continue
            if not validated:
                print(f"[DELIVERY SYNC] Could not auto-validate delivery picking {picking_id}; manual validation may be required")
                store.dead_letter("delivery", picking_id, "Delivery created but failed to auto-validate; manual validation may be required")

            key = guid or vno or master_id
            if key and picking_id:
                store.upsert("delivery", key, "stock.picking", picking_id, tally_master_id=master_id, tally_record_id=vno)
                print(f"[DELIVERY SYNC] Mapping upserted for key={key} -> picking_id={picking_id}")
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER") or _txt(v, "MASTERID")
            store.dead_letter("delivery", gid, str(e))
            print(f"[DELIVERY SYNC] ERROR processing voucher {gid}: {e}")
    print(f"[DELIVERY SYNC] Completed. Vouchers considered: {total}, Created: {created}, Updated: {updated}")
    return created, updated


def sync_receipt_notes(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Custom sync for Receipt Notes (incoming pickings).
    Behavior:
    - Read Receipt Note Reference number from Tally (REFERENCE)
    - If a Purchase Order exists in Odoo with x_studio_tally_order_no (or partner_ref) matching this reference, skip
    - If no match, create an incoming stock.picking and store reference in x_studio_receipt_ref_no
    """
    print("[RECEIPT SYNC] Fetching 'Receipt Note' vouchers from Tally…")
    # Get date range from config if available and convert to Tally format
    from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
    to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
    if from_date or to_date:
        print(f"[RECEIPT NOTE SYNC] Filtering vouchers by date range: {from_date} to {to_date}")
    
    # Fetch only Receipt Note vouchers
    root = tally.fetch_vouchers("Receipt Note", from_date=from_date, to_date=to_date)
    vouchers = root.findall('.//VOUCHER') if root is not None else []
    print(f"[RECEIPT NOTE SYNC] Fetched {len(vouchers)} voucher(s) from Tally")
    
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
        
        print(f"[RECEIPT NOTE SYNC] After date filtering: {len(filtered_vouchers)} of {len(vouchers)} vouchers")
        vouchers = filtered_vouchers
    # Client-side voucher type filtering
    receipt_vouchers = []
    if vouchers:
        for v in vouchers:
            vt_raw = _txt(v, "VOUCHERTYPENAME")
            vt_lower = vt_raw.lower()
            if vt_lower == "receipt note":
                receipt_vouchers.append(v)
    
        print(f"[RECEIPT NOTE SYNC] After voucher type filtering: {len(receipt_vouchers)} Receipt Note vouchers")
        vouchers = receipt_vouchers
    
    odoo.authenticate()

    created, updated = 0, 0
    
    # Detect Odoo version for stock.move field compatibility
    odoo_version = 19  # Default to 19
    try:
        version_info = odoo.fetch_version()
        version_str = version_info.get("server_version", "") or version_info.get("version", "")
        if version_str:
            # Parse version string (e.g., "18.0" -> 18)
            odoo_version = int(version_str.split(".")[0])
            print(f"[RECEIPT NOTE SYNC] Detected Odoo version: {odoo_version}")
    except Exception as e:
        print(f"[RECEIPT NOTE SYNC] Could not fetch Odoo version, defaulting to 19: {e}")

    pt = _get_picking_type(odoo, "incoming", odoo_company_id)
    if not pt:
        print("[RECEIPT NOTE SYNC] ERROR: No picking type for code 'incoming'")
        store.dead_letter("receipt", "-", "No picking type for code incoming")
        return (0, 0)
    src = pt.get("default_location_src_id"); dest = pt.get("default_location_dest_id")
    src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
    dest_id = dest[0] if isinstance(dest, (list, tuple)) and dest else (dest if isinstance(dest, int) else None)
    if not (src_id and dest_id):
        print("[RECEIPT NOTE SYNC] ERROR: Picking type 'incoming' has no default locations")
        store.dead_letter("receipt", "-", "Picking type incoming has no default locations")
        return (0, 0)
    
    # Verify source location belongs to correct company
    # For incoming/receipt, source is usually "Vendors" or "Suppliers" location
    if odoo_company_id and src_id:
        try:
            src_loc_data = odoo.read("stock.location", [src_id], ["company_id", "complete_name"]) or [{}]
            if src_loc_data:
                src_company = src_loc_data[0].get("company_id")
                src_name = src_loc_data[0].get("complete_name", "Unknown")
                if isinstance(src_company, (list, tuple)):
                    src_company_id = src_company[0] if src_company else None
                else:
                    src_company_id = src_company
                
                print(f"[RECEIPT NOTE SYNC] Default source location '{src_name}' (ID: {src_id}) belongs to company ID: {src_company_id}")
                
                # If source location belongs to wrong company, search for correct one
                if src_company_id and src_company_id != odoo_company_id:
                    print(f"[RECEIPT NOTE SYNC] WARNING: Source location {src_id} belongs to company {src_company_id}, but we need company {odoo_company_id}")
                    # Search for "Vendors" or "Suppliers" location in the correct company
                    search_domain = [["usage", "=", "supplier"]]
                    correct_src_ids = odoo.execute_kw_with_company(
                        "stock.location", "search", [search_domain],
                        {"limit": 1},
                        company_id=odoo_company_id
                    )
                    if correct_src_ids:
                        src_id = correct_src_ids[0]
                        correct_src_data = odoo.read("stock.location", [src_id], ["complete_name"]) or [{}]
                        correct_src_name = correct_src_data[0].get("complete_name", "Unknown") if correct_src_data else "Unknown"
                        print(f"[RECEIPT NOTE SYNC] Using correct source location '{correct_src_name}' (ID: {src_id}) for company {odoo_company_id}")
                    else:
                        print(f"[RECEIPT NOTE SYNC] WARNING: Could not find supplier location for company {odoo_company_id}, using default {src_id}")
        except Exception as e:
            print(f"[RECEIPT NOTE SYNC] Error validating source location company: {e}")

    total = 0
    if not vouchers:
        print("[RECEIPT NOTE SYNC] No vouchers after filtering; aborting.")
        return (0, 0)

    print(f"[RECEIPT NOTE SYNC] Processing {len(vouchers)} filtered voucher(s)")
    for v in vouchers:
        try:
            total += 1
            guid = _txt(v, "GUID"); master_id = _txt(v, "MASTERID"); vno = _txt(v, "VOUCHERNUMBER")
            receipt_ref = _txt(v, "REFERENCE")
            partner_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
            print(f"[RECEIPT NOTE SYNC] Processing voucher: VNo={vno} GUID={guid} Ref='{receipt_ref}' Partner='{partner_name}'")
            skip = False
            if receipt_ref:
                po_ids = odoo.search(
                    "purchase.order",
                    ["|", ["x_studio_tally_order_no", "ilike", receipt_ref], ["partner_ref", "ilike", receipt_ref]],
                    limit=1,
                )
                if po_ids:
                    skip = True
                print(f"[RECEIPT NOTE SYNC] Match check for ref '{receipt_ref}': po_ids={po_ids} -> skip={skip}")
            else:
                print("[RECEIPT NOTE SYNC] No REFERENCE provided in Tally voucher; will not skip on PO match.")
            if skip:
                # If reference matched an existing Purchase Order, attempt to confirm/approve that PO
                try:
                    po_id = po_ids[0]
                    po_state = None
                    try:
                        po_read = odoo.read("purchase.order", [po_id], ["state"]) or []
                        if po_read:
                            po_state = po_read[0].get("state")
                    except Exception:
                        pass
                    if po_state in ("purchase", "done"):
                        print(f"[RECEIPT NOTE SYNC] Purchase Order {po_id} already confirmed/state={po_state}")
                    else:
                        confirmed = False
                        for method in ("button_confirm", "button_approve", "action_confirm"):
                            try:
                                odoo.execute_kw("purchase.order", method, [[po_id]])
                                confirmed = True
                                print(f"[RECEIPT NOTE SYNC] Confirmed/approved Purchase Order {po_id} via {method}")
                                break
                            except Exception as e:
                                print(f"[RECEIPT NOTE SYNC] purchase.order.{method} failed for {po_id}: {e}")
                        if not confirmed:
                            print(f"[RECEIPT NOTE SYNC] Could not auto-confirm Purchase Order {po_id}; manual action may be required")
                except Exception as e:
                    print(f"[RECEIPT NOTE SYNC] Error while attempting to confirm matched Purchase Order: {e}")
                # Attach the receipt_ref to any pickings related to this purchase order so the middleware
                # knows the Tally reference and the UI shows it on the picking.
                # Also auto-validate those pickings.
                try:
                    po_rec = odoo.read("purchase.order", [po_id], ["name"]) or []
                    po_name = po_rec[0].get("name") if po_rec else None
                    if po_name:
                        pick_cand = odoo.search("stock.picking", [["origin", "ilike", po_name]]) or []
                        for pid in pick_cand:
                            try:
                                odoo.write("stock.picking", [pid], {"x_studio_receipt_ref_no": receipt_ref or None})
                                print(f"[RECEIPT NOTE SYNC] Wrote x_studio_receipt_ref_no='{receipt_ref}' on picking {pid}")
                                key = guid or vno or master_id
                                if key:
                                    store.upsert("RECEIPT NOTE", key, "stock.picking", pid, tally_master_id=master_id, tally_record_id=vno)
                                
                                # Update stock move DESTINATION locations based on Tally godown data
                                print(f"[RECEIPT NOTE SYNC] Updating stock move locations for picking {pid} based on Tally godown data")
                                picking_data = odoo.read("stock.picking", [pid], ["move_ids"]) or []
                                if picking_data and picking_data[0].get("move_ids"):
                                    move_ids = picking_data[0]["move_ids"]
                                    print(f"[RECEIPT NOTE SYNC] Found {len(move_ids)} stock moves in picking {pid}")
                                    
                                    # Build a map of product_id to godown_name from Tally voucher
                                    product_godown_map = {}
                                    for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                                        prod_name = _txt(e, "STOCKITEMNAME")
                                        godown_name = _txt(e, "GODOWNNAME")
                                        
                                        # Try BATCHALLOCATIONS if GODOWNNAME is empty
                                        if not godown_name:
                                            batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                                            if batch_nodes:
                                                for batch in batch_nodes:
                                                    batch_godown = _txt(batch, "GODOWNNAME")
                                                    if batch_godown:
                                                        godown_name = batch_godown
                                                        break
                                        
                                        if prod_name and godown_name:
                                            variant_id = _resolve_variant_id(odoo, prod_name)
                                            if variant_id:
                                                product_godown_map[variant_id] = godown_name
                                    
                                    # Update each move's DESTINATION location
                                    for move_id in move_ids:
                                        try:
                                            move_data = odoo.read("stock.move", [move_id], ["product_id", "location_dest_id"]) or []
                                            if move_data:
                                                product_id = move_data[0].get("product_id")
                                                if isinstance(product_id, (list, tuple)):
                                                    product_id = product_id[0]
                                                
                                                if product_id in product_godown_map:
                                                    godown_name = product_godown_map[product_id]
                                                    new_location_id = None
                                                    
                                                    # Map godown to location
                                                    mapping = store.resolve("location", tally_record_ids=[godown_name])
                                                    if mapping and mapping.get("odoo_id"):
                                                        new_location_id = mapping["odoo_id"]
                                                        print(f"[RECEIPT NOTE SYNC] Mapped godown '{godown_name}' to location ID {new_location_id} (from mapping store)")
                                                    else:
                                                        # Search with company context
                                                        search_domain = [["name", "=", godown_name]]
                                                        if odoo_company_id:
                                                            loc_ids = odoo.execute_kw_with_company(
                                                                "stock.location", "search", [search_domain],
                                                                {"limit": 1},
                                                                company_id=odoo_company_id
                                                            )
                                                        else:
                                                            loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                                        
                                                        if not loc_ids:
                                                            # Try case-insensitive search with company context
                                                            search_domain = [["name", "ilike", godown_name]]
                                                            if odoo_company_id:
                                                                loc_ids = odoo.execute_kw_with_company(
                                                                    "stock.location", "search", [search_domain],
                                                                    {"limit": 1},
                                                                    company_id=odoo_company_id
                                                                )
                                                            else:
                                                                loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                                        
                                                        if loc_ids:
                                                            new_location_id = loc_ids[0]
                                                            loc_data = odoo.read("stock.location", [new_location_id], ["complete_name"]) or [{}]
                                                            complete_name = loc_data[0].get("complete_name", "Unknown") if loc_data else "Unknown"
                                                            print(f"[RECEIPT NOTE SYNC] Found location '{complete_name}' (ID: {new_location_id}) for godown '{godown_name}'")
                                                    
                                                    if new_location_id:
                                                        odoo.write("stock.move", [move_id], {"location_dest_id": new_location_id})
                                                        print(f"[RECEIPT NOTE SYNC] Updated stock move {move_id} destination location to {new_location_id}")
                                        except Exception as move_error:
                                            print(f"[RECEIPT NOTE SYNC] Error updating stock move {move_id}: {move_error}")
                                    
                                    # Note: We do NOT update the picking's location_dest_id here
                                    # The picking will show the default warehouse location (WH/Stock)
                                    # while individual moves retain their detailed godown locations
                                    print(f"[RECEIPT NOTE SYNC] Keeping picking {pid} location_dest_id as default warehouse location")
                                
                                # Auto-validate the picking (only if not already done)
                                try:
                                    picking_state_data = odoo.read("stock.picking", [pid], ["state"]) or []
                                    current_state = picking_state_data[0].get("state") if picking_state_data else None
                                    print(f"[RECEIPT NOTE SYNC] PO-linked picking {pid} current state: {current_state}")
                                    
                                    if current_state == "done":
                                        print(f"[RECEIPT NOTE SYNC] PO-linked picking {pid} is already validated (done), skipping validation")
                                    else:
                                        validated = False
                                        for method in ("button_validate", "action_validate"):
                                            try:
                                                odoo.execute_kw("stock.picking", method, [[pid]])
                                                validated = True
                                                print(f"[RECEIPT NOTE SYNC] Validated PO-linked picking {pid} using {method}")
                                                break
                                            except Exception as e:
                                                print(f"[RECEIPT NOTE SYNC] Validation of PO-linked picking {pid} failed with {method}: {e}")
                                                continue
                                        if not validated:
                                            print(f"[RECEIPT NOTE SYNC] Could not auto-validate PO-linked picking {pid}; manual validation may be required")
                                            store.dead_letter("receipt", pid, "PO-linked receipt failed to auto-validate; manual validation may be required")
                                except Exception as e:
                                    print(f"[RECEIPT NOTE SYNC] Error checking/validating PO-linked picking state: {e}")
                            except Exception as e:
                                print(f"[RECEIPT NOTE SYNC] Failed to write receipt_ref on picking {pid}: {e}")
                    else:
                        print(f"[RECEIPT NOTE SYNC] Could not read purchase.order name for {po_id}; skipping writing receipt_ref")
                except Exception as e:
                    print(f"[RECEIPT NOTE SYNC] Error while attaching receipt_ref to pickings: {e}")
                # Do not create a new picking when Receipt reference matches an existing PO
                continue
            # Resolve partner
            partner_id = None
            if partner_name:
                found = odoo.search("res.partner", [["name", "=", partner_name]], limit=1)
                if not found:
                    found = odoo.search("res.partner", [["name", "ilike", partner_name]], limit=1)
                partner_id = found[0] if found else None
            print(f"[RECEIPT NOTE SYNC] Resolved partner_id={partner_id}")
            # Build stock moves
            moves = []
            for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                prod_name = _txt(e, "STOCKITEMNAME")
                qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "QTY") or _txt(e, "BILLEDQTY"))
                qty = abs(qty)
                # Extract godown (location) name from Tally
                godown_name = _txt(e, "GODOWNNAME")
                
                # Try BATCHALLOCATIONS if GODOWNNAME is empty
                if not godown_name:
                    batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                    if batch_nodes:
                        for batch in batch_nodes:
                            batch_godown = _txt(batch, "GODOWNNAME")
                            if batch_godown:
                                godown_name = batch_godown
                                print(f"[RECEIPT NOTE SYNC] Found godown '{godown_name}' in BATCHALLOCATIONS")
                                break
                
                if not prod_name or qty == 0:
                    continue
                variant_id = _resolve_variant_id(odoo, prod_name)
                if not variant_id:
                    continue
                # Pass godown_name to enable location mapping (for receipts, update destination)
                moves.append(_build_move_line(odoo, variant_id, qty, src_id, dest_id, store, godown_name, update_destination=True, odoo_version=odoo_version, odoo_company_id=odoo_company_id))
            print(f"[RECEIPT NOTE SYNC] Built {len(moves)} move line(s) for VNo={vno}")
            if not moves:
                key = guid or vno or master_id
                store.dead_letter("receipt", key, "No valid lines")
                print(f"[RECEIPT NOTE SYNC] No valid move lines; recorded dead letter for {key}")
                continue
            base_vals = {
                "picking_type_id": pt.get("id") if pt.get("id") else None,
                "partner_id": partner_id,
                "origin": vno or None,
                "x_studio_receipt_ref_no": receipt_ref or None,
                "move_ids": [(0, 0, mv) for mv in moves],
            }
            mapping = store.resolve("receipt", tally_guid=guid, tally_master_id=master_id, tally_record_ids=[vno])
            picking_id = mapping.get("odoo_id") if mapping else None
            exists = odoo.search("stock.picking", [["id", "=", picking_id]], limit=1) if picking_id else None
            
            # Fallback: if no mapping found, search for existing picking by origin (voucher number) or reference
            if not exists and (vno or receipt_ref):
                search_domain = []
                if vno and receipt_ref:
                    # Search by both origin and reference
                    search_domain = [
                        "|",
                        ["origin", "=", vno],
                        ["x_studio_receipt_ref_no", "=", receipt_ref]
                    ]
                elif vno:
                    search_domain = [["origin", "=", vno]]
                elif receipt_ref:
                    search_domain = [["x_studio_receipt_ref_no", "=", receipt_ref]]
                
                if search_domain:
                    # Add picking type filter to ensure we only match receipt pickings
                    search_domain.append(["picking_type_id", "=", pt.get("id")])
                    
                    # Search with company context if available
                    if odoo_company_id:
                        existing_ids = odoo.execute_kw_with_company(
                            "stock.picking", "search", [search_domain],
                            {"limit": 1},
                            company_id=odoo_company_id
                        )
                    else:
                        existing_ids = odoo.search("stock.picking", search_domain, limit=1)
                    
                    if existing_ids:
                        picking_id = existing_ids[0]
                        exists = existing_ids
                        print(f"[RECEIPT NOTE SYNC] Found existing picking {picking_id} by origin/reference (no mapping), will update instead of creating")
                        # Update the mapping store for future syncs
                        key = guid or vno or master_id
                        if key:
                            store.upsert("receipt", key, "stock.picking", picking_id, tally_master_id=master_id, tally_record_id=vno)
                            print(f"[RECEIPT NOTE SYNC] Created mapping for existing picking {picking_id}")
            
            
            if exists:
                # Check if existing picking belongs to the correct company
                company_mismatch = False
                if odoo_company_id:
                    try:
                        existing_picking_data = odoo.read("stock.picking", [picking_id], ["company_id", "state"]) or [{}]
                        if existing_picking_data:
                            existing_company = existing_picking_data[0].get("company_id")
                            existing_state = existing_picking_data[0].get("state")
                            if isinstance(existing_company, (list, tuple)):
                                existing_company_id = existing_company[0] if existing_company else None
                            else:
                                existing_company_id = existing_company
                            
                            if existing_company_id and existing_company_id != odoo_company_id:
                                company_mismatch = True
                                print(f"[RECEIPT NOTE SYNC] WARNING: Existing picking {picking_id} belongs to company {existing_company_id}, but we need company {odoo_company_id}")
                                print(f"[RECEIPT NOTE SYNC] Cannot update picking across companies. Will create new picking instead.")
                                # Clear the exists flag so a new picking is created
                                exists = None
                                picking_id = None
                    except Exception as e:
                        print(f"[RECEIPT NOTE SYNC] Error checking existing picking company: {e}")
                
                if exists and not company_mismatch:
                    # Check if picking is already validated before updating moves
                    try:
                        picking_state_data = odoo.read("stock.picking", [picking_id], ["state"]) or []
                        current_state = picking_state_data[0].get("state") if picking_state_data else None
                        print(f"[RECEIPT NOTE SYNC] Existing picking {picking_id} state: {current_state}")
                        
                        if current_state == "done":
                            print(f"[RECEIPT NOTE SYNC] Picking {picking_id} is already validated, skipping move updates to prevent duplicates")
                        else:
                            update_vals = {k: v for k, v in base_vals.items() if k not in ("move_ids", "picking_type_id")}
                            if update_vals:
                                odoo.write("stock.picking", [picking_id], update_vals)
                            try:
                                odoo.write("stock.picking", [picking_id], {"move_ids": [(5, 0, 0)] + base_vals["move_ids"]})
                            except Exception as me:
                                store.dead_letter("receipt", picking_id or vno or guid, f"Failed to write moves: {me}")
                        updated += 1
                        print(f"[RECEIPT NOTE SYNC] Updated existing picking ID={picking_id} for VNo={vno}")
                    except Exception as e:
                        print(f"[RECEIPT NOTE SYNC] Error checking state for existing picking {picking_id}: {e}")
                        # Fallback to old behavior if state check fails
                        update_vals = {k: v for k, v in base_vals.items() if k not in ("move_ids", "picking_type_id")}
                        if update_vals:
                            odoo.write("stock.picking", [picking_id], update_vals)
                        updated += 1
            
            if not exists:
                # Set company_id only for new records
                if odoo_company_id:
                    base_vals["company_id"] = int(odoo_company_id)
                    print(f"[RECEIPT NOTE SYNC] Setting company_id to {odoo_company_id} for new receipt picking")
                picking_id = odoo.create("stock.picking", base_vals, company_id=odoo_company_id if odoo_company_id else None)
                created += 1
                print(f"[RECEIPT NOTE SYNC] Created picking ID={picking_id} for VNo={vno}")
                
                # Verify and update stock move DESTINATION locations after creation
                # For receipts, we update the destination location (where goods are received to)
                try:
                    picking_data = odoo.read("stock.picking", [picking_id], ["move_ids"]) or []
                    if picking_data and picking_data[0].get("move_ids"):
                        move_ids = picking_data[0]["move_ids"]
                        print(f"[RECEIPT NOTE SYNC] Verifying locations for {len(move_ids)} move(s) in picking {picking_id}")
                        
                        # Re-extract godown info and update moves
                        product_godown_map = {}
                        for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                            prod_name = _txt(e, "STOCKITEMNAME")
                            godown_name = _txt(e, "GODOWNNAME")
                            
                            # Try BATCHALLOCATIONS if GODOWNNAME is empty
                            if not godown_name:
                                batch_nodes = e.findall(".//BATCHALLOCATIONS.LIST")
                                if batch_nodes:
                                    for batch in batch_nodes:
                                        batch_godown = _txt(batch, "GODOWNNAME")
                                        if batch_godown:
                                            godown_name = batch_godown
                                            break
                            
                            if prod_name and godown_name:
                                variant_id = _resolve_variant_id(odoo, prod_name)
                                if variant_id:
                                    product_godown_map[variant_id] = godown_name
                        
                        # Update each move's DESTINATION location (for receipts)
                        for move_id in move_ids:
                            try:
                                move_data = odoo.read("stock.move", [move_id], ["product_id", "location_dest_id"]) or []
                                if move_data:
                                    product_id = move_data[0].get("product_id")
                                    current_location = move_data[0].get("location_dest_id")
                                    if isinstance(product_id, (list, tuple)):
                                        product_id = product_id[0]
                                    if isinstance(current_location, (list, tuple)):
                                        current_location_id = current_location[0]
                                    else:
                                        current_location_id = current_location
                                    
                                    print(f"[RECEIPT NOTE SYNC] Move {move_id} current location_dest_id={current_location_id}")
                                    
                                    if product_id in product_godown_map:
                                        godown_name = product_godown_map[product_id]
                                        new_location_id = None
                                        
                                        # Map godown to location
                                        mapping = store.resolve("location", tally_record_ids=[godown_name])
                                        if mapping and mapping.get("odoo_id"):
                                            new_location_id = mapping["odoo_id"]
                                            print(f"[RECEIPT NOTE SYNC] Mapped godown '{godown_name}' to location ID {new_location_id} (from mapping store)")
                                        else:
                                            # Search with company context
                                            search_domain = [["name", "=", godown_name]]
                                            if odoo_company_id:
                                                loc_ids = odoo.execute_kw_with_company(
                                                    "stock.location", "search", [search_domain],
                                                    {"limit": 1},
                                                    company_id=odoo_company_id
                                                )
                                            else:
                                                loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                            
                                            if not loc_ids:
                                                # Try case-insensitive search with company context
                                                search_domain = [["name", "ilike", godown_name]]
                                                if odoo_company_id:
                                                    loc_ids = odoo.execute_kw_with_company(
                                                        "stock.location", "search", [search_domain],
                                                        {"limit": 1},
                                                        company_id=odoo_company_id
                                                    )
                                                else:
                                                    loc_ids = odoo.search("stock.location", search_domain, limit=1)
                                            
                                            if loc_ids:
                                                new_location_id = loc_ids[0]
                                                loc_data = odoo.read("stock.location", [new_location_id], ["complete_name"]) or [{}]
                                                complete_name = loc_data[0].get("complete_name", "Unknown") if loc_data else "Unknown"
                                                print(f"[RECEIPT NOTE SYNC] Found location '{complete_name}' (ID: {new_location_id}) for godown '{godown_name}'")
                                        
                                        if new_location_id and new_location_id != current_location_id:
                                            odoo.write("stock.move", [move_id], {"location_dest_id": new_location_id})
                                            print(f"[RECEIPT NOTE SYNC] Updated move {move_id} destination location from {current_location_id} to {new_location_id}")
                                        elif new_location_id == current_location_id:
                                            print(f"[RECEIPT NOTE SYNC] Move {move_id} already has correct destination location {new_location_id}")
                            except Exception as move_error:
                                print(f"[RECEIPT NOTE SYNC] Error updating move {move_id}: {move_error}")
                        
                        # Note: We do NOT update the picking's location_dest_id here
                        # The picking will show the default warehouse location (WH/Stock)
                        # while individual moves retain their detailed godown locations
                        print(f"[RECEIPT NOTE SYNC] Keeping picking {picking_id} location_dest_id as default warehouse location")
                except Exception as e:
                    print(f"[RECEIPT NOTE SYNC] Error verifying/updating move locations: {e}")
            # Auto-validate the receipt picking (only if not already done)
            try:
                picking_state_data = odoo.read("stock.picking", [picking_id], ["state"]) or []
                current_state = picking_state_data[0].get("state") if picking_state_data else None
                print(f"[RECEIPT NOTE SYNC] Picking {picking_id} current state: {current_state}")
                
                if current_state == "done":
                    print(f"[RECEIPT NOTE SYNC] Picking {picking_id} is already validated (done), skipping validation")
                else:
                    validated = False
                    for method in ("button_validate", "action_validate"):
                        try:
                            odoo.execute_kw("stock.picking", method, [[picking_id]])
                            validated = True
                            print(f"[RECEIPT NOTE SYNC] Validated receipt picking {picking_id} using {method}")
                            break
                        except Exception as e:
                            print(f"[RECEIPT NOTE SYNC] Validation of receipt {picking_id} failed with {method}: {e}")
                            continue
                    if not validated:
                        print(f"[RECEIPT NOTE SYNC] Could not auto-validate receipt picking {picking_id}; manual validation may be required")
                        store.dead_letter("receipt", picking_id, "Receipt created but failed to auto-validate; manual validation may be required")
            except Exception as e:
                print(f"[RECEIPT NOTE SYNC] Error checking/validating picking state: {e}")
            key = guid or vno or master_id
            if key and picking_id:
                store.upsert("receipt", key, "stock.picking", picking_id, tally_master_id=master_id, tally_record_id=vno)
                print(f"[RECEIPT NOTE SYNC] Mapping upserted for key={key} -> picking_id={picking_id}")
        except Exception as e:
            gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER") or _txt(v, "MASTERID")
            store.dead_letter("receipt", gid, str(e))
            print(f"[RECEIPT NOTE SYNC] ERROR processing voucher {gid}: {e}")
    print(f"[RECEIPT NOTE SYNC] Completed. Vouchers considered: {total}, Created: {created}, Updated: {updated}")
    return created, updated
