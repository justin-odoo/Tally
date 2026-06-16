import re
import requests
import xml.etree.ElementTree as ET
import logging
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from typing import List, Dict, Any, Optional

log = logging.getLogger(__name__)


def sanitize_tally_xml(raw: str) -> str:
    if isinstance(raw, bytes):
        txt = raw.decode("utf-8", errors="replace")
    else:
        txt = str(raw)
    # Remove numeric character references that break the parser
    txt = re.sub(r"&#\d+;", "", txt)
    # Remove control characters (except tab/newline/CR)
    txt = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", txt)
    # Strip BOM
    txt = txt.lstrip("\ufeff")
    # Remove xmlns namespace declarations (e.g. xmlns:gst="..." or xmlns="...")
    txt = re.sub(r'\s+xmlns(?::[A-Za-z_][A-Za-z0-9_.-]*)?\s*=\s*"[^"]*"', "", txt)
    txt = re.sub(r"\s+xmlns(?::[A-Za-z_][A-Za-z0-9_.-]*)?\s*=\s*'[^']*'", "", txt)
    # Strip namespace prefixes from opening/closing/self-closing tags
    # e.g. <s:Tag> → <Tag>, </gst:Tag> → </Tag>
    txt = re.sub(r"<(/?)([A-Za-z_][A-Za-z0-9_.-]*):([A-Za-z_][A-Za-z0-9_.-]*)", r"<\1\3", txt)
    return txt.strip()


STOCKITEM_COLLECTION_XML = """
<ENVELOPE>
   <HEADER>
      <VERSION>1</VERSION>
      <TALLYREQUEST>EXPORT</TALLYREQUEST>
      <TYPE>COLLECTION</TYPE>
      <ID>Odoo Stock Item Export</ID>
   </HEADER>
   <BODY>
      <DESC>
         <STATICVARIABLES>
            <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
         </STATICVARIABLES>
         <TDL>
            <TDLMESSAGE>
               <COLLECTION NAME="Odoo Stock Item Export" ISMODIFY="No">
                  <TYPE>STOCKITEM</TYPE>
                  <NATIVEMETHOD>NAME</NATIVEMETHOD>
                  <NATIVEMETHOD>MASTERID</NATIVEMETHOD>
                  <NATIVEMETHOD>GUID</NATIVEMETHOD>
                  <NATIVEMETHOD>PARENT</NATIVEMETHOD>
                  <NATIVEMETHOD>CATEGORY</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTTYPEOFSUPPLY</NATIVEMETHOD>
                  <NATIVEMETHOD>BASEUNITS</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGRATE</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGBALANCE</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGVALUE</NATIVEMETHOD>
                  <NATIVEMETHOD>BATCHALLOCATIONS.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTDETAILS.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTRATE.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>HSNDETAILS.LIST</NATIVEMETHOD>
               </COLLECTION>
            </TDLMESSAGE>
         </TDL>
      </DESC>
   </BODY>
</ENVELOPE>
"""

STOCKITEM_WITH_PRICELIST_XML = """
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>StockItemWithPriceList</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="StockItemWithPriceList" ISMODIFY="No">
                      <TYPE>StockItem</TYPE>
                      <NATIVEMETHOD>NAME</NATIVEMETHOD>
                      <NATIVEMETHOD>LANGUAGENAME.LIST</NATIVEMETHOD>
                      <NATIVEMETHOD>FULLPRICELIST.LIST</NATIVEMETHOD>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>
"""


