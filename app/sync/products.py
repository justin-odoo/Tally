import re
import xml.etree.ElementTree as ET
from typing import Tuple, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore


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


def _parse_price(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    part = str(value).split("/")[0]
    return _parse_number(part)


def _derive_unit_from_rate(rate_text: Optional[str]) -> Optional[str]:
    if not rate_text or "/" not in rate_text:
        return None
    unit = rate_text.split("/", 1)[1]
    return re.sub(r"[^A-Za-z]", "", unit).strip() or None


def _extract_gst_rate(stock: ET.Element) -> Optional[float]:
    gst_nodes = stock.findall("GSTDETAILS.LIST") or stock.findall("GSTRATE.LIST")
    if not gst_nodes:
        return None
    latest = max(gst_nodes, key=lambda g: int(re.sub(r"[^\d]", "", g.findtext("APPLICABLEFROM") or "0")))
    rates: Dict[str, float] = {}
    for rnode in latest.findall(".//RATEDETAILS.LIST"):
        duty_head = (rnode.findtext("GSTRATEDUTYHEAD") or "").strip().upper()
        rate_val = _parse_number(rnode.findtext("GSTRATE"))
        if duty_head and rate_val is not None:
            rates[duty_head] = rate_val
    gst_rate: Optional[float] = None
    if "IGST" in rates:
        gst_rate = rates["IGST"]
    elif "CGST" in rates and "SGST" in rates:
        gst_rate = rates["CGST"] + rates["SGST"]
    elif rates:
        gst_rate = next(iter(rates.values()))
    if gst_rate is None:
        gst_rate = _parse_number(latest.findtext("GSTRATE"))
    return round(float(gst_rate), 2) if gst_rate is not None else None


def _prepare_lookup_context() -> Dict[str, Any]:
    return {"categories": {}, "uoms": {}, "taxes": {"sale": {}, "purchase": {}}, "defaults": {}, "tax_accounts": {}}


def _find_category_id(odoo: OdooClient, name: str) -> Optional[int]:
    label = (name or "").strip()
    if not label:
        return None
    ids = odoo.search("product.category", [["name", "=", label]], limit=1)
    return ids[0] if ids else None


def _get_default_category_id(odoo: OdooClient, ctx: Dict[str, Any]) -> Optional[int]:
    if "category" not in ctx["defaults"]:
        # First try to find "All" category
        all_cat_ids = odoo.search("product.category", [["name", "=", "All"]], limit=1)
        if all_cat_ids:
            ctx["defaults"]["category"] = all_cat_ids[0]
        else:
            # Fall back to any root category
            ids = odoo.search("product.category", [["parent_id", "=", False]], limit=1)
            ctx["defaults"]["category"] = ids[0] if ids else None
    return ctx["defaults"]["category"]


def _ensure_category(odoo: OdooClient, ctx: Dict[str, Any], name: str) -> Optional[int]:
    label = (name or "").strip()
    if label:
        ids = odoo.search("product.category", [["name", "=", label]], limit=1)
        if ids:
            return ids[0]
    return _get_default_category_id(odoo, ctx)


def _ensure_uom(odoo: OdooClient, ctx: Dict[str, Any], base_units: str) -> Optional[int]:
    base_units = (base_units or "").strip()
    if not base_units:
        base_units = "Units"
    ids = odoo.search("uom.uom", [["name", "=", base_units]], limit=1)
    if ids:
        return ids[0]
    unit_ids = odoo.search("uom.uom", [["name", "ilike", "Units"]], limit=1)
    if unit_ids:
        return unit_ids[0]
    return None


def _get_company_id(odoo: OdooClient, ctx: Dict[str, Any]) -> Optional[int]:
    """Fetch and cache the current user's company_id (used to filter taxes by company)."""
    if "company_id" not in ctx["defaults"]:
        try:
            uid = odoo._ensure_uid()
            user_data = odoo.read("res.users", [uid], ["company_id"])
            if user_data and user_data[0].get("company_id"):
                company = user_data[0]["company_id"]
                # company_id is returned as [id, name]
                ctx["defaults"]["company_id"] = company[0] if isinstance(company, (list, tuple)) else company
            else:
                ctx["defaults"]["company_id"] = None
        except Exception as e:
            print(f"   [TAX] Warning: could not fetch company_id: {e}")
            ctx["defaults"]["company_id"] = None
        print(f"   [TAX] Using company_id = {ctx['defaults']['company_id']} for tax lookup")
    return ctx["defaults"]["company_id"]


def _ensure_tax(odoo: OdooClient, ctx: Dict[str, Any], rate: Optional[float], tax_use: str, company_id: Optional[int] = None) -> Optional[int]:
    """Find a tax in Odoo by GST rate. tax_use should be 'sale' or 'purchase'."""
    if rate is None or rate <= 0:
        return None
    rounded = round(float(rate), 2)
    # Display as integer if whole number (5% GST), else as-is (2.5% GST)
    rate_int = int(rounded) if rounded == int(rounded) else rounded
    rate_display = f"{rate_int}"
    rate_display_decimal = f"{rounded:.1f}"

    if "combined" not in ctx["taxes"]:
        ctx["taxes"]["combined"] = {}

    # Get company_id to filter taxes to the correct company (multi-company support)
    # Use explicit company_id if provided, otherwise fall back to user's default company
    if company_id is None:
        company_id = _get_company_id(odoo, ctx)
    company_filter = [["company_id", "=", company_id]] if company_id else []

    # Include company_id in cache key to avoid cross-company cache collisions
    cache_key = f"{tax_use}_{rounded}_{company_id}"

    # Check cache first
    if cache_key in ctx["taxes"]["combined"]:
        return ctx["taxes"]["combined"][cache_key]

    print(f"   [TAX] Searching for {tax_use} tax at rate {rate_display}% (company_id={company_id})")

    # One-time diagnostic: list ALL taxes in Odoo for this rate in current company
    diag_key = f"_listed_{rounded}"
    if diag_key not in ctx["taxes"].get("combined", {}):
        all_ids = odoo.search("account.tax",
            [["amount", "=", rounded], ["amount_type", "=", "percent"]] + company_filter,
            limit=20)
        if all_ids:
            all_taxes = odoo.read("account.tax", all_ids, ["name", "type_tax_use", "active", "company_id"])
            print(f"   [TAX DIAG] All {rounded}% taxes for company {company_id}:")
            for t in all_taxes:
                print(f"     ID={t['id']} name='{t['name']}' type={t['type_tax_use']} active={t.get('active')}")
        else:
            print(f"   [TAX DIAG] No taxes at {rounded}% for company {company_id}!")
        ctx["taxes"]["combined"][diag_key] = True

    # All name formats to try, in priority order
    name_candidates = [
        f"{rate_display}% GST",                           # "5% GST"       <- preferred
        # f"GST {rate_display}%",                           # "GST 5%"
        # f"GST {rate_display_decimal}%",                   # "GST 5.0%"     <- old format
        # f"{rate_display}% IGST",                          # "5% IGST"
        # f"IGST {rate_display}%",                          # "IGST 5%"
        # f"IGST {rate_display_decimal}%",                  # "IGST 5.0%"
        # f"GST {tax_use.capitalize()} {rate_display}%",    # "GST Sale 5%"
        # f"IGST {tax_use.capitalize()} {rate_display}%",   # "IGST Sale 5%"
        # f"GST@{rate_display}%",                           # "GST@5%"
        # f"GST {rate_display}",                            # "GST 5"
    ]

    for candidate in name_candidates:
        # a) exact type match (sale / purchase)
        ids = odoo.search("account.tax",
            [["name", "=", candidate], ["type_tax_use", "=", tax_use]] + company_filter,
            limit=1)
        if ids:
            print(f"   [TAX] Found '{candidate}' (type={tax_use}) -> ID {ids[0]}")
            ctx["taxes"]["combined"][cache_key] = ids[0]
            return ids[0]
        # b) shared tax (type = none)
        ids = odoo.search("account.tax",
            [["name", "=", candidate], ["type_tax_use", "=", "none"]] + company_filter,
            limit=1)
        if ids:
            print(f"   [TAX] Found '{candidate}' (shared/none) -> ID {ids[0]}")
            ctx["taxes"]["combined"][cache_key] = ids[0]
            return ids[0]
        # c) any type for this name
        ids = odoo.search("account.tax",
            [["name", "=", candidate]] + company_filter,
            limit=1)
        if ids:
            print(f"   [TAX] Found '{candidate}' (any type) -> ID {ids[0]}")
            ctx["taxes"]["combined"][cache_key] = ids[0]
            return ids[0]

    # Fallback: search by amount + type
    ids = odoo.search("account.tax",
        [["amount", "=", rounded], ["amount_type", "=", "percent"], ["type_tax_use", "=", tax_use]] + company_filter,
        limit=1)
    if ids:
        print(f"   [TAX] Found by amount {rounded}% (type={tax_use}) -> ID {ids[0]}")
        ctx["taxes"]["combined"][cache_key] = ids[0]
        return ids[0]

    # Last resort: any tax with that amount in this company
    ids = odoo.search("account.tax",
        [["amount", "=", rounded], ["amount_type", "=", "percent"]] + company_filter,
        limit=1)
    if ids:
        print(f"   [TAX] Found by amount {rounded}% (any type) -> ID {ids[0]}")
        ctx["taxes"]["combined"][cache_key] = ids[0]
        return ids[0]

    print(f"   [TAX] No tax found for rate {rate_display}% ({tax_use}). Skipping.")
    return None


def _parse_opening_balance(stock: ET.Element) -> Dict[str, float]:
    """
    Parse opening balance from BATCHALLOCATIONS.LIST.
    Returns dict mapping godown name to quantity.
    """
    godown_quantities: Dict[str, float] = {}
    
    # Try to get overall opening balance first
    overall_qty_text = _get_text(stock, "OPENINGBALANCE")
    overall_qty = _parse_number(overall_qty_text)
    
    print(f"\n   [DEBUG] Overall opening balance: {overall_qty_text} -> {overall_qty}")
    
    # Parse batch allocations for godown-wise quantities
    batch_nodes = stock.findall(".//BATCHALLOCATIONS.LIST")
    print(f"   [DEBUG] Found {len(batch_nodes)} BATCHALLOCATIONS.LIST nodes")
    
    for idx, batch in enumerate(batch_nodes):
        godown_name = _get_text(batch, "GODOWNNAME")
        # The quantity is in OPENINGBALANCE field within the batch node
        qty_text = _get_text(batch, "OPENINGBALANCE")
        qty = _parse_number(qty_text)
        
        print(f"   [DEBUG] Batch {idx}: GODOWNNAME='{godown_name}', QTY_TEXT='{qty_text}', QTY={qty}")
        
        # Debug: print all child elements of this batch node
        print(f"   [DEBUG] Batch {idx} children: {[child.tag for child in batch]}")
        
        if godown_name and qty is not None and qty > 0:
            # Accumulate quantities if same godown appears multiple times
            if godown_name in godown_quantities:
                godown_quantities[godown_name] += qty
            else:
                godown_quantities[godown_name] = qty
            print(f"   [DEBUG] ✓ Added: {godown_name} = {qty}")
    
    # If no batch allocations but overall opening balance exists, use "Main Location"
    if not godown_quantities and overall_qty is not None and overall_qty > 0:
        godown_quantities["Main Location"] = overall_qty
        print(f"   [DEBUG] No batch allocations found, using Main Location with qty {overall_qty}")
    
    print(f"   [DEBUG] Final godown_quantities: {godown_quantities}")
    return godown_quantities


def _get_product_variant_id(odoo: OdooClient, template_id: int) -> Optional[int]:
    """
    Get the product.product variant ID from product.template ID.
    Usually templates have at least one variant.
    """
    try:
        template_data = odoo.read("product.template", [template_id], ["product_variant_ids"])
        if template_data and template_data[0].get("product_variant_ids"):
            variant_ids = template_data[0]["product_variant_ids"]
            if isinstance(variant_ids, list) and variant_ids:
                return variant_ids[0]
    except Exception:
        pass
    return None


def _create_stock_quants(
    odoo: OdooClient,
    store: MappingStore,
    product_variant_id: int,
    product_name: str,
    godown_quantities: Dict[str, float],
    company_id: Optional[int] = None,
) -> int:
    """
    Create stock.quant records for opening balance.
    Returns count of quants created.
    """
    created_count = 0
    
    print(f"\n   [STOCK] Processing stock for product: {product_name}")
    print(f"   [STOCK] Total locations with stock: {len(godown_quantities)}")
    
    for godown_name, quantity in godown_quantities.items():
        print(f"\n   [STOCK] Product: {product_name} | Location: {godown_name} | Qty: {quantity}")
        
        # Try to find location using mapping store first
        location_id: Optional[int] = None
        
        # Try to resolve from mapping store using godown name as key
        mapping = store.resolve("location", tally_record_ids=[godown_name])
        if mapping and mapping.get("odoo_model") == "stock.location":
            location_id = mapping.get("odoo_id")
            print(f"   [STOCK] ✓ Resolved location from mapping: {godown_name} -> Odoo ID {location_id}")
        
        # If not found in mapping, try searching by exact name match
        if not location_id:
            loc_ids = odoo.search("stock.location", [["name", "=", godown_name], ["usage", "=", "internal"]], limit=1)
            if loc_ids:
                location_id = loc_ids[0]
                print(f"   [STOCK] ✓ Found location by name search: {godown_name} -> Odoo ID {location_id}")
        
        # Fallback to default stock location
        if not location_id:
            print(f"   [STOCK] ! Location '{godown_name}' not found in mapping or Odoo, using warehouse default")
            wh_ids = odoo.search("stock.warehouse", [], limit=1)
            if wh_ids:
                wh_data = odoo.read("stock.warehouse", wh_ids, ["lot_stock_id"])
                if wh_data and wh_data[0].get("lot_stock_id"):
                    lot = wh_data[0]["lot_stock_id"]
                    location_id = lot[0] if isinstance(lot, (list, tuple)) else lot
                    print(f"   [STOCK] Using warehouse location ID: {location_id}")
        
        if not location_id:
            print(f"   [STOCK] !! Could not resolve location for godown '{godown_name}', skipping")
            continue
        
        # Check if quant already exists
        existing_quants = odoo.search(
            "stock.quant",
            [["product_id", "=", product_variant_id], ["location_id", "=", location_id]],
            limit=1
        )
        
        try:
            quant_id = None
            if existing_quants:
                # Update existing quant
                quant_id = existing_quants[0]
                odoo.write("stock.quant", [quant_id], {
                    "inventory_quantity": quantity,
                })
                print(f"   [STOCK] ~~ Updated stock.quant ID {quant_id} for location '{godown_name}' with qty {quantity}")
            else:
                # Create new quant
                quant_id = odoo.create("stock.quant", {
                    "product_id": product_variant_id,
                    "location_id": location_id,
                    "inventory_quantity": quantity,
                })
                created_count += 1
                print(f"   [STOCK] ++ Created stock.quant ID {quant_id} for location '{godown_name}' with qty {quantity}")
            
            # Apply the inventory adjustment to make it effective
            if quant_id:
                try:
                    # Pass company context to avoid multi-company AccessError on product.product
                    if company_id:
                        odoo.execute_kw_with_company(
                            "stock.quant", "action_apply_inventory", [[quant_id]], {},
                            company_id=company_id
                        )
                    else:
                        odoo.execute_kw("stock.quant", "action_apply_inventory", [[quant_id]], {})
                    print(f"   [STOCK] ✓ Applied inventory adjustment for quant ID {quant_id}")
                except Exception as apply_error:
                    print(f"   [STOCK] ! Could not apply inventory for quant {quant_id}: {apply_error}")
                    # Try alternative: set inventory_quantity_set flag
                    try:
                        odoo.write("stock.quant", [quant_id], {"inventory_quantity_set": True})
                    except:
                        pass
                        
        except Exception as e:
            print(f"   [STOCK] XX Error creating/updating stock.quant for '{godown_name}': {e}")
    
    return created_count



def _map_supply_to_odoo_type(type_of_supply: str, has_opening_balance: bool = False) -> Tuple[str, bool]:
    """
    Map Tally type of supply to Odoo product type and is_storable flag.
    Returns: (product_type, is_storable)
    """
    tos = (type_of_supply or "").strip().lower()

    # Goods/Consumable products should have inventory tracking enabled
    if tos in ("goods",):
        return "consu", True    # Storable product with inventory tracking

    if tos in ("service", "services"):
        return "service", False    # Non-storable, no inventory tracking

    # Default fallback: treat as consumable with inventory tracking
    return "consu", True


def _prepare_product_values(
    name: str,
    category_id: Optional[int],
    uom_id: Optional[int],
    sale_price: Optional[float],
    hsn: str,
    description: str,
    sale_tax: Optional[int],
    purchase_tax: Optional[int],
    product_type: str,
    is_storable: bool = False,
) -> Dict[str, Any]:
    return {
        "name": name,
        "type": product_type,
        "list_price": sale_price or 0.0,
        "standard_price": sale_price or 0.0,
        "categ_id": category_id or False,
        "uom_id": uom_id or False,
        "l10n_in_hsn_code": hsn or False,
        "description": description or False,
        "taxes_id": [(6, 0, [sale_tax])] if sale_tax else [],
        "supplier_taxes_id": [(6, 0, [purchase_tax])] if purchase_tax else [],
        "is_storable": is_storable,
        "invoice_policy": "delivery",
        "company_id": 10,  # Share product across all companies (multi-company support)
    }


def sync_products(tally: TallyClient, odoo: OdooClient, store: MappingStore, tally_company: Optional[str] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    root = tally.fetch_stockitems(company_name=tally_company)
    odoo.authenticate()
    ctx = _prepare_lookup_context()
    created, updated, skipped = 0, 0, 0

    for stock in root.findall(".//STOCKITEM"):
        payload = ET.tostring(stock, encoding="unicode", method="xml")
        name = stock.get("NAME") or _get_text(stock, "LANGUAGENAME.LIST/NAME.LIST/NAME")
        if not name:
            continue

        guid = _get_text(stock, "GUID") or ""
        master_id = _get_text(stock, "MASTERID") or ""

        # Resolve existing Odoo product ID (via mapping or name search)
        product_id: Optional[int] = None
        mapping = store.resolve("product", tally_guid=guid, tally_master_id=master_id)
        if mapping and mapping.get("odoo_model") == "product.template":
            candidate = mapping.get("odoo_id")
            if candidate and isinstance(candidate, int):
                exists_ids = odoo.search("product.template", [["id", "=", candidate]], limit=1)
                if exists_ids:
                    product_id = candidate

        if not product_id:
            existing_by_name = odoo.search("product.template", [["name", "=", name]], limit=1)
            if existing_by_name:
                product_id = existing_by_name[0]
                # Save mapping for future syncs
                mapping_key = guid or master_id or name
                if mapping_key:
                    store.upsert("product", mapping_key, "product.template", product_id,
                                 tally_master_id=master_id, tally_record_id=guid or master_id)

        # Parse opening balance and godown quantities
        godown_quantities = _parse_opening_balance(stock)
        has_opening_balance = bool(godown_quantities)
        total_opening_qty = sum(godown_quantities.values()) if godown_quantities else 0
        print(f"   i Opening balance: {total_opening_qty} across {len(godown_quantities)} location(s)")

        # Read type from tally
        type_of_supply = _get_text(stock, "GSTTYPEOFSUPPLY")
        print(f"   i TYPE OF SUPPLY from Tally: {type_of_supply}")

        product_type, is_storable = _map_supply_to_odoo_type(type_of_supply, has_opening_balance)
        print(f"   i Odoo product type selected: {product_type}, is_storable: {is_storable}")

        base_uom = _get_text(stock, "BASEUNITS") or _derive_unit_from_rate(_get_text(stock, "OPENINGRATE")) or "Unit(s)"
        sale_price = _parse_price(_get_text(stock, "OPENINGRATE"))
        hsn_code = _get_text(stock, ".//HSNDETAILS.LIST/HSNCODE")
        description = _get_text(stock, ".//HSNDETAILS.LIST/HSN")
        category_name_from_tally = _get_text(stock, "PARENT")
        category_id = _ensure_category(odoo, ctx, category_name_from_tally)
        uom_id = _ensure_uom(odoo, ctx, base_uom)
        gst_rate = _extract_gst_rate(stock)
        sale_tax = _ensure_tax(odoo, ctx, gst_rate, "sale", company_id=odoo_company_id)
        purchase_tax = _ensure_tax(odoo, ctx, gst_rate, "purchase", company_id=odoo_company_id)

        if not uom_id:
            store.dead_letter("product", guid or master_id or name, "Missing default UoM", payload)
            continue

        values = _prepare_product_values(
            name, category_id, uom_id, sale_price, hsn_code, description, sale_tax, purchase_tax, product_type, is_storable
        )
        print(f"   >> Prepared values for Odoo: {values}")

        try:
            product_id = odoo.create("product.template", values, company_id=odoo_company_id if odoo_company_id else None)
            created += 1
            print(f"   ++ Created new product ID {product_id}")

            # Set taxes explicitly on newly created products
            print(f"   [TAX] gst_rate={gst_rate} sale_tax_id={sale_tax} purchase_tax_id={purchase_tax}")
            if sale_tax and product_id:
                try:
                    odoo.write("product.template", [product_id], {
                        "taxes_id": [(6, 0, [sale_tax])]
                    }, company_id=odoo_company_id if odoo_company_id else None)
                    print(f"   [TAX] Set taxes_id = {sale_tax} on product {product_id}")
                except Exception as tax_err:
                    print(f"   [TAX] !! Failed to set taxes_id: {tax_err}")

            if purchase_tax and product_id:
                try:
                    odoo.write("product.template", [product_id], {
                        "supplier_taxes_id": [(6, 0, [purchase_tax])]
                    }, company_id=odoo_company_id if odoo_company_id else None)
                    print(f"   [TAX] Set supplier_taxes_id = {purchase_tax} on product {product_id}")
                except Exception as tax_err:
                    print(f"   [TAX] !! Failed to set supplier_taxes_id: {tax_err}")

            mapping_key = guid or master_id or name
            if mapping_key and product_id:
                store.upsert(
                    "product",
                    mapping_key,
                    "product.template",
                    product_id,
                    tally_master_id=master_id,
                    tally_record_id=guid or master_id
                )
                print(f"   [] Updated mapping in SQLite: {mapping_key} -> {product_id}")

            # Create stock quants if there's opening balance
            if godown_quantities and product_id:
                variant_id = _get_product_variant_id(odoo, product_id)
                if variant_id:
                    quants_created = _create_stock_quants(odoo, store, variant_id, name, godown_quantities, company_id=odoo_company_id)
                    print(f"   [STOCK] Created/updated {quants_created} stock quant(s) for opening balance")
                else:
                    print(f"   !! Could not get product variant ID for template {product_id}, skipping stock quants")

        except Exception as exc:
            store.dead_letter("product", guid or master_id or name, str(exc), payload)
            print(f"   XX Error while syncing {name}: {exc}")

    print(f"\n## Product sync completed -> Created: {created}, Updated: {updated}, Skipped: {skipped}")
    return created, skipped
