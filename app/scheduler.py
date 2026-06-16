from typing import Optional, Callable
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from .models import AppConfig
from .tally_client import TallyClient
from .odoo_client import OdooClient
from .mapping_store import MappingStore
from .sync.products import sync_products
from .sync.partners import sync_partners
from .sync.sales import sync_sales
from .sync.purchases import sync_purchases
from .sync.pricelists import sync_pricelists
from .sync.invoices import sync_invoices, sync_credit_notes, sync_debit_notes, sync_vendor_bills
from .sync.locations import sync_locations
from .sync.analytics import sync_analytic_accounts
from .sync.units_of_measure import sync_units_of_measure


class SyncScheduler:
    def __init__(self, store: MappingStore):
        self._sched = BackgroundScheduler()
        self._started = False
        self._store = store

    def start(self):
        if not self._started:
            self._sched.start()
            self._started = True

    def shutdown(self):
        if self._started:
            self._sched.shutdown(wait=False)
            self._started = False

    def _job(self, fn: Callable, cfg: AppConfig):
        proxies = {k: v for k, v in {"http": cfg.http_proxy, "https": cfg.https_proxy}.items() if v}
        tally = TallyClient(cfg.tally_url, proxies=proxies, verify=cfg.verify_ssl)
        odoo = OdooClient(cfg)
        fn(tally, odoo, self._store)

    def configure(self, cfg: AppConfig):
        # remove existing jobs
        for job in list(self._sched.get_jobs()):
            self._sched.remove_job(job.id)
        self.start()
        # schedule per entity if interval > 0
        def add_job(seconds: int, name: str, fn: Callable):
            if seconds and seconds > 0:
                self._sched.add_job(self._job, IntervalTrigger(seconds=seconds), args=[fn, cfg], id=f"{name}", replace_existing=True)
        add_job(cfg.sched_products, "products", sync_products)
        add_job(cfg.sched_partners, "partners", sync_partners)
        add_job(cfg.sched_sales, "sales", sync_sales)
        add_job(cfg.sched_purchases, "purchases", sync_purchases)
        add_job(cfg.sched_pricelists, "pricelists", sync_pricelists)
        add_job(cfg.sched_invoices, "invoices", sync_invoices)
        add_job(cfg.sched_credit_notes, "credit_notes", sync_credit_notes)
        add_job(cfg.sched_debit_notes, "debit_notes", sync_debit_notes)
        add_job(getattr(cfg, "sched_vendor_bills", 0), "vendor_bills", sync_vendor_bills)
        add_job(cfg.sched_locations, "locations", sync_locations)
        add_job(cfg.sched_analytics, "analytics", sync_analytic_accounts)
        add_job(cfg.sched_units_of_measure, "units_of_measure", sync_units_of_measure)

