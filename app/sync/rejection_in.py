import re
import logging
from datetime import datetime
from typing import Tuple, List, Optional, Dict, Any

from ..tally_client import TallyClient
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore
from ..models import AppConfig
from .date_utils import convert_date_to_tally_format


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _txt(node, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None else ""


def _first_text(node, paths):
    """Return first non-empty text for any element name in paths.

    Searches the whole subtree (descendants) of `node` and matches element
    tag names case-insensitively. This is more robust than `find()` because
    Tally installations vary in element nesting and case.
    """
    candidates = [p.upper() for p in paths]
    for elem in node.iter():
        tag = elem.tag
        # strip namespace if present
        if isinstance(tag, str) and '}' in tag:
            tag = tag.split('}', 1)[1]
        if not isinstance(tag, str):
            continue
        if tag.upper() in candidates:
            return (elem.text or "").strip()
    return ""


def _parse_qty(val: str) -> float:
    if not val:
        return 0.0
    try:
        s = str(val).strip()
        # Remove common thousands separators
        s = s.replace(",", "")
        # Find the first numeric-like token (handles values like '12.00 NOS')
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        if not m:
            return 0.0
        return float(m.group(0))
    except Exception:
        return 0.0


def _resolve_variant_id(odoo: OdooClient, prod_name: str) -> Optional[int]:
    product_ids = odoo.search("product.product", [["name", "=", prod_name]], limit=1)
    if not product_ids:
        product_ids = odoo.search("product.product", [["name", "ilike", prod_name]], limit=1)
    if product_ids:
        return product_ids[0]

    tmpl_ids = odoo.search("product.template", [["name", "=", prod_name]], limit=1)
    if not tmpl_ids:
        tmpl_ids = odoo.search("product.template", [["name", "ilike", prod_name]], limit=1)
    if not tmpl_ids:
        try:
            tmpl_id = odoo.create(
                "product.template",
                {
                    "name": prod_name,
                    "detailed_type": "product",
                    "sale_ok": True,
                    "purchase_ok": True,
                },
            )
            tmpl_ids = [tmpl_id]
        except Exception:
            return None

    variant_data = odoo.read("product.template", tmpl_ids, ["product_variant_id"]) or []
    if not variant_data:
        return None
    variant_field = variant_data[0].get("product_variant_id")
    if isinstance(variant_field, (list, tuple)) and variant_field:
        return variant_field[0]
    if isinstance(variant_field, int):
        return variant_field
    return None


def _resolve_partner_id(odoo: OdooClient, partner_key: str) -> Optional[int]:
    if not partner_key:
        return None
    found = odoo.search("res.partner", [["name", "=", partner_key]], limit=1)
    if not found:
        found = odoo.search("res.partner", [["name", "ilike", partner_key]], limit=1)
    if found:
        return found[0]
    try:
        return odoo.create("res.partner", {"name": partner_key})
    except Exception:
        return None


def _get_picking_type(odoo: OdooClient, code: str, odoo_company_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    # Search for picking type within the target company context
    search_domain = [["code", "=", code]]
    if odoo_company_id:
        pt_ids = odoo.execute_kw_with_company(
            "stock.picking.type", "search", [search_domain], 
            {"limit": 1}, 
            company_id=odoo_company_id
        )
    else:
        pt_ids = odoo.search("stock.picking.type", search_domain, limit=1)
    
    if not pt_ids:
        return None
    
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
    sale_line_id: Optional[int] = None,
    odoo_version: int = 19,
    override_dest_id: Optional[int] = None
) -> Dict[str, Any]:
    prod = odoo.read("product.product", [variant_id], ["uom_id", "display_name"]) or [{}]
    uom_id = None
    product_name = prod[0].get("display_name", "Product") if prod else "Product"
    u = prod[0].get("uom_id")
    if isinstance(u, (list, tuple)) and u:
        uom_id = u[0]
    elif isinstance(u, int):
        uom_id = u
    
    # Use override_dest_id if provided (for detailed location mapping in returns)
    actual_dest_id = override_dest_id if override_dest_id is not None else dest_id
    
    if override_dest_id is not None:
        logger.debug(f"Building move for product {variant_id}: using override_dest_id={override_dest_id} instead of dest_id={dest_id}")
    
    mv = {
        "product_id": variant_id,
        "product_uom": uom_id,
        "product_uom_qty": qty,
        "location_id": src_id,
        "location_dest_id": actual_dest_id,
    }
    # Only include 'name' field for Odoo 17/18 (required), not for Odoo 19
    if odoo_version in (17, 18):
        mv["name"] = product_name
    if sale_line_id:
        # attach sale line to the move so Odoo computes delivered quantities on the sale order
        mv["sale_line_id"] = sale_line_id
    return mv


def _extract_picking_id_from_response(odoo: OdooClient, res: Any, original_picking_id: Optional[int] = None) -> Optional[int]:
    def _is_valid_picking(candidate: Any) -> bool:
        try:
            if not isinstance(candidate, int):
                return False
            found = odoo.search("stock.picking", [["id", "=", candidate]], limit=1)
            return bool(found)
        except Exception:
            return False

    # direct int
    if isinstance(res, int) and _is_valid_picking(res):
        return res

    # common top-level dict keys
    if isinstance(res, dict):
        for key in ("res_id", "resId", "resid"):
            val = res.get(key)
            if isinstance(val, int) and _is_valid_picking(val):
                return val
        ctx = res.get("context") or res.get("params") or {}
        if isinstance(ctx, dict):
            for key in ("active_id", "res_id", "activeId"):
                val = ctx.get(key)
                if isinstance(val, int) and _is_valid_picking(val):
                    return val
            for key in ("active_ids", "activeIds", "activeIDs", "default_pickings"):
                val = ctx.get(key)
                if isinstance(val, (list, tuple)) and val:
                    for cid in val:
                        if isinstance(cid, int) and _is_valid_picking(cid):
                            return cid
        domain = res.get("domain")
        if isinstance(domain, (list, tuple)):
            for item in domain:
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    if item[0] == "id" and item[1] in ("in", "="):
                        cand = item[2]
                        if isinstance(cand, int) and _is_valid_picking(cand):
                            return cand
                        if isinstance(cand, (list, tuple)):
                            for cid in cand:
                                if isinstance(cid, int) and _is_valid_picking(cid):
                                    return cid

    # if it's a list, see if there is an int in it
    if isinstance(res, (list, tuple)) and res:
        for el in res:
            if isinstance(el, int) and _is_valid_picking(el):
                return el
            if isinstance(el, dict):
                found = _extract_picking_id_from_response(odoo, el, original_picking_id)
                if found:
                    return found

    # deep search
    candidates = []

    def _collect_ints(obj):
        if isinstance(obj, int):
            candidates.append(obj)
        elif isinstance(obj, (list, tuple)):
            for x in obj:
                _collect_ints(x)
        elif isinstance(obj, dict):
            for x in obj.values():
                _collect_ints(x)

    try:
        _collect_ints(res)
        for c in candidates:
            if _is_valid_picking(c):
                return c
    except Exception:
        pass

    # try discovering by origin
    if original_picking_id:
        try:
            orig = odoo.read("stock.picking", [original_picking_id], ["origin"]) or []
            orig_origin = orig[0].get("origin") if orig else None
            if orig_origin:
                cand = odoo.search("stock.picking", [["origin", "ilike", orig_origin]], limit=5)
                if cand:
                    for cid in cand:
                        if cid != original_picking_id and _is_valid_picking(cid):
                            return cid
        except Exception:
            pass

    return None


def _link_return_pickings(odoo: OdooClient, original_picking_id: int, return_picking_id: int) -> None:
    """Attempt to create an explicit link between the original picking and the return.

    Different Odoo installations store this link under different field names. Try a
    set of likely candidate field names on the original picking and on the return
    picking. Additionally, link stock moves between original and return pickings
    via origin_returned_move_id and returned_move_ids fields (critical for Odoo 18).
    """
    picking_linked = False
    
    # Odoo 18 and 19 specific field names for picking-level linkages
    candidates_on_original = [
        "return_picking_id",
        "returned_picking_ids",
        "return_ids",
        "returned_moves",
        "return_picking_ids",
        "returned_picking_id",
        "backorder_ids",  # Sometimes returns are treated as backorders
    ]
    candidates_on_return = [
        "original_picking_id",
        "origin_return_id",
        "return_origin_id",
        "backorder_id",
    ]

    # Try writing to original picking (either as m2o or add to m2m/one2many)
    for fname in candidates_on_original:
        try:
            # attempt to add as relation (4, id) if it's a one2many/m2m
            try:
                odoo.write("stock.picking", [original_picking_id], {fname: [(4, return_picking_id)]})
                logger.info(f"Linked return {return_picking_id} to original {original_picking_id} via {fname} (added)")
                picking_linked = True
                break
            except Exception:
                # try as many2one
                odoo.write("stock.picking", [original_picking_id], {fname: return_picking_id})
                logger.info(f"Linked return {return_picking_id} to original {original_picking_id} via {fname} (m2o)")
                picking_linked = True
                break
        except Exception as e:
            logger.debug(f"Link field {fname} not present or write failed: {e}")

    # Try writing back on the return picking to reference original
    if not picking_linked:
        for fname in candidates_on_return:
            try:
                try:
                    odoo.write("stock.picking", [return_picking_id], {fname: [(4, original_picking_id)]})
                    logger.info(f"Linked original {original_picking_id} on return {return_picking_id} via {fname} (added)")
                    picking_linked = True
                    break
                except Exception:
                    odoo.write("stock.picking", [return_picking_id], {fname: original_picking_id})
                    logger.info(f"Linked original {original_picking_id} on return {return_picking_id} via {fname} (m2o)")
                    picking_linked = True
                    break
            except Exception as e:
                logger.debug(f"Return link field {fname} not present or write failed: {e}")

    if not picking_linked:
        logger.info(f"No explicit return linkage fields found to link original {original_picking_id} and return {return_picking_id}")
    
    # CRITICAL for Odoo 18: Link stock moves between original and return pickings
    # This ensures delivered/received quantities are properly adjusted
    try:
        # Read original picking's moves
        orig_data = odoo.read("stock.picking", [original_picking_id], ["move_ids"]) or [{}]
        orig_move_ids = orig_data[0].get("move_ids", []) if orig_data else []
        
        # Read return picking's moves
        return_data = odoo.read("stock.picking", [return_picking_id], ["move_ids"]) or [{}]
        return_move_ids = return_data[0].get("move_ids", []) if return_data else []
        
        if orig_move_ids and return_move_ids:
            # Read move details to match by product
            orig_moves = odoo.read("stock.move", orig_move_ids, ["id", "product_id", "sale_line_id", "purchase_line_id"]) or []
            return_moves = odoo.read("stock.move", return_move_ids, ["id", "product_id"]) or []
            
            # Create a map of product_id -> original move for matching
            orig_move_map = {}
            for move in orig_moves:
                prod_field = move.get("product_id")
                if isinstance(prod_field, (list, tuple)) and prod_field:
                    product_id = prod_field[0]
                elif isinstance(prod_field, int):
                    product_id = prod_field
                else:
                    continue
                orig_move_map[product_id] = move
            
            # Link each return move to its corresponding original move
            moves_linked = 0
            for return_move in return_moves:
                ret_prod_field = return_move.get("product_id")
                if isinstance(ret_prod_field, (list, tuple)) and ret_prod_field:
                    ret_product_id = ret_prod_field[0]
                elif isinstance(ret_prod_field, int):
                    ret_product_id = ret_prod_field
                else:
                    continue
                
                # Find matching original move
                orig_move = orig_move_map.get(ret_product_id)
                if not orig_move:
                    continue
                
                orig_move_id = orig_move.get("id")
                return_move_id = return_move.get("id")
                
                # Link return move to original move via origin_returned_move_id
                try:
                    # Set both origin_returned_move_id and to_refund
                    # to_refund=True tells Odoo to reduce the delivered quantity
                    odoo.write("stock.move", [return_move_id], {
                        "origin_returned_move_id": orig_move_id,
                        "to_refund": True
                    })
                    logger.info(f"Linked return move {return_move_id} to original move {orig_move_id} via origin_returned_move_id and set to_refund=True")
                    
                    # Verify the link was set
                    verify = odoo.read("stock.move", [return_move_id], ["origin_returned_move_id", "to_refund", "state"])
                    if verify and verify[0].get("origin_returned_move_id"):
                        logger.info(f"✓ Verified: origin_returned_move_id={verify[0]['origin_returned_move_id']}, to_refund={verify[0].get('to_refund')}, state={verify[0].get('state')}")
                    else:
                        logger.warning(f"✗ Failed to set origin_returned_move_id on move {return_move_id} (state: {verify[0].get('state') if verify else 'unknown'})")
                    
                    moves_linked += 1
                except Exception as e:
                    logger.debug(f"Failed to set origin_returned_move_id on return move {return_move_id}: {e}")
                
                # Link original move to return move via returned_move_ids (reverse relationship)
                try:
                    odoo.write("stock.move", [orig_move_id], {"returned_move_ids": [(4, return_move_id)]})
                    logger.info(f"Linked original move {orig_move_id} to return move {return_move_id} via returned_move_ids")
                except Exception as e:
                    logger.debug(f"Failed to add to returned_move_ids on original move {orig_move_id}: {e}")
                
                # Ensure sale_line_id or purchase_line_id is propagated to return move
                sale_line_field = orig_move.get("sale_line_id")
                purchase_line_field = orig_move.get("purchase_line_id")
                
                if sale_line_field:
                    sale_line_id = sale_line_field[0] if isinstance(sale_line_field, (list, tuple)) and sale_line_field else (sale_line_field if isinstance(sale_line_field, int) else None)
                    if sale_line_id:
                        try:
                            odoo.write("stock.move", [return_move_id], {"sale_line_id": sale_line_id})
                            logger.info(f"Propagated sale_line_id {sale_line_id} to return move {return_move_id}")
                        except Exception as e:
                            logger.debug(f"Failed to set sale_line_id on return move {return_move_id}: {e}")
                
                if purchase_line_field:
                    purchase_line_id = purchase_line_field[0] if isinstance(purchase_line_field, (list, tuple)) and purchase_line_field else (purchase_line_field if isinstance(purchase_line_field, int) else None)
                    if purchase_line_id:
                        try:
                            odoo.write("stock.move", [return_move_id], {"purchase_line_id": purchase_line_id})
                            logger.info(f"Propagated purchase_line_id {purchase_line_id} to return move {return_move_id}")
                        except Exception as e:
                            logger.debug(f"Failed to set purchase_line_id on return move {return_move_id}: {e}")
            
            logger.info(f"Successfully linked {moves_linked} stock moves between original {original_picking_id} and return {return_picking_id}")
            
            # CRITICAL for Odoo 18: Trigger recomputation of delivered/received quantities on order lines
            # After linking moves, we need to tell Odoo to recalculate the quantities
            if moves_linked > 0:
                try:
                    # Collect all sale_line_ids and purchase_line_ids that were affected
                    affected_sale_lines = set()
                    affected_purchase_lines = set()
                    
                    for move in orig_moves:
                        sale_field = move.get("sale_line_id")
                        purchase_field = move.get("purchase_line_id")
                        
                        if sale_field:
                            line_id = sale_field[0] if isinstance(sale_field, (list, tuple)) and sale_field else (sale_field if isinstance(sale_field, int) else None)
                            if line_id:
                                affected_sale_lines.add(line_id)
                        
                        if purchase_field:
                            line_id = purchase_field[0] if isinstance(purchase_field, (list, tuple)) and purchase_field else (purchase_field if isinstance(purchase_field, int) else None)
                            if line_id:
                                affected_purchase_lines.add(line_id)
                    
                    # Recompute delivered quantities on sale order lines
                    if affected_sale_lines:
                        try:
                            logger.info(f"Recomputing delivered quantities for {len(affected_sale_lines)} sale order lines")
                            
                            # Collect the sale orders that need recomputation
                            affected_sale_orders = set()
                            
                            for line_id in affected_sale_lines:
                                try:
                                    # Read the sale order ID from the line
                                    line_data = odoo.read("sale.order.line", [line_id], ["order_id", "qty_delivered"])
                                    if line_data and line_data[0].get("order_id"):
                                        order_field = line_data[0]["order_id"]
                                        order_id = order_field[0] if isinstance(order_field, (list, tuple)) and order_field else (order_field if isinstance(order_field, int) else None)
                                        if order_id:
                                            affected_sale_orders.add(order_id)
                                        
                                        logger.info(f"Sale line {line_id} current qty_delivered: {line_data[0].get('qty_delivered')}")
                                    
                                    # Try multiple approaches to trigger recomputation
                                    # Approach 1: Write empty dict
                                    odoo.write("sale.order.line", [line_id], {})
                                    
                                    # Approach 2: Try to call compute method directly
                                    try:
                                        odoo.execute_kw("sale.order.line", "_compute_qty_delivered", [[line_id]])
                                        logger.debug(f"Called _compute_qty_delivered on sale line {line_id}")
                                    except:
                                        pass  # Method might not exist or might not be callable
                                    
                                    # Read back to see if it changed
                                    line_data_after = odoo.read("sale.order.line", [line_id], ["qty_delivered"])
                                    if line_data_after:
                                        logger.info(f"Sale line {line_id} after recompute qty_delivered: {line_data_after[0].get('qty_delivered')}")
                                    
                                    logger.debug(f"Triggered recompute on sale line {line_id}")
                                except Exception as e:
                                    logger.debug(f"Failed to trigger recompute on sale line {line_id}: {e}")
                            
                            # Also trigger recomputation on the sale orders themselves
                            # This ensures the delivery count smart button is updated
                            for order_id in affected_sale_orders:
                                try:
                                    odoo.write("sale.order", [order_id], {})
                                    logger.info(f"Triggered recompute on sale order {order_id}")
                                except Exception as e:
                                    logger.debug(f"Failed to trigger recompute on sale order {order_id}: {e}")
                                    
                        except Exception as e:
                            logger.debug(f"Failed to recompute sale order line quantities: {e}")
                    
                    # Recompute received quantities on purchase order lines
                    if affected_purchase_lines:
                        try:
                            logger.info(f"Recomputing received quantities for {len(affected_purchase_lines)} purchase order lines")
                            for line_id in affected_purchase_lines:
                                try:
                                    # Read and write back to trigger compute methods
                                    odoo.write("purchase.order.line", [line_id], {})
                                except Exception as e:
                                    logger.debug(f"Failed to trigger recompute on purchase line {line_id}: {e}")
                        except Exception as e:
                            logger.debug(f"Failed to recompute purchase order line quantities: {e}")
                    
                    logger.info(f"Triggered quantity recomputation for {len(affected_sale_lines)} sale lines and {len(affected_purchase_lines)} purchase lines")
                except Exception as e:
                    logger.warning(f"Failed to trigger quantity recomputation: {e}")
        else:
            logger.warning(f"Could not link stock moves: original has {len(orig_move_ids)} moves, return has {len(return_move_ids)} moves")
    except Exception as e:
        logger.error(f"Failed to link stock moves between pickings: {e}", exc_info=True)
def _handle_rejection_in_logic(
    odoo: OdooClient,
    partner_id: int,
    tracking_no: str,
    order_no: str,
    inventory_entries: List[Dict[str, Any]],
    store: MappingStore,
    guid: str,
    vno: str,
    picking_code: str = "incoming",
    odoo_version: int = 19,
    odoo_company_id: Optional[int] = None
) -> Tuple[int, int]:

    created, updated = 0, 0

    try:
        logger.info(
            f"Handling rejection in for partner {partner_id}, tracking_no: {tracking_no}, order_no: {order_no}, picking_code={picking_code}"
        )

        # Get the picking type (incoming/outgoing as requested)
        pt = _get_picking_type(odoo, picking_code, odoo_company_id)
        if not pt:
            store.dead_letter("rejection_in", guid or vno, f"No picking type for code '{picking_code}'")
            return (0, 0)

        src = pt.get("default_location_src_id")
        dest = pt.get("default_location_dest_id")
        
        # For Rejection In: Source should be customer location, destination should be warehouse
        # Get partner's customer location (property_stock_customer)
        try:
            partner_data = odoo.read("res.partner", [partner_id], ["property_stock_customer"]) or [{}]
            customer_loc = partner_data[0].get("property_stock_customer") if partner_data else None
            if customer_loc:
                if isinstance(customer_loc, (list, tuple)) and customer_loc:
                    src_id = customer_loc[0]
                    logger.info(f"Using partner's customer location {src_id} as source for Rejection In")
                elif isinstance(customer_loc, int):
                    src_id = customer_loc
                    logger.info(f"Using partner's customer location {src_id} as source for Rejection In")
                else:
                    # Fallback to picking type default if partner location not found
                    src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
                    logger.warning(f"Partner customer location not found, using picking type default source {src_id}")
            else:
                # Fallback to picking type default
                src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
                logger.warning(f"Partner has no customer location, using picking type default source {src_id}")
        except Exception as e:
            logger.warning(f"Failed to fetch partner customer location: {e}, using picking type default")
            src_id = src[0] if isinstance(src, (list, tuple)) and src else (src if isinstance(src, int) else None)
        
        # Destination is warehouse (picking type default)
        dest_id = dest[0] if isinstance(dest, (list, tuple)) and dest else (dest if isinstance(dest, int) else None)

        logger.info(f"Initial locations set: src_id={src_id} (should be customer location), dest_id={dest_id} (should be warehouse)")

        if not (src_id and dest_id):
            store.dead_letter(
                "rejection_in",
                guid or vno,
                f"Picking type '{picking_code}' has no default locations",
            )
            return (0, 0)

        # Build move lines
        moves = []
        for entry in inventory_entries:
            moves.append(_build_move_line(odoo, entry["product_id"], entry["quantity"], src_id, dest_id, odoo_version=odoo_version))

        if not moves:
            store.dead_letter("rejection_in", guid or vno, "No valid lines")
            return (0, 0)

        # If order_no references an existing delivery in Odoo, prefer using
        # the stock return wizard on that delivery rather than creating a
        # separate incoming picking. This ties the return to the original
        # delivery and uses Odoo's return flow.
        # Skip if order_no is a placeholder value like "Not Applicable"
        if order_no and order_no.lower() not in ("not applicable", "n/a", "na", "none", ""):
            try:
                found = odoo.search("stock.picking", [["x_studio_delivery_ref_no", "=", order_no]], limit=1)
                if not found:
                    found = odoo.search("stock.picking", [["x_studio_delivery_ref_no", "ilike", order_no]], limit=1)
                if found:
                    original_picking_id = found[0]
                    # Ensure the original delivery is validated (done) before creating a return
                    try:
                        orig_state = None
                        orig_read = odoo.read("stock.picking", [original_picking_id], ["state"]) or []
                        if orig_read:
                            orig_state = orig_read[0].get("state")
                        if orig_state != "done":
                            # try to validate the delivery; many installations use button_validate
                            validated_orig = False
                            for method in ("button_validate", "action_validate"):
                                try:
                                    odoo.execute_kw("stock.picking", method, [[original_picking_id]])
                                    validated_orig = True
                                    logger.info(f"Validated original delivery {original_picking_id} using {method}")
                                    break
                                except Exception:
                                    continue
                            if not validated_orig:
                                logger.info(f"Could not auto-validate original delivery {original_picking_id}; proceeding to attempt return wizard anyway")
                    except Exception as e:
                        logger.error(f"Failed checking/validating original delivery {original_picking_id}: {e}", exc_info=True)
                    # Read original move lines to map product -> move id and uom
                    orig = odoo.read("stock.picking", [original_picking_id], ["move_ids"]) or [{}]
                    orig_move_ids = orig[0].get("move_ids", []) if orig else []
                    if not orig_move_ids:
                        store.dead_letter("rejection_in", original_picking_id, "Original delivery has no moves")
                    else:
                        move_rows = odoo.read("stock.move", orig_move_ids, ["id", "product_id", "product_uom", "product_uom_qty", "sale_line_id"]) or []
                        # preload product display names for fallback matching
                        prod_ids_to_read = []
                        for m in move_rows:
                            prod_field = m.get("product_id")
                            if isinstance(prod_field, (list, tuple)) and prod_field:
                                prod_ids_to_read.append(prod_field[0])
                            elif isinstance(prod_field, int):
                                prod_ids_to_read.append(prod_field)
                        inv_prod_ids = [entry["product_id"] for entry in inventory_entries]
                        all_prod_ids = list({*prod_ids_to_read, *inv_prod_ids})
                        prod_names = {}
                        if all_prod_ids:
                            try:
                                prod_data = odoo.read("product.product", all_prod_ids, ["display_name"]) or []
                                for pd in prod_data:
                                    pid_val = pd.get("id")
                                    name = pd.get("display_name") or ""
                                    prod_names[pid_val] = (name or "").strip().lower()
                            except Exception:
                                prod_names = {}
                        # Build product_return_moves for the wizard
                        product_return_moves = []
                        # map product -> sale_line_id for creating programmatic return moves
                        prod_sale_line_map = {}
                        for m in move_rows:
                            prod_field = m.get("product_id")
                            mid = prod_field[0] if isinstance(prod_field, (list, tuple)) and prod_field else (prod_field if isinstance(prod_field, int) else None)
                            sale_field = m.get("sale_line_id")
                            sale_line_id = None
                            if isinstance(sale_field, (list, tuple)) and sale_field:
                                sale_line_id = sale_field[0]
                            elif isinstance(sale_field, int):
                                sale_line_id = sale_field
                            if mid:
                                prod_sale_line_map[mid] = sale_line_id
                        for entry in inventory_entries:
                            pid = entry["product_id"]
                            qty = entry["quantity"]
                            # find a matching move by product id
                            mv = None
                            for m in move_rows:
                                prod_field = m.get("product_id")
                                prod_id = prod_field[0] if isinstance(prod_field, (list, tuple)) and prod_field else (prod_field if isinstance(prod_field, int) else None)
                                if prod_id == pid:
                                    mv = m
                                    break
                            # fallback: match by product display_name (case-insensitive)
                            if not mv and prod_names:
                                target_name = prod_names.get(pid, "")
                                if target_name:
                                    for m in move_rows:
                                        prod_field = m.get("product_id")
                                        mid = prod_field[0] if isinstance(prod_field, (list, tuple)) and prod_field else (prod_field if isinstance(prod_field, int) else None)
                                        mname = prod_names.get(mid, "")
                                        if mname and target_name and target_name == mname:
                                            mv = m
                                            break
                            if not mv:
                                continue
                            move_id = mv.get("id")
                            uom = mv.get("product_uom")
                            if isinstance(uom, (list, tuple)) and uom:
                                uom_id = uom[0]
                            elif isinstance(uom, int):
                                uom_id = uom
                            else:
                                uom_id = None
                            # limit qty to original move qty when available
                            orig_qty = mv.get("product_uom_qty") or qty
                            use_qty = min(qty, orig_qty) if orig_qty else qty
                            if use_qty <= 0:
                                continue
                            # Odoo 19's stock.return.picking.line expects 'product_uom_id' not 'product_uom'
                            product_return_moves.append((0, 0, {"move_id": move_id, "product_id": pid, "quantity": use_qty, "product_uom_id": uom_id}))

                        if not product_return_moves:
                            logger.info(f"No product_return_moves built for original_picking_id={original_picking_id}; move_rows={len(move_rows)}; inventory_entries={inventory_entries}")
                            store.dead_letter("rejection_in", guid or vno, "No matching moves on original delivery for return")
                        else:
                            # Try a deterministic programmatic return creation first to avoid
                            # relying on the return wizard which varies across Odoo builds.
                            try:
                                logger.info(f"Attempting programmatic return creation for original_picking_id={original_picking_id}")
                                orig_data = odoo.read("stock.picking", [original_picking_id], ["location_id", "location_dest_id", "name", "move_ids", "sale_id"]) or [{}]
                                orig_loc = orig_data[0].get("location_id")
                                orig_dest = orig_data[0].get("location_dest_id")
                                orig_name = orig_data[0].get("name")
                                orig_sale_id = orig_data[0].get("sale_id")  # Get the sale order ID
                                orig_move_ids = orig_data[0].get("move_ids") or []
                                
                                # Build a map of product_id -> detailed source location from original delivery moves
                                product_location_map = {}
                                if orig_move_ids:
                                    logger.info(f"Reading {len(orig_move_ids)} original delivery moves to map detailed locations")
                                    try:
                                        orig_moves = odoo.read("stock.move", orig_move_ids, ["product_id", "location_id"]) or []
                                        for move in orig_moves:
                                            product_field = move.get("product_id")
                                            location_field = move.get("location_id")
                                            
                                            # Extract product_id
                                            if isinstance(product_field, (list, tuple)) and product_field:
                                                product_id = product_field[0]
                                            elif isinstance(product_field, int):
                                                product_id = product_field
                                            else:
                                                continue
                                            
                                            # Extract detailed source location_id
                                            if isinstance(location_field, (list, tuple)) and location_field:
                                                location_id = location_field[0]
                                            elif isinstance(location_field, int):
                                                location_id = location_field
                                            else:
                                                continue
                                            
                                            # Map product to its detailed source location (which becomes return destination)
                                            product_location_map[product_id] = location_id
                                            logger.info(f"Mapped product {product_id} to detailed location {location_id}")
                                    except Exception as e:
                                        logger.warning(f"Failed to read original move locations: {e}")
                                        product_location_map = {}
                                
                                logger.info(f"Product location map built with {len(product_location_map)} entries: {product_location_map}")
                                
                                # For programmatic return creation, we need to REVERSE the original delivery locations
                                # Original delivery: WH/Stock → Partners/Customers
                                # Return should be: Partners/Customers → WH/Stock
                                
                                orig_dest_id = orig_dest[0] if isinstance(orig_dest, (list, tuple)) and orig_dest else (orig_dest if isinstance(orig_dest, int) else None)
                                orig_loc_id = orig_loc[0] if isinstance(orig_loc, (list, tuple)) and orig_loc else (orig_loc if isinstance(orig_loc, int) else None)
                                
                                # For returns: source = original destination, destination = original source
                                return_src_id = orig_dest_id  # Customer location (where goods are coming FROM)
                                return_dest_id = orig_loc_id  # Warehouse location (where goods are going TO)
                                
                                # Fallback to the src_id and dest_id we set earlier if original picking locations not available
                                if not return_src_id:
                                    logger.warning("Original delivery destination not found, using src_id from picking type")
                                    return_src_id = src_id
                                if not return_dest_id:
                                    logger.warning("Original delivery source not found, using dest_id from picking type")
                                    return_dest_id = dest_id
                                
                                logger.info(f"Return locations: src={return_src_id} (from original dest), dest={return_dest_id} (from original src)")

                                fallback_moves = []
                                for entry in inventory_entries:
                                    # ensure we have valid src/dest for move lines
                                    sale_line = prod_sale_line_map.get(entry["product_id"])
                                    
                                    # Use detailed location from original move if available
                                    detailed_dest_id = product_location_map.get(entry["product_id"])
                                    if detailed_dest_id:
                                        logger.info(f"Using detailed destination location {detailed_dest_id} for product {entry['product_id']}")
                                    else:
                                        logger.info(f"No detailed location found for product {entry['product_id']}, using general return destination {return_dest_id}")
                                    
                                    fallback_moves.append(
                                        _build_move_line(
                                            odoo, entry["product_id"], entry["quantity"], return_src_id, return_dest_id, sale_line, odoo_version,
                                            override_dest_id=detailed_dest_id  # Pass detailed location if found
                                        )
                                    )

                                fb_vals = {
                                    "picking_type_id": pt.get("id"),
                                    "partner_id": partner_id,
                                    "location_id": return_src_id,
                                    "location_dest_id": return_dest_id,
                                    "origin": f"Return of {orig_name or original_picking_id}",
                                    "move_ids": [(0, 0, mv) for mv in fallback_moves],
                                }
                                
                                # Link return picking to the same Sale Order as the original delivery
                                if orig_sale_id:
                                    sale_id = orig_sale_id[0] if isinstance(orig_sale_id, (list, tuple)) and orig_sale_id else (orig_sale_id if isinstance(orig_sale_id, int) else None)
                                    if sale_id:
                                        fb_vals["sale_id"] = sale_id
                                        logger.info(f"Linking return picking to sale order {sale_id}")
                                
                                # Set company_id for programmatic return
                                if odoo_company_id:
                                    fb_vals["company_id"] = int(odoo_company_id)
                                    logger.info(f"Setting company_id={odoo_company_id} for programmatic return")
                                
                                # Log location details for debugging
                                logger.info(f"Programmatic return locations: src_id={return_src_id}, dest_id={return_dest_id}")
                                logger.info(f"Original delivery locations: location_id={orig_loc_id}, location_dest_id={orig_dest_id}")
                                logger.info(f"Picking type default locations: src={pt.get('default_location_src_id')}, dest={pt.get('default_location_dest_id')}")
                                
                                logger.debug(f"Programmatic fallback values: {fb_vals}")
                                new_fb_id = odoo.create("stock.picking", fb_vals, company_id=odoo_company_id if odoo_company_id else None)
                                logger.info(f"Created programmatic return picking id={new_fb_id}")
                                
                                # try to validate fallback return BEFORE linking
                                validated = False
                                for method in ("button_validate", "action_validate"):
                                    try:
                                        odoo.execute_kw("stock.picking", method, [[new_fb_id]])
                                        validated = True
                                        logger.info(f"Validated programmatic return picking {new_fb_id} using {method}")
                                        break
                                    except Exception as e:
                                        logger.info(f"Validation of programmatic return {new_fb_id} failed with {method}: {e}")
                                        continue
                                
                                # Link return to original AFTER validation (critical for Odoo 18)
                                try:
                                    _link_return_pickings(odoo, original_picking_id, new_fb_id)
                                except Exception as e:
                                    logger.error(f"Failed to link programmatic return {new_fb_id} to original {original_picking_id}: {e}", exc_info=True)
                                
                                created += 1
                                if not validated:
                                    store.dead_letter("rejection_in", new_fb_id, "Programmatic return created but failed to auto-validate; manual validation may be required")
                                key = guid or vno
                                if key and new_fb_id:
                                    store.upsert("rejection_in", key, "stock.picking", new_fb_id, tally_record_id=vno)
                                logger.info(f"Successfully created and upserted programmatic return picking {new_fb_id}, returning early to prevent duplicate")
                                return created, updated
                            except Exception as e:
                                logger.error(f"Programmatic return creation failed: {e}", exc_info=True)
                                # Fall through to attempting the wizard for compatibility if programmatic failed
                                # create the return wizard and execute it (compat fallback)
                                wizard_vals = {"picking_id": original_picking_id, "product_return_moves": product_return_moves}
                                try:
                                    logger.info(f"Creating stock.return.picking wizard for original_picking_id={original_picking_id} with {len(product_return_moves)} return lines")
                                    logger.debug(f"wizard_vals: {wizard_vals}")
                                    wiz_id = None
                                    try:
                                        # Use execute_kw_with_company to create wizard in correct company context
                                        if odoo_company_id:
                                            logger.info(f"Creating wizard with company context: {odoo_company_id}")
                                            wiz_id = odoo.execute_kw_with_company(
                                                "stock.return.picking",
                                                "create",
                                                [wizard_vals],
                                                {},
                                                company_id=odoo_company_id
                                            )
                                        else:
                                            wiz_id = odoo.create("stock.return.picking", wizard_vals)
                                        logger.info(f"Created return wizard id={wiz_id}")
                                    except Exception as e:
                                        logger.error(f"Failed to create stock.return.picking wizard: {e}", exc_info=True)
                                        # Try calling the picking-level helper which some customizations
                                        # expose directly on stock.picking (avoids creating the wizard)
                                        try:
                                            logger.info(f"Attempting stock.picking.action_create_returns for original {original_picking_id} after wizard create failed")
                                            res2 = odoo.execute_kw("stock.picking", "action_create_returns", [[original_picking_id]])
                                            logger.info(f"stock.picking.action_create_returns returned: {res2}")
                                            try:
                                                new_return_id = _extract_picking_id_from_response(odoo, res2, original_picking_id)
                                            except Exception:
                                                new_return_id = None
                                            if new_return_id:
                                                # validate and upsert
                                                validated = False
                                                for method in ("button_validate", "action_validate"):
                                                    try:
                                                        odoo.execute_kw("stock.picking", method, [[new_return_id]])
                                                        validated = True
                                                        logger.info(f"Validated return picking {new_return_id} using {method}")
                                                        break
                                                    except Exception:
                                                        continue
                                                if not validated:
                                                    store.dead_letter("rejection_in", new_return_id, "Failed to auto-validate return picking; manual validation may be required")
                                                key = guid or vno
                                                if key and new_return_id:
                                                    store.upsert("rejection_in", key, "stock.picking", new_return_id, tally_record_id=vno)
                                                    created += 1
                                                    return created, updated
                                        except Exception as e2:
                                            logger.info(f"stock.picking.action_create_returns call failed: {e2}", exc_info=True)
                                        # If we reach here, wizard creation and picking helper both failed;
                                        # fall through to the manual fallback creation below (we don't re-raise)

                                    # Different Odoo versions / customizations expose the return
                                    # action under different method names. Try the common ones
                                    # and log each attempt so we can see the raw response.
                                    res = None
                                    tried_methods = []
                                    for method_name in ("create_returns", "action_create_returns"):
                                        try:
                                            logger.info(f"Calling stock.return.picking.{method_name} for wizard {wiz_id}")
                                            res = odoo.execute_kw("stock.return.picking", method_name, [[wiz_id]])
                                            logger.info(f"{method_name} returned: {res}")
                                            tried_methods.append(method_name)
                                            break
                                        except Exception as e:
                                            logger.error(f"{method_name} call raised: {e}", exc_info=True)
                                            tried_methods.append(method_name)
                                            res = None
                                    if res is None:
                                        logger.info(f"All attempted return methods failed: {tried_methods}")
                                        raise Exception(f"create_returns/action_create_returns failed for wizard {wiz_id}")

                                    logger.info(f"create_returns returned: {res}")
                                    logger.debug(f"Raw create_returns response type: {type(res)}")
                                    # Use a robust extractor to handle different Odoo versions / action formats
                                    try:
                                        new_return_id = _extract_picking_id_from_response(odoo, res, original_picking_id)
                                    except Exception as e:
                                        logger.error(f"Error extracting picking id from create_returns response: {e}", exc_info=True)
                                        new_return_id = None
                                    logger.info(f"Determined new_return_id={new_return_id} from create_returns response (post-extraction)")

                                    if not new_return_id:
                                        # try to discover the created return by several heuristics:
                                        # 1) by origin equality/ilike
                                        # 2) by recently-created pickings after the original's create_date
                                        try:
                                            orig_read2 = odoo.read("stock.picking", [original_picking_id], ["origin", "name", "create_date"]) or []
                                            orig_origin = orig_read2[0].get("origin") if orig_read2 else None
                                            orig_name = orig_read2[0].get("name") if orig_read2 else None
                                            orig_create = orig_read2[0].get("create_date") if orig_read2 else None
                                            logger.info(f"Original picking origin={orig_origin} name={orig_name} create_date={orig_create}")

                                            # try strict origin match first
                                            if orig_origin:
                                                cand = odoo.search("stock.picking", [["origin", "=", orig_origin], ["id", "!=", original_picking_id]], limit=5)
                                                if cand:
                                                    logger.info(f"Found candidates by origin eq: {cand}")
                                                    new_return_id = max(cand)

                                            # try ilike origin
                                            if not new_return_id and orig_origin:
                                                cand = odoo.search("stock.picking", [["origin", "ilike", orig_origin], ["id", "!=", original_picking_id]], limit=5)
                                                if cand:
                                                    logger.info(f"Found candidates by origin ilike: {cand}")
                                                    new_return_id = max(cand)

                                            # try recently-created pickings after original create_date
                                            if not new_return_id and orig_create:
                                                try:
                                                    cand = odoo.search("stock.picking", [["create_date", ">", orig_create]], limit=10)
                                                    logger.info(f"Found recent pickings after {orig_create}: {cand}")
                                                    if cand:
                                                        # read origins to pick best candidate
                                                        cand_rows = odoo.read("stock.picking", cand, ["id", "origin", "create_date"]) or []
                                                        best = None
                                                        for r in cand_rows:
                                                            cid = r.get("id")
                                                            corig = (r.get("origin") or "")
                                                            if orig_origin and orig_origin in corig:
                                                                best = cid
                                                                break
                                                        if not best and cand_rows:
                                                            # fallback to newest create_date
                                                            try:
                                                                best = max(cand_rows, key=lambda x: x.get("create_date") or "").get("id")
                                                            except Exception:
                                                                best = cand_rows[-1].get("id")
                                                        if best:
                                                            logger.info(f"Selected candidate picking {best} from recent picks")
                                                            new_return_id = best
                                                except Exception:
                                                    logger.info("Error while searching recent pickings")
                                        except Exception:
                                            new_return_id = None

                                    logger.info(f"Final new_return_id after discovery={new_return_id}")

                                    # As another fallback, try server-side helpers on the original
                                    # picking itself. Some Odoo versions expose helpers on
                                    # `stock.picking` that create returns directly (action_create_returns,
                                    # _create_returns, etc.). Try them and parse their responses.
                                    if not new_return_id:
                                        for pick_method in ("action_create_returns", "_create_returns", "create_returns"):
                                            try:
                                                logger.info(f"Attempting stock.picking.{pick_method} on original {original_picking_id}")
                                                res2 = odoo.execute_kw("stock.picking", pick_method, [[original_picking_id]])
                                                logger.info(f"stock.picking.{pick_method} returned: {res2}")
                                                try:
                                                    cand = _extract_picking_id_from_response(odoo, res2, original_picking_id)
                                                    if cand:
                                                        new_return_id = cand
                                                        logger.info(f"Discovered new_return_id={new_return_id} via stock.picking.{pick_method}")
                                                        break
                                                except Exception as e:
                                                    logger.info(f"Error extracting id from {pick_method} result: {e}")
                                            except Exception as e:
                                                logger.info(f"stock.picking.{pick_method} call raised: {e}")

                                    logger.info(f"Final new_return_id after discovery={new_return_id}")

                                    if new_return_id:
                                        # Update company_id if the wizard created the picking in the wrong company
                                        if odoo_company_id:
                                            try:
                                                # Check current company
                                                picking_data = odoo.read("stock.picking", [new_return_id], ["company_id", "state"]) or [{}]
                                                if picking_data:
                                                    current_company = picking_data[0].get("company_id")
                                                    current_state = picking_data[0].get("state")
                                                    if isinstance(current_company, (list, tuple)):
                                                        current_company_id = current_company[0] if current_company else None
                                                    else:
                                                        current_company_id = current_company
                                                    
                                                    if current_company_id and current_company_id != odoo_company_id:
                                                        logger.info(f"Wizard-created return {new_return_id} has company {current_company_id}, updating to {odoo_company_id}")
                                                        # Only update company if picking is in draft state
                                                        if current_state in ("draft", "waiting", "confirmed", "assigned"):
                                                            try:
                                                                odoo.write("stock.picking", [new_return_id], {"company_id": int(odoo_company_id)})
                                                                logger.info(f"Successfully updated return {new_return_id} company_id to {odoo_company_id}")
                                                            except Exception as e:
                                                                logger.warning(f"Failed to update company_id for return {new_return_id}: {e}")
                                                                logger.info("Return may have been created in default company - manual correction may be needed")
                                                        else:
                                                            logger.warning(f"Cannot update company for return {new_return_id} in state {current_state}")
                                            except Exception as e:
                                                logger.warning(f"Error checking/updating company for wizard-created return: {e}")
                                        
                                        validated = False
                                        for method in ("button_validate", "action_validate"):
                                            try:
                                                odoo.execute_kw("stock.picking", method, [[new_return_id]])
                                                validated = True
                                                logger.info(f"Validated return picking {new_return_id} using {method}")
                                                break
                                            except Exception:
                                                continue
                                        if not validated:
                                            store.dead_letter("rejection_in", new_return_id, "Failed to auto-validate return picking; manual validation may be required")
                                        # upsert mapping to the new return picking
                                        key = guid or vno
                                        if key and new_return_id:
                                            store.upsert("rejection_in", key, "stock.picking", new_return_id, tally_record_id=vno)
                                            created += 1
                                            return created, updated
                                    else:
                                        # Wizard did not produce a return; fall back to creating an incoming return picking manually
                                        logger.info("Return wizard did not produce a new picking id; creating fallback incoming picking")
                                        try:
                                            # read original picking locations to invert them for the return
                                            orig_data = odoo.read("stock.picking", [original_picking_id], ["location_id", "location_dest_id", "name", "move_ids"]) or [{}]
                                            orig_loc = orig_data[0].get("location_id")
                                            orig_dest = orig_data[0].get("location_dest_id")
                                            orig_name = orig_data[0].get("name")
                                            orig_move_ids = orig_data[0].get("move_ids") or []
                                            
                                            # Build a map of product_id -> detailed source location from original delivery moves
                                            product_location_map = {}
                                            if orig_move_ids:
                                                logger.info(f"Reading {len(orig_move_ids)} original delivery moves to map detailed locations (wizard fallback)")
                                                try:
                                                    orig_moves = odoo.read("stock.move", orig_move_ids, ["product_id", "location_id"]) or []
                                                    for move in orig_moves:
                                                        product_field = move.get("product_id")
                                                        location_field = move.get("location_id")
                                                        
                                                        # Extract product_id
                                                        if isinstance(product_field, (list, tuple)) and product_field:
                                                            product_id = product_field[0]
                                                        elif isinstance(product_field, int):
                                                            product_id = product_field
                                                        else:
                                                            continue
                                                        
                                                        # Extract detailed source location_id
                                                        if isinstance(location_field, (list, tuple)) and location_field:
                                                            location_id = location_field[0]
                                                        elif isinstance(location_field, int):
                                                            location_id = location_field
                                                        else:
                                                            continue
                                                        
                                                        # Map product to its detailed source location (which becomes return destination)
                                                        product_location_map[product_id] = location_id
                                                        logger.debug(f"Mapped product {product_id} to detailed location {location_id} (wizard fallback)")
                                                except Exception as e:
                                                    logger.warning(f"Failed to read original move locations (wizard fallback): {e}")
                                                    product_location_map = {}
                                            
                                            src_id = orig_dest[0] if isinstance(orig_dest, (list, tuple)) and orig_dest else (orig_dest if isinstance(orig_dest, int) else None)
                                            dest_id = orig_loc[0] if isinstance(orig_loc, (list, tuple)) and orig_loc else (orig_loc if isinstance(orig_loc, int) else None)
                                            # ensure we have sensible defaults from picking type if orig lacks them
                                            p_src = pt.get("default_location_src_id")
                                            p_dest = pt.get("default_location_dest_id")
                                            p_src_id = p_src[0] if isinstance(p_src, (list, tuple)) and p_src else (p_src if isinstance(p_src, int) else None)
                                            p_dest_id = p_dest[0] if isinstance(p_dest, (list, tuple)) and p_dest else (p_dest if isinstance(p_dest, int) else None)
                                            if not src_id:
                                                src_id = p_src_id or p_dest_id
                                            if not dest_id:
                                                dest_id = p_dest_id or p_src_id
                                            # build moves using found src/dest or fallback to pt defaults
                                            fallback_moves = []
                                            for entry in inventory_entries:
                                                sale_line = prod_sale_line_map.get(entry["product_id"])
                                                
                                                # Use detailed location from original move if available
                                                detailed_dest_id = product_location_map.get(entry["product_id"])
                                                if detailed_dest_id:
                                                    logger.info(f"Using detailed destination location {detailed_dest_id} for product {entry['product_id']} (wizard fallback)")
                                                
                                                fallback_moves.append(
                                                    _build_move_line(
                                                        odoo, entry["product_id"], entry["quantity"], src_id, dest_id, sale_line, odoo_version,
                                                        override_dest_id=detailed_dest_id  # Pass detailed location if found
                                                    )
                                                )
                                            fb_vals = {
                                                "picking_type_id": pt.get("id"),
                                                "partner_id": partner_id,
                                                "origin": f"Return of {orig_name or original_picking_id}",
                                                "move_ids": [(0, 0, mv) for mv in fallback_moves],
                                            }
                                            # Set company_id for wizard fallback return
                                            if odoo_company_id:
                                                fb_vals["company_id"] = int(odoo_company_id)
                                                logger.info(f"Setting company_id={odoo_company_id} for wizard fallback return")
                                            new_fb_id = odoo.create("stock.picking", fb_vals, company_id=odoo_company_id if odoo_company_id else None)
                                            
                                            # try to validate fallback return BEFORE linking
                                            validated = False
                                            for method in ("button_validate", "action_validate"):
                                                try:
                                                    odoo.execute_kw("stock.picking", method, [[new_fb_id]])
                                                    validated = True
                                                    logger.info(f"Validated fallback return picking {new_fb_id} using {method}")
                                                    break
                                                except Exception as e:
                                                    logger.info(f"Validation of fallback return {new_fb_id} failed with {method}: {e}")
                                                    continue
                                            
                                            # Link return to original AFTER validation (critical for Odoo 18)
                                            try:
                                                _link_return_pickings(odoo, original_picking_id, new_fb_id)
                                            except Exception as e:
                                                logger.error(f"Failed to link fallback return {new_fb_id} to original {original_picking_id}: {e}", exc_info=True)
                                            
                                            created += 1
                                            if not validated:
                                                store.dead_letter("rejection_in", new_fb_id, "Fallback return created but failed to auto-validate; manual validation may be required")
                                            key = guid or vno
                                            if key and new_fb_id:
                                                store.upsert("rejection_in", key, "stock.picking", new_fb_id, tally_record_id=vno)
                                                return created, updated
                                        except Exception as e:
                                            store.dead_letter("rejection_in", guid or vno, f"Fallback return creation failed: {e}")
                                except Exception as e:
                                    store.dead_letter("rejection_in", guid or vno, f"Failed to create return via wizard: {e}")
            except Exception as e:
                logger.error(f"Error while attempting to create return for order_no={order_no}: {e}", exc_info=True)

        base_vals = {
            "picking_type_id": pt.get("id"),
            "partner_id": partner_id,
            "origin": vno or None,
            "move_ids": [(0, 0, mv) for mv in moves],
        }
        # include tracking number if available (common field on stock.picking)
        if tracking_no:
            base_vals["carrier_tracking_ref"] = tracking_no
        # if there's no voucher number but there is an order number, use that as origin
        if not base_vals.get("origin") and order_no:
            base_vals["origin"] = order_no

        mapping = store.resolve("rejection_in", tally_guid=guid, tally_record_ids=[vno])
        picking_id = mapping.get("odoo_id") if mapping else None
        exists = odoo.search("stock.picking", [["id", "=", picking_id]], limit=1) if picking_id else None

        if exists:
            update_vals = {k: v for k, v in base_vals.items() if k not in ("move_ids", "picking_type_id")}
            if update_vals:
                odoo.write("stock.picking", [picking_id], update_vals)
            try:
                odoo.write("stock.picking", [picking_id], {"move_ids": [(5, 0, 0)] + base_vals["move_ids"]})
            except Exception as me:
                store.dead_letter("rejection_in", picking_id or vno or guid, f"Failed to write moves: {me}")
            updated += 1
        else:
            # Set company_id only for new records
            if odoo_company_id:
                base_vals["company_id"] = int(odoo_company_id)
            picking_id = odoo.create("stock.picking", base_vals, company_id=odoo_company_id if odoo_company_id else None)
            created += 1

        key = guid or vno
        if key and picking_id:
            store.upsert("rejection_in", key, "stock.picking", picking_id, tally_record_id=vno)

        # Post a message on the picking with Tally tracking/order info for traceability
        try:
            note = f"Tally GUID: {guid or ''}\nTally Voucher: {vno or ''}\nTracking No: {tracking_no or ''}\nOrder No: {order_no or ''}"
            odoo.message_post("stock.picking", picking_id, note)
        except Exception as me:
            # non-fatal; record in dead letters but continue
            store.dead_letter("rejection_in", picking_id or key or guid, f"Failed to post message: {me}")

        # (return handled earlier when original delivery is matched)

    except Exception as e:
        logger.error(f"An error occurred in _handle_rejection_in_logic: {e}", exc_info=True)
        raise

    return created, updated


def sync_rejection_in(tally: TallyClient, odoo: OdooClient, store: MappingStore, config: Optional[AppConfig] = None, odoo_company_id: Optional[int] = None) -> Tuple[int, int]:
    """
    Sync Tally Rejection In vouchers to Odoo.
    """
    import logging
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)

    created, updated = 0, 0
    
    try:
        logger.info("Starting rejection in sync...")
        odoo.authenticate()
        
        # Detect Odoo version for stock.move field compatibility
        odoo_version = 19  # Default to 19
        try:
            version_info = odoo.fetch_version()
            version_str = version_info.get("server_version", "") or version_info.get("version", "")
            if version_str:
                # Parse version string (e.g., "18.0" -> 18)
                odoo_version = int(version_str.split(".")[0])
                logger.info(f"[REJECTION IN] Detected Odoo version: {odoo_version}")
        except Exception as e:
            logger.info(f"[REJECTION IN] Could not fetch Odoo version, defaulting to 19: {e}")

        # Get date range from config if available and convert to Tally format
        from_date = convert_date_to_tally_format(config.date_from) if config and hasattr(config, 'date_from') and config.date_from else None
        to_date = convert_date_to_tally_format(config.date_to) if config and hasattr(config, 'date_to') and config.date_to else None
        if from_date or to_date:
            logger.info(f"[REJECTION IN] Filtering vouchers by date range: {from_date} to {to_date}")

        # 1. Fetch Rejection In vouchers from Tally
        voucher_roots = []
        try:
            r = tally.fetch_vouchers("Rejections In", from_date=from_date, to_date=to_date)
            voucher_roots.append(r)
            cnt = len(r.findall('.//VOUCHER')) if r is not None else 0
            logger.info(f"Fetched vouchers for type 'Rejections In' -> {cnt} voucher(s)")
        except Exception as e:
            logger.warning(f"No data for voucher type 'Rejections In': {e}")
        
        if not voucher_roots:
            logger.info("No voucher exports returned for Rejection In types; aborting.")
            return (0, 0)

        # Collect all vouchers from all roots
        all_vouchers = []
        for root in voucher_roots:
            all_vouchers.extend(root.findall(".//VOUCHER"))
        
        logger.info(f"[REJECTION IN] Fetched {len(all_vouchers)} total vouchers from Tally")
        
        # Client-side date filtering
        if from_date or to_date:
            filtered_vouchers = []
            for v in all_vouchers:
                vdate = _txt(v, "DATE")
                if vdate:
                    include = True
                    if from_date and vdate < from_date:
                        include = False
                    if to_date and vdate > to_date:
                        include = False
                    if include:
                        filtered_vouchers.append(v)
            
            logger.info(f"[REJECTION IN] After date filtering: {len(filtered_vouchers)} of {len(all_vouchers)} vouchers")
            all_vouchers = filtered_vouchers
        
        # Client-side voucher type filtering (Tally's SVCURRENTVOUCHERTYPE doesn't work reliably)
        rejection_in_vouchers = []
        if all_vouchers:
            # Debug: log actual voucher types found
            voucher_types_found = set()
            for v in all_vouchers:
                vt_raw = _txt(v, "VOUCHERTYPENAME")
                vt_lower = vt_raw.lower()
                voucher_types_found.add(vt_raw)
                if vt_lower == "rejections in":
                    rejection_in_vouchers.append(v)
            
            logger.info(f"[REJECTION IN] After voucher type filtering: {len(rejection_in_vouchers)} Rejection In vouchers (filtered out {len(all_vouchers) - len(rejection_in_vouchers)} other types)")
            all_vouchers = rejection_in_vouchers

        # 2. Process each voucher (with deduplication by GUID to avoid processing same voucher twice)
        total_vouchers_considered = 0
        processed_guids = set()  # Track processed GUIDs to avoid duplicates
        for v in all_vouchers:
            try:
                guid = _txt(v, "GUID")
                
                # Skip if we've already processed this voucher (deduplication)
                if guid and guid in processed_guids:
                    logger.info(f"Skipping duplicate voucher with GUID {guid}")
                    continue
                
                # Mark this GUID as processed
                if guid:
                    processed_guids.add(guid)
                
                total_vouchers_considered += 1
                vno = _txt(v, "VOUCHERNUMBER")
                # Tally installations vary in tag names; try multiple candidates
                tracking_no = _first_text(v, ["TRACKINGNUMBER", "TRACKING_NO", "TRACKING", "REFERENCE"])
                order_no = _first_text(v, ["ORDERNO", "ORDERNUMBER", "ORDER_REF", "PURCHASEORDERNO", "PURCHASEORDERNUMBER"])
                p_name = _txt(v, "PARTYNAME") or _txt(v, "PARTYLEDGERNAME")
                logger.info(f"Processing voucher: guid={guid}, vno={vno}, tracking_no={tracking_no}, order_no={order_no}, partner={p_name}")

                partner_id = _resolve_partner_id(odoo, p_name)
                if not partner_id:
                    logger.warning(f"Partner not found for '{p_name}', skipping voucher.")
                    store.dead_letter("rejection_in", guid or vno, f"Partner not found: {p_name}")
                    continue

                inventory_entries = []
                for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                    prod_name = _txt(e, "STOCKITEMNAME")
                    qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "BILLEDQTY"))
                    if not prod_name or qty == 0:
                        continue
                    
                    variant_id = _resolve_variant_id(odoo, prod_name)
                    if not variant_id:
                        logger.warning(f"Product variant not found for '{prod_name}', skipping line.")
                        continue
                    
                    inventory_entries.append({"product_id": variant_id, "quantity": abs(qty)})
                
                logger.info(f"Found {len(inventory_entries)} inventory entries for voucher.")
                if not inventory_entries:
                    logger.warning("No valid inventory lines found, skipping voucher.")
                    store.dead_letter("rejection_in", guid or vno, "No valid inventory lines")
                    continue

                # Call the logic to handle the rejection in
                # Create pickings as incoming for rejection in vouchers
                created_count, updated_count = _handle_rejection_in_logic(
                    odoo,
                    partner_id,
                    tracking_no,
                    order_no,
                    inventory_entries,
                    store,
                    guid,
                    vno,
                    picking_code="incoming",
                    odoo_version=odoo_version,
                    odoo_company_id=odoo_company_id
                )
                created += created_count
                updated += updated_count

                inventory_entries = []
                for e in v.findall(".//ALLINVENTORYENTRIES.LIST"):
                    prod_name = _txt(e, "STOCKITEMNAME")
                    qty = _parse_qty(_txt(e, "ACTUALQTY") or _txt(e, "BILLEDQTY"))
                    if not prod_name or qty == 0:
                        continue
                        
                        variant_id = _resolve_variant_id(odoo, prod_name)
                        if not variant_id:
                            logger.warning(f"Product variant not found for '{prod_name}', skipping line.")
                            continue
                        
                        inventory_entries.append({"product_id": variant_id, "quantity": abs(qty)})
                    
                    logger.info(f"Found {len(inventory_entries)} inventory entries for voucher.")
                    if not inventory_entries:
                        logger.warning("No valid inventory lines found, skipping voucher.")
                        store.dead_letter("rejection_in", guid or vno, "No valid inventory lines")
                        continue

                    # Call the logic to handle the rejection in
                    # Create pickings as incoming for rejection in vouchers
                    created_count, updated_count = _handle_rejection_in_logic(
                        odoo,
                        partner_id,
                        tracking_no,
                        order_no,
                        inventory_entries,
                        store,
                        guid,
                        vno,
                        picking_code="incoming",
                        odoo_version=odoo_version,
                        odoo_company_id=odoo_company_id
                    )
                    created += created_count
                    updated += updated_count

            except Exception as e:
                gid = _txt(v, "GUID") or _txt(v, "VOUCHERNUMBER")
                logger.error(f"An error occurred processing voucher {gid}: {e}", exc_info=True)
                store.dead_letter("rejection_in", gid, str(e))

    except Exception as e:
        logger.error(f"An error occurred during rejection in sync: {e}", exc_info=True)
        raise

    logger.info(f"Rejection in sync finished. Vouchers considered: {total_vouchers_considered}, Created: {created}, Updated: {updated}")
    return created, updated
