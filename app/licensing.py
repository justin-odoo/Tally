import os
import json
from typing import Dict


class LicenseManager:
    def __init__(self, data_dir: str):
        self.lic_path = os.path.join(data_dir, "license.json")

    def status(self) -> Dict:
        if not os.path.exists(self.lic_path):
            return {"active": True, "mode": "dev", "message": "Development mode (activate later)"}
        try:
            with open(self.lic_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {"active": bool(data.get("active", False)), "mode": data.get("mode", "prod")}
        except Exception:
            return {"active": False, "mode": "unknown"}

    # Placeholders for Keygen integration (activate, validate, heartbeat)
    def activate(self, key: str) -> Dict:
        data = {"active": True, "mode": "prod", "key": key}
        with open(self.lic_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return self.status()

