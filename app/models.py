from pydantic import BaseModel, Field
from typing import Optional


class AppConfig(BaseModel):
    tally_url: str = Field(default="http://localhost:9000")
    odoo_url: str = Field(default="")
    odoo_db: str = Field(default="")
    odoo_username: str = Field(default="")
    odoo_password: str = Field(default="")
    odoo_version: str = Field(default="19.0")
    odoo_company: str = Field(default="")
    odoo_company_name: str = Field(default="")
    tally_company: str = Field(default="")
    # Configurable voucher types (comma-separated)
    sales_voucher_types: str = Field(default="Sales")
    purchase_voucher_types: str = Field(default="Purchase")
    # Date and time range filters
    date_from: str = Field(default="")
    date_to: str = Field(default="")
    # Optional networking
    http_proxy: str = Field(default="")
    https_proxy: str = Field(default="")
    verify_ssl: bool = Field(default=True)
    # Scheduler (basic intervals in seconds; 0 disables)
    sched_products: int = Field(default=0)
    sched_partners: int = Field(default=0)
    sched_sales: int = Field(default=0)
    sched_purchases: int = Field(default=0)
    sched_pricelists: int = Field(default=0)
    # New schedulers for accounting docs
    sched_invoices: int = Field(default=0)
    sched_credit_notes: int = Field(default=0)
    sched_debit_notes: int = Field(default=0)
    # New schedulers for master data
    sched_locations: int = Field(default=0)
    sched_analytics: int = Field(default=0)
    sched_units_of_measure: int = Field(default=0)
    # Picking creation control
    create_pickings: bool = Field(default=True)


class TestResult(BaseModel):
    ok: bool
    message: Optional[str] = None
