"""Desglose por talla de cada producto en la remisión (api/tallas_entrega.py)."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({"Delivery Note Item": [
        {"fieldname": "desglose_tallas", "label": "Desglose por talla", "fieldtype": "Small Text",
         "insert_after": "description", "read_only": 1, "no_copy": 1, "print_hide": 1},
    ]}, update=True)
    frappe.clear_cache(doctype="Delivery Note Item")
