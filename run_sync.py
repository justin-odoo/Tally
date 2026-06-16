from app.config import ConfigStore
from app.tally_client import TallyClient
from app.odoo_client import OdooClient
from app.mapping_store import MappingStore
# from app.sync.products import sync_products
from app.sync.accounts import sync_accounts
import os

# Use a dynamic, repo-relative data directory instead of a hardcoded user path
ROOT_DIR = os.path.dirname(__file__)
DATA_DIR = os.path.join(ROOT_DIR, ".data")

config_store = ConfigStore(DATA_DIR)
cfg = config_store.require()
tally = TallyClient(cfg.tally_url, verify=cfg.verify_ssl)
odoo = OdooClient(cfg)
store = MappingStore(os.path.join(DATA_DIR, "state.db"))
print(sync_products(tally, odoo, store))
sync_accounts()

