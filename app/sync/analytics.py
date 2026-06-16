import xml.etree.ElementTree as ET
from typing import Tuple, Optional

from ..tally_client import TallyClient, sanitize_tally_xml
from ..odoo_client import OdooClient
from ..mapping_store import MappingStore


def _txt(node: ET.Element, path: str) -> str:
    f = node.find(path)
    return (f.text or "").strip() if f is not None and f.text else ""


def sync_analytic_accounts(tally: TallyClient, odoo: OdooClient, store: MappingStore) -> Tuple[int, int]:
    # Inline TDL to avoid relying on a specific TallyClient method being present
    xml = """
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>Odoo Cost Centre Export</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Odoo Cost Centre Export" ISMODIFY="No">
                        <TYPE>CostCentre</TYPE>
                        <NATIVEMETHOD>NAME</NATIVEMETHOD>
                        <NATIVEMETHOD>GUID</NATIVEMETHOD>
                        <NATIVEMETHOD>PARENT</NATIVEMETHOD>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>
"""
    r = tally._post(tally.base_url, data=xml.encode("utf-8"), headers={"Content-Type": "text/xml"}, timeout=1200)
    from_xml = sanitize_tally_xml(r.content)
    root = ET.fromstring(from_xml)

    odoo.authenticate()
    created, updated = 0, 0

    # First pass: ensure parents exist (simple top-down by ordering)
    for node in root.findall(".//COSTCENTRE"):
        payload = ET.tostring(node, encoding="unicode", method="xml")
        name = node.get("NAME") or _txt(node, "LANGUAGENAME.LIST/NAME.LIST/NAME")
        if not name:
            continue
        guid = _txt(node, "GUID")
        parent_name = _txt(node, "PARENT")

        # Resolve parent id via mapping by parent name (if parent is also synced)
        parent_id: Optional[int] = None
        if parent_name:
            pm = store.resolve("analytic", tally_guid=parent_name)
            if pm and pm.get("odoo_model") == "account.analytic.account":
                parent_id = pm.get("odoo_id")
            else:
                # try by name search in Odoo
                found = odoo.search("account.analytic.account", [["name", "=", parent_name]], limit=1)
                if found:
                    parent_id = found[0]
                    try:
                        store.upsert("analytic", parent_name, "account.analytic.account", parent_id)
                    except Exception:
                        pass

        # Resolve self
        mapping = store.resolve("analytic", tally_guid=guid)
        aa_id: Optional[int] = None
        if mapping and mapping.get("odoo_model") == "account.analytic.account":
            cand = mapping.get("odoo_id")
            if cand:
                exists = odoo.search("account.analytic.account", [["id", "=", cand]], limit=1)
                if exists:
                    aa_id = cand

        vals = {"name": name}
        if parent_id:
            vals["parent_id"] = parent_id

        try:
            if aa_id:
                odoo.write("account.analytic.account", [aa_id], vals)
                updated += 1
            else:
                aa_id = odoo.create("account.analytic.account", vals)
                created += 1
            key = guid or name
            if key and aa_id:
                store.upsert("analytic", key, "account.analytic.account", aa_id, tally_master_id=None, tally_record_id=guid or name)
        except Exception as e:
            store.dead_letter("analytic", guid or name, str(e), payload)

    return created, updated
