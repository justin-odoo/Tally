from datetime import datetime
from typing import Tuple, Optional
from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore


def _txt(node, path: str) -> str:
    f = node.find(path)
    return (f.text or "").strip() if f is not None else ""


def sync_pricelists(tally: TallyClient, odoo: OdooClient, store: MappingStore, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Sync pricelists and items from Tally to Odoo using GUID mapping in SQLite.
    """
    print(f"[PRICELIST SYNC] Starting pricelist sync for company: {odoo_company_id or 'default'}")
    root = tally.fetch_stockitems_with_pricelist(company_name=tally_company)
    created, updated = 0, 0

    pricelists_data = {}

    for stock in root.findall(".//STOCKITEM"):
        prod_name = stock.get("NAME") or _txt(stock, "LANGUAGENAME.LIST/NAME.LIST/NAME")
        if not prod_name:
            continue

        # Search for product template in the target company
        search_domain = [["name", "=", prod_name]]
        if odoo_company_id:
            search_domain.append(["company_id", "in", [int(odoo_company_id), False]])  # Include company-specific and shared products
        
        tmpl_ids = odoo.search("product.template", search_domain, limit=1)
        if not tmpl_ids:
            continue
        tmpl_id = tmpl_ids[0]

        for pl_node in stock.findall(".//FULLPRICELIST.LIST"):
            price_level = _txt(pl_node, "PRICELEVEL")
            guid = _txt(pl_node, "GUID") or f"pricelist_{price_level}" # More stable GUID

            if not price_level:
                continue

            if price_level not in pricelists_data:
                pricelists_data[price_level] = {
                    "guid": guid,
                    "products": []
                }

            date_start = None
            applicable_from = _txt(pl_node, "DATE")
            if applicable_from and applicable_from.isdigit():
                try:
                    date_start = datetime.strptime(applicable_from.strip(), "%Y%m%d").date().isoformat()
                except Exception:
                    date_start = None

            for entry in pl_node.findall(".//PRICELEVELLIST.LIST"):
                rate_text = _txt(entry, "RATE")
                discount_text = _txt(entry, "DISCOUNT")
                start_qty_text = _txt(entry, "STARTINGFROM") or "1"

                try:
                    rate = float(rate_text.split("/")[0].strip()) if rate_text else 0.0
                except Exception:
                    rate = 0.0

                try:
                    disc = float(discount_text.strip()) if discount_text else 0.0
                except Exception:
                    disc = 0.0

                fixed_price = rate * (1 - disc / 100.0)

                try:
                    min_qty_parts = start_qty_text.split()
                    min_qty = float(min_qty_parts[0]) if min_qty_parts else 1.0
                except Exception:
                    min_qty = 1.0
                
                line_guid = _txt(entry, "GUID") or f"{guid}_{tmpl_id}_{min_qty}"

                pricelists_data[price_level]["products"].append({
                    "tmpl_id": tmpl_id,
                    "min_qty": min_qty,
                    "fixed_price": fixed_price,
                    "line_guid": line_guid,
                    "date_start": date_start
                })

    # Now, iterate through the restructured data and sync to Odoo
    for price_level, data in pricelists_data.items():
        guid = data["guid"]
        
        # Make mapping key company-specific to allow same pricelist in multiple companies
        mapping_key = f"{guid}_company_{odoo_company_id}" if odoo_company_id else guid
        
        # --- Resolve pricelist using SQLite mapping ---
        mapping = store.resolve("pricelist", tally_guid=mapping_key)
        pricelist_id: Optional[int] = None

        if mapping and mapping.get("odoo_model") == "product.pricelist":
            candidate = mapping.get("odoo_id")
            exists = odoo.search("product.pricelist", [["id", "=", candidate]], limit=1)
            if exists:
                pricelist_id = candidate
                print(f"[PRICELIST SYNC] Found existing pricelist '{price_level}' (ID: {pricelist_id}) via mapping")
            else:
                print(f"[PRICELIST SYNC] Mapping exists but pricelist not found, creating new pricelist '{price_level}'")
                pricelist_vals = {"name": price_level}
                # Set company_id only for new records
                if odoo_company_id:
                    pricelist_vals["company_id"] = int(odoo_company_id)
                pricelist_id = odoo.create("product.pricelist", pricelist_vals, company_id=odoo_company_id if odoo_company_id else None)
                store.upsert("pricelist", mapping_key, "product.pricelist", pricelist_id)
                created += 1
                print(f"[PRICELIST SYNC] Created new pricelist '{price_level}' (ID: {pricelist_id})")
        else:
            # Search for existing pricelist in the target company
            search_domain = [["name", "=", price_level]]
            if odoo_company_id:
                search_domain.append(["company_id", "=", int(odoo_company_id)])
            pl_ids = odoo.search("product.pricelist", search_domain, limit=1)
            if pl_ids:
                pricelist_id = pl_ids[0]
                store.upsert("pricelist", mapping_key, "product.pricelist", pricelist_id)
                print(f"[PRICELIST SYNC] Found existing pricelist '{price_level}' (ID: {pricelist_id}) via search for company {odoo_company_id or 'default'}")
            else:
                print(f"[PRICELIST SYNC] Creating new pricelist '{price_level}'")
                pricelist_vals = {"name": price_level}
                # Set company_id only for new records
                if odoo_company_id:
                    pricelist_vals["company_id"] = int(odoo_company_id)
                pricelist_id = odoo.create("product.pricelist", pricelist_vals, company_id=odoo_company_id if odoo_company_id else None)
                store.upsert("pricelist", mapping_key, "product.pricelist", pricelist_id)
                created += 1
                print(f"[PRICELIST SYNC] Created new pricelist '{price_level}' (ID: {pricelist_id})")
        
        if not pricelist_id:
            continue # Should not happen

        # --- Pricelist Items ---
        for product_data in data["products"]:
            line_guid = product_data["line_guid"]
            
            # Make item mapping key company-specific too
            item_mapping_key = f"{line_guid}_company_{odoo_company_id}" if odoo_company_id else line_guid
            
            mapping_item = store.resolve("pricelist.item", tally_guid=item_mapping_key)

            item_id: Optional[int] = None
            if mapping_item and mapping_item.get("odoo_model") == "product.pricelist.item":
                candidate = mapping_item.get("odoo_id")
                exists = odoo.search("product.pricelist.item", [["id", "=", candidate]], limit=1)
                if exists:
                    item_id = candidate
                    odoo.write("product.pricelist.item", [item_id], {
                        "fixed_price": product_data["fixed_price"],
                        "min_quantity": product_data["min_qty"],
                        "product_tmpl_id": product_data["tmpl_id"],
                        "date_start": product_data["date_start"],
                    })
                    updated += 1  # Consider item update as an update
                    print(f"[PRICELIST SYNC] Updated pricelist item (ID: {item_id}) for product {product_data['tmpl_id']} via mapping")
                else:
                    item_id = odoo.create("product.pricelist.item", {
                        "pricelist_id": pricelist_id,
                        "applied_on": "1_product",
                        "compute_price": "fixed",
                        "fixed_price": product_data["fixed_price"],
                        "min_quantity": product_data["min_qty"],
                        "product_tmpl_id": product_data["tmpl_id"],
                        "date_start": product_data["date_start"],
                    })
                    created += 1
                    print(f"[PRICELIST SYNC] Created pricelist item (ID: {item_id}) for product {product_data['tmpl_id']} via mapping path")
                store.upsert("pricelist.item", item_mapping_key, "product.pricelist.item", item_id)
            else:
                # Before creating a new item, check if an item for this product and pricelist already exists
                existing_item = odoo.search("product.pricelist.item", [
                    ["pricelist_id", "=", pricelist_id],
                    ["product_tmpl_id", "=", product_data["tmpl_id"]],
                    ["min_quantity", "=", product_data["min_qty"]],
                ], limit=1)

                if existing_item:
                    item_id = existing_item[0]
                    odoo.write("product.pricelist.item", [item_id], {
                        "fixed_price": product_data["fixed_price"],
                        "date_start": product_data["date_start"],
                    })
                    updated += 1
                    print(f"[PRICELIST SYNC] Updated pricelist item (ID: {item_id}) for product {product_data['tmpl_id']}")
                else:
                    item_id = odoo.create("product.pricelist.item", {
                        "pricelist_id": pricelist_id,
                        "applied_on": "1_product",
                        "compute_price": "fixed",
                        "fixed_price": product_data["fixed_price"],
                        "min_quantity": product_data["min_qty"],
                        "product_tmpl_id": product_data["tmpl_id"],
                        "date_start": product_data["date_start"],
                    })
                    created += 1  # Count new pricelist item as created
                    print(f"[PRICELIST SYNC] Created pricelist item (ID: {item_id}) for product {product_data['tmpl_id']}")
                store.upsert("pricelist.item", item_mapping_key, "product.pricelist.item", item_id)


    print(f"[PRICELIST SYNC] Completed - Created: {created}, Updated: {updated}")
    return created, updated