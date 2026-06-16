import requests
from typing import Any, Dict, List, Optional
from .models import AppConfig
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import logging

_log = logging.getLogger(__name__)


class OdooClient:
    def __init__(self, cfg: AppConfig):
        self.url = cfg.odoo_url.rstrip("/") + "/jsonrpc"
        self.db = cfg.odoo_db
        self.username = cfg.odoo_username
        self.password = cfg.odoo_password
        self._uid: Optional[int] = None
        # cache: model -> set of field names that actually exist in Odoo
        self._known_fields: Dict[str, set] = {}

    # ── Low-level RPC ──────────────────────────────────────────────────────
    def _rpc(self, service: str, method: str, args: List[Any]) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": service,
                "method": method,
                "args": args,
            },
            "id": 1,
        }
        r = self._post(self.url, json=payload)
        data = r.json()
        if "error" in data:
            err = data["error"]
            # Extract a short, readable message (not the full traceback)
            if isinstance(err, dict):
                msg = err.get("data", {}).get("message") or err.get("message") or str(err)
            else:
                msg = str(err)
            raise RuntimeError(msg)
        return data.get("result")

    @retry(reraise=True, stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=8),
           retry=retry_if_exception_type((requests.RequestException,)))
    def _post(self, url: str, json: Dict[str, Any]) -> requests.Response:
        r = requests.post(url, json=json, timeout=60)
        r.raise_for_status()
        return r

    # ── Auth ───────────────────────────────────────────────────────────────
    def authenticate(self) -> int:
        uid = self._rpc("common", "login", [self.db, self.username, self.password])
        if not uid:
            raise RuntimeError("Invalid Odoo credentials")
        self._uid = uid
        return uid

    def _ensure_uid(self) -> int:
        if self._uid is None:
            return self.authenticate()
        return self._uid

    # ── Core execute ──────────────────────────────────────────────────────
    def execute_kw(self, model: str, method: str, args: List[Any], kwargs: Optional[Dict[str, Any]] = None) -> Any:
        uid = self._ensure_uid()
        return self._rpc("object", "execute_kw",
                         [self.db, uid, self.password, model, method, args, kwargs or {}])

    def execute_kw_with_company(self, model: str, method: str, args: List[Any],
                                 kwargs: Optional[Dict[str, Any]] = None,
                                 company_id: Optional[int] = None) -> Any:
        """Execute a method with a specific company context."""
        uid = self._ensure_uid()
        kw = kwargs or {}
        if company_id:
            context = kw.get("context", {})
            context["allowed_company_ids"] = [company_id]
            context["company_id"] = company_id
            kw["context"] = context
        return self._rpc("object", "execute_kw",
                         [self.db, uid, self.password, model, method, args, kw])

    # ── Field-existence guard (cached per model) ──────────────────────────
    def get_model_fields(self, model: str) -> set:
        """Return the set of field names that actually exist on this Odoo model."""
        if model not in self._known_fields:
            try:
                raw = self.execute_kw(model, "fields_get", [], {"attributes": ["string"]})
                self._known_fields[model] = set(raw.keys()) if isinstance(raw, dict) else set()
            except Exception as e:
                _log.warning(f"[OdooClient] Could not fetch fields for '{model}': {e}")
                self._known_fields[model] = set()
        return self._known_fields[model]

    def strip_unknown_fields(self, model: str, values: Dict[str, Any]) -> Dict[str, Any]:
        """
        Remove keys from *values* that don't exist on *model* in Odoo.
        Logs a concise warning the first time each missing field is encountered.
        This prevents 'Invalid field x_studio_... in account.move' errors and
        makes the sync resilient to optional custom Studio fields.
        """
        known = self.get_model_fields(model)
        if not known:
            # If field list could not be fetched, pass values as-is
            return values
        clean = {}
        for k, v in values.items():
            if k in known:
                clean[k] = v
            else:
                _log.warning(
                    f"[OdooClient] Skipping unknown field '{k}' on {model} "
                    f"(field not installed in this Odoo instance)"
                )
        return clean

    # ── CRUD ──────────────────────────────────────────────────────────────
    def search(self, model: str, domain: List[Any], limit: int = 0) -> List[int]:
        kwargs = {}
        if limit:
            kwargs["limit"] = limit
        return self.execute_kw(model, "search", [domain], kwargs)

    def read(self, model: str, ids: List[int], fields: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        return self.execute_kw(model, "read", [ids], {"fields": fields or []})

    def search_read(self, model: str, domain: List[Any], fields: Optional[List[str]] = None,
                    limit: int = 0) -> List[Dict[str, Any]]:
        ids = self.search(model, domain, limit=limit)
        if not ids:
            return []
        return self.read(model, ids, fields=fields)

    def create(self, model: str, values: Dict[str, Any], company_id: Optional[int] = None) -> int:
        """Create a record, silently dropping any field that doesn't exist in Odoo."""
        safe_vals = self.strip_unknown_fields(model, values)
        if company_id:
            return self.execute_kw_with_company(model, "create", [safe_vals], company_id=company_id)
        return self.execute_kw(model, "create", [safe_vals])

    def write(self, model: str, ids: List[int], values: Dict[str, Any],
              company_id: Optional[int] = None) -> bool:
        """Write to records, silently dropping any field that doesn't exist in Odoo."""
        safe_vals = self.strip_unknown_fields(model, values)
        if not safe_vals:
            _log.warning(f"[OdooClient] write({model}, {ids}) — all fields stripped, skipping")
            return True
        if company_id:
            return self.execute_kw_with_company(model, "write", [ids, safe_vals], company_id=company_id)
        return self.execute_kw(model, "write", [ids, safe_vals])

    def message_post(self, model: str, res_id: int, body: str) -> int:
        return self.execute_kw(model, "message_post", [[res_id], {"body": body}])

    def fetch_companies(self) -> list[dict]:
        """Fetch list of companies from Odoo."""
        companies = self.search_read("res.company", [], fields=["id", "name"])
        return [{"id": c["id"], "name": c["name"]} for c in companies]

    def fetch_version(self) -> dict:
        """Fetch Odoo version information."""
        try:
            version_url = self.url.replace("/jsonrpc", "/web/webclient/version_info")
            response = requests.post(version_url, json={}, timeout=10)
            if response.ok:
                data = response.json()
                if "result" in data:
                    return data["result"]
            return self._rpc("common", "version", [])
        except Exception:
            return {}
