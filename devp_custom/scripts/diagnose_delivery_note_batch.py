"""Read-only Delivery Note batch diagnostic.

Run from the bench with:
    bench --site dev.com execute devp_custom.scripts.diagnose_delivery_note_batch.run \
        --kwargs '{"delivery_note":"DN-...", "batch_no":"test003"}'
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import flt


def _value(obj: Any, field: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(field)
    return getattr(obj, field, None)


def _safe(callable_, default=None):
    try:
        return callable_()
    except Exception as exc:  # diagnostics must continue collecting evidence
        return {"error": f"{type(exc).__name__}: {exc}", "default": default}


def run(
    delivery_note: str,
    batch_no: str | None = None,
    item_code: str | None = None,
    warehouse: str | None = None,
):
    """Print a read-only diagnostic report and return it as a dict."""
    doc = frappe.get_doc("Delivery Note", delivery_note)
    meta = frappe.get_meta("Delivery Note")
    child_meta = frappe.get_meta("Delivery Note Item")
    rows = [row for row in doc.items if (not item_code or row.item_code == item_code)]
    if warehouse:
        rows = [row for row in rows if row.warehouse == warehouse]

    report = {
        "site": frappe.local.site,
        "delivery_note": delivery_note,
        "controller": f"{type(doc).__module__}.{type(doc).__name__}",
        "mro": [f"{c.__module__}.{c.__name__}" for c in type(doc).__mro__],
        "source": _safe(lambda: __import__("devp_custom.submitted_sales", fromlist=["__file__"]).__file__),
        "hooks": {
            "extend_doctype_class": frappe.get_hooks("extend_doctype_class").get("Delivery Note"),
            "override_doctype_class": frappe.get_hooks("override_doctype_class").get("Delivery Note"),
            "doc_events": frappe.get_hooks("doc_events").get("Delivery Note"),
        },
        "fields": {
            field: bool(child_meta.has_field(field))
            for field in (
                "batch_no", "custom_informational_batch_no", "serial_and_batch_bundle",
                "use_serial_batch_fields", "against_pick_list", "pick_list_item",
                "stock_qty", "warehouse",
            )
        },
        "document": {
            "docstatus": doc.docstatus,
            "action": getattr(doc, "_action", None),
            "items": [],
        },
    }

    for row in rows:
        selected_batch = row.get("batch_no") or batch_no
        physical_qty = None
        allowance = None
        if selected_batch:
            allowance = flt(frappe.db.get_value("Batch", selected_batch, "available_batch_qty"))
            if row.warehouse:
                physical_qty = _safe(
                    lambda: flt(__import__(
                        "erpnext.stock.doctype.batch.batch", fromlist=["get_batch_qty"]
                    ).get_batch_qty(selected_batch, row.warehouse))
                )

        bundle_entries = []
        if row.serial_and_batch_bundle:
            bundle_entries = frappe.get_all(
                "Serial and Batch Entry",
                filters={"parent": row.serial_and_batch_bundle},
                fields=["batch_no", "qty", "warehouse", "voucher_type", "voucher_no", "docstatus"],
            )

        report["document"]["items"].append({
            "name": row.name,
            "idx": row.idx,
            "item_code": row.item_code,
            "warehouse": row.warehouse,
            "qty": row.qty,
            "stock_qty": row.stock_qty,
            "batch_no": row.batch_no,
            "custom_informational_batch_no": row.get("custom_informational_batch_no"),
            "serial_and_batch_bundle": row.serial_and_batch_bundle,
            "use_serial_batch_fields": row.use_serial_batch_fields,
            "against_pick_list": row.against_pick_list,
            "pick_list_item": row.pick_list_item,
            "available_batch_qty": allowance,
            "physical_batch_qty": physical_qty,
            "bundle_entries": [dict(entry) for entry in bundle_entries],
        })

    print(json.dumps(report, default=str, indent=2, sort_keys=True))
    return report