class TallyClient:
    def __init__(self, base_url: str, proxies: dict | None = None, verify: bool = True):
        self.base_url = base_url.rstrip("/")
        self.proxies = proxies or {}
        self.verify = verify

    def ping(self) -> str:
        try:
            self._post(self.base_url, data=b"<ENVELOPE/>")
            return "OK"
        except Exception as e:
            raise RuntimeError(f"Tally not reachable at {self.base_url}: {e}")

    def fetch_stockitems(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
   <HEADER>
      <VERSION>1</VERSION>
      <TALLYREQUEST>EXPORT</TALLYREQUEST>
      <TYPE>COLLECTION</TYPE>
      <ID>Odoo Stock Item Export</ID>
   </HEADER>
   <BODY>
      <DESC>
         <STATICVARIABLES>
            <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            {company_line}
         </STATICVARIABLES>
         <TDL>
            <TDLMESSAGE>
               <COLLECTION NAME="Odoo Stock Item Export" ISMODIFY="No">
                  <TYPE>STOCKITEM</TYPE>
                  <NATIVEMETHOD>NAME</NATIVEMETHOD>
                  <NATIVEMETHOD>MASTERID</NATIVEMETHOD>
                  <NATIVEMETHOD>GUID</NATIVEMETHOD>
                  <NATIVEMETHOD>PARENT</NATIVEMETHOD>
                  <NATIVEMETHOD>CATEGORY</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTTYPEOFSUPPLY</NATIVEMETHOD>
                  <NATIVEMETHOD>BASEUNITS</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGRATE</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGBALANCE</NATIVEMETHOD>
                  <NATIVEMETHOD>OPENINGVALUE</NATIVEMETHOD>
                  <NATIVEMETHOD>BATCHALLOCATIONS.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTDETAILS.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>GSTRATE.LIST</NATIVEMETHOD>
                  <NATIVEMETHOD>HSNDETAILS.LIST</NATIVEMETHOD>
               </COLLECTION>
            </TDLMESSAGE>
         </TDL>
      </DESC>
   </BODY>
</ENVELOPE>
"""
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1200
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for StockItems")

    def fetch_stock_groups(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>Odoo StockGroup Export</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                {company_line}
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Odoo StockGroup Export" ISMODIFY="No">
                        <TYPE>StockGroup</TYPE>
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
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1200,
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for StockGroups")

    def fetch_stock_categories(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>Odoo StockCategory Export</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                {company_line}
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Odoo StockCategory Export" ISMODIFY="No">
                        <TYPE>StockCategory</TYPE>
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
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1200,
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for StockCategories")

    def fetch_units(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>Odoo Unit Export</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                {company_line}
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Odoo Unit Export" ISMODIFY="No">
                        <TYPE>Unit</TYPE>
                        <FETCH>*</FETCH>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>
"""
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1200,
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Units")

    def fetch_voucher_types(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>Odoo VoucherType Export</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                {company_line}
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Odoo VoucherType Export" ISMODIFY="No">
                        <TYPE>VoucherType</TYPE>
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
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1200,
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Voucher Types")

    def fetch_stockitems_with_pricelist(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>EXPORT</TALLYREQUEST>
        <TYPE>COLLECTION</TYPE>
        <ID>StockItemWithPriceList</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                {company_line}
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="StockItemWithPriceList" ISMODIFY="No">
                      <TYPE>StockItem</TYPE>
                      <NATIVEMETHOD>NAME</NATIVEMETHOD>
                      <NATIVEMETHOD>LANGUAGENAME.LIST</NATIVEMETHOD>
                      <NATIVEMETHOD>FULLPRICELIST.LIST</NATIVEMETHOD>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>
"""
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=3000
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for StockItems (with pricelist)")

    def fetch_godowns(self, company_name: Optional[str] = None) -> ET.Element:
            company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
            xml = f"""
    <ENVELOPE>
        <HEADER>
            <VERSION>1</VERSION>
            <TALLYREQUEST>EXPORT</TALLYREQUEST>
            <TYPE>COLLECTION</TYPE>
            <ID>Odoo Godown Export</ID>
        </HEADER>
        <BODY>
            <DESC>
                <STATICVARIABLES>
                    <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                    {company_line}
                </STATICVARIABLES>
                <TDL>
                    <TDLMESSAGE>
                        <COLLECTION NAME="Odoo Godown Export" ISMODIFY="No">
                            <TYPE>Godown</TYPE>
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
            r = self._post(
                    self.base_url,
                    data=xml.encode("utf-8"),
                    headers={"Content-Type": "text/xml"},
                    timeout=1200,
            )
            clean = sanitize_tally_xml(r.content)
            try:
                    return ET.fromstring(clean)
            except Exception:
                    raise ValueError("Invalid XML from Tally for Godowns")

    def fetch_costcentres(self, company_name: Optional[str] = None) -> ET.Element:
            company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
            xml = f"""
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
                    {company_line}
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
            r = self._post(
                    self.base_url,
                    data=xml.encode("utf-8"),
                    headers={"Content-Type": "text/xml"},
                    timeout=1200,
            )
            clean = sanitize_tally_xml(r.content)
            try:
                    return ET.fromstring(clean)
            except Exception:
                    raise ValueError("Invalid XML from Tally for Cost Centres")

    def fetch_companies(self) -> List[Dict[str, str]]:
        """Fetch list of companies from Tally"""
        xml = """
<ENVELOPE>
   <HEADER>
      <VERSION>1</VERSION>
      <TALLYREQUEST>EXPORT</TALLYREQUEST>
      <TYPE>COLLECTION</TYPE>
      <ID>Odoo Company List Export</ID>
   </HEADER>
   <BODY>
      <DESC>
         <STATICVARIABLES>
            <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
         </STATICVARIABLES>
         <TDL>
            <TDLMESSAGE>
               <COLLECTION NAME="Odoo Company List Export" ISMODIFY="No">
                  <TYPE>Company</TYPE>
                  <NATIVEMETHOD>NAME</NATIVEMETHOD>
                  <NATIVEMETHOD>GUID</NATIVEMETHOD>
               </COLLECTION>
            </TDLMESSAGE>
         </TDL>
      </DESC>
   </BODY>
</ENVELOPE>
        """
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=120
        )
        clean = sanitize_tally_xml(r.content)
        try:
            root = ET.fromstring(clean)
            companies = []
            # Tally XML responses often have a complex structure.
            # I'll look for 'COMPANY' or 'LIST' tags and extract 'NAME'.
            # This might require adjustment based on actual Tally response.
            for company_element in root.findall(".//COMPANY"): # This is a common path for company data
                name = company_element.findtext("NAME")
                guid = company_element.findtext("GUID")
                if name:
                    companies.append({"name": name, "guid": guid})
            return companies
        except Exception as e:
            log.error(f"Error fetching Tally companies: {e}")
            return []

    def fetch_partners(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
    <TYPE>COLLECTION</TYPE>
    <ID>Odoo DebtorCreditor Only</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        {company_line}
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="Odoo DebtorCreditor Only" ISMODIFY="No">
            <TYPE>Ledger</TYPE>
            <NATIVEMETHOD>NAME</NATIVEMETHOD>
            <NATIVEMETHOD>GUID</NATIVEMETHOD>
            <NATIVEMETHOD>PARENT</NATIVEMETHOD>
            <NATIVEMETHOD>ADDRESS.LIST</NATIVEMETHOD>
            <NATIVEMETHOD>PINCODE</NATIVEMETHOD>
            <NATIVEMETHOD>LEDSTATENAME</NATIVEMETHOD>
            <NATIVEMETHOD>COUNTRYNAME</NATIVEMETHOD>
            <NATIVEMETHOD>LEDGSTREGDETAILS.LIST</NATIVEMETHOD>
            <NATIVEMETHOD>PRICELEVEL</NATIVEMETHOD> 
            <NATIVEMETHOD>INCOMETAXNUMBER</NATIVEMETHOD>
            <NATIVEMETHOD>EMAIL</NATIVEMETHOD>
            <NATIVEMETHOD>LEDGERPHONE</NATIVEMETHOD>
            <NATIVEMETHOD>LEDGERMOBILE</NATIVEMETHOD>
            <NATIVEMETHOD>WEBSITE</NATIVEMETHOD>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>
"""
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1800
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Partners")

    def fetch_accounts(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
        <ENVELOPE>
            <HEADER>
                <VERSION>1</VERSION>
                <TALLYREQUEST>EXPORT</TALLYREQUEST>
                <TYPE>COLLECTION</TYPE>
                <ID>Odoo All Ledgers</ID>
            </HEADER>
            <BODY>
                <DESC>
                    <STATICVARIABLES>
                        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                        {company_line}
                    </STATICVARIABLES>
                    <TDL>
                        <TDLMESSAGE>
                            <COLLECTION NAME="Odoo All Ledgers" ISMODIFY="No">
                                <TYPE>Ledger</TYPE>
                                <FETCH>*</FETCH>
                            </COLLECTION>
                        </TDLMESSAGE>
                    </TDL>
                </DESC>
            </BODY>
        </ENVELOPE>
        """
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=1800
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Accounts")

    def fetch_groups(self, company_name: Optional[str] = None) -> ET.Element:

        """Fetch all ledger groups from Tally with their parent relationships"""
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
        <ENVELOPE>
            <HEADER>
                <VERSION>1</VERSION>
                <TALLYREQUEST>EXPORT</TALLYREQUEST>
                <TYPE>COLLECTION</TYPE>
                <ID>Odoo All Groups</ID>
            </HEADER>
            <BODY>
                <DESC>
                    <STATICVARIABLES>
                        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                        {company_line}
                    </STATICVARIABLES>
                    <TDL>
                        <TDLMESSAGE>
                            <COLLECTION NAME="Odoo All Groups" ISMODIFY="No">
                                <TYPE>Group</TYPE>
                                <NATIVEMETHOD>NAME</NATIVEMETHOD>
                                <NATIVEMETHOD>PARENT</NATIVEMETHOD>
                            </COLLECTION>
                        </TDLMESSAGE>
                    </TDL>
                </DESC>
            </BODY>
        </ENVELOPE>
        """
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},

            timeout=1200
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Groups")

    def fetch_payment_journals(self, company_name: Optional[str] = None) -> ET.Element:
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        xml = f"""
<ENVELOPE>
   <HEADER>
      <VERSION>1</VERSION>
      <TALLYREQUEST>EXPORT</TALLYREQUEST>
      <TYPE>COLLECTION</TYPE>
      <ID>OdooPaymentJournalLedgerExport</ID>
   </HEADER>
   <BODY>
      <DESC>
         <STATICVARIABLES>
            <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            {company_line}
         </STATICVARIABLES>
         <TDL>
            <TDLMESSAGE>
               <COLLECTION NAME="OdooPaymentJournalLedgerExport" ISMODIFY="No">
                  <TYPE>Ledger</TYPE>
                  <FETCH>*</FETCH>
               </COLLECTION>
            </TDLMESSAGE>
         </TDL>
      </DESC>
   </BODY>
</ENVELOPE>
"""
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=18000
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception:
            raise ValueError("Invalid XML from Tally for Payment Journals")

    def fetch_vouchers(self, voucher_type: str, company_name: Optional[str] = None, from_date: str = None, to_date: str = None) -> ET.Element:
        """
        Fetch vouchers from Tally. 
        Note: from_date and to_date are accepted but not used in the XML request
        because Tally's server-side date filtering is unreliable.
        Date filtering should be done client-side after fetching the vouchers.
        """
        # Preserve caller's voucher type capitalization; Tally expects exact names like
        # "Sales", "Purchase", "Credit Note", "Debit Note"
        voucher_type = (voucher_type or "").strip()
        company_line = f"<SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>" if company_name else ""
        
        # Log if date filtering is requested (will be done client-side)
        if from_date or to_date:
            print(f"[TALLY CLIENT] Date range requested: {from_date} to {to_date} (will filter client-side)")

        # Fetch all vouchers - date filtering will be done client-side
        xml = f"""
        <ENVELOPE>
            <HEADER>
                <VERSION>1</VERSION>
                <TALLYREQUEST>EXPORT</TALLYREQUEST>
                <TYPE>COLLECTION</TYPE>
                <ID>Odoo Vouchers with Taxes</ID>
            </HEADER>
            <BODY>
                <DESC>
                    <STATICVARIABLES>
                        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                        <SVCURRENTVOUCHERTYPE>{voucher_type}</SVCURRENTVOUCHERTYPE>
                        {company_line}
                    </STATICVARIABLES>
                    <TDL>
                        <TDLMESSAGE>
                            <COLLECTION NAME="Odoo Vouchers with Taxes" ISMODIFY="No">
                                <TYPE>Voucher</TYPE>
                                <NATIVEMETHOD>DATE</NATIVEMETHOD>
                                <NATIVEMETHOD>GUID</NATIVEMETHOD>
                                <NATIVEMETHOD>VOUCHERNUMBER</NATIVEMETHOD>
                                <NATIVEMETHOD>REFERENCE</NATIVEMETHOD>
                                <NATIVEMETHOD>PARTYLEDGERNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>PARTYNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>BASICBUYERNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>BASICFINALDESTINATION</NATIVEMETHOD>
                                <NATIVEMETHOD>BASICFINALDELIVERYNOTE</NATIVEMETHOD>
                                <NATIVEMETHOD>EFFECTIVEDATE</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.LEDGERNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.AMOUNT</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.ISDEEMEDPOSITIVE</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.RATEOFINVOICETAX.LIST</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.GSTCLASSFN.LIST.GSTRATE</NATIVEMETHOD>
                                <NATIVEMETHOD>LEDGERENTRIES.LIST.GSTRATE.LIST.GSTRATE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.STOCKITEMNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.ACTUALQTY</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.RATE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.AMOUNT</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.DISCOUNT</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTDETAILS.LIST</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTDETAILS.LIST.GSTRATE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTDETAILS.LIST.TAXTYPE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTDETAILS.LIST.TAXNAME</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.HSNDETAILS.LIST</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.HSNDETAILS.LIST.HSNCODE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.HSNDETAILS.LIST.GSTRATE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.RATEOFINVOICETAX.LIST</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTCLASSFN.LIST</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.GSTCLASSFN.LIST.GSTRATE</NATIVEMETHOD>
                                <NATIVEMETHOD>ALLINVENTORYENTRIES.LIST.TAXRATE</NATIVEMETHOD>
                            </COLLECTION>
                        </TDLMESSAGE>
                    </TDL>
                </DESC>
            </BODY>
        </ENVELOPE>
        """
        r = self._post(
            self.base_url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml"},
            timeout=3000
        )
        clean = sanitize_tally_xml(r.content)
        try:
            return ET.fromstring(clean)
        except Exception as parse_err:
            print(f"[TALLY CLIENT] ✗ XML parse failed for '{voucher_type}' vouchers: {parse_err}")
            print(f"[TALLY CLIENT] Raw response status: {r.status_code}")
            raw_preview = clean[:3000] if clean else "(empty)"
            print(f"[TALLY CLIENT] Raw response preview (first 3000 chars):\n{raw_preview}")
            raise ValueError(f"Invalid XML from Tally for {voucher_type} vouchers")

    @retry(
        reraise=True,
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception_type((requests.RequestException,))
    )
    def _post(self, url: str, data: bytes, headers: dict | None = None, timeout: int = 120) -> requests.Response:
        r = requests.post(
            url,
            data=data,
            headers=headers or {},
            timeout=timeout,
            proxies=self.proxies,
            verify=self.verify
        )
        r.raise_for_status()
        return r
