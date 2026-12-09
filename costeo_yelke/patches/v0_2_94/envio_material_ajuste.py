"""Mandarle al taller más materia prima que su encargo, hasta lo que tiene el proyecto
según sus recibos (api/envio_extra.py)."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({"Subcontracting Order": [
        {"fieldname": "envio_material_ajuste", "label": "Cantidad a enviar por material", "fieldtype": "Small Text",
         "insert_after": "supplier_warehouse", "hidden": 1, "allow_on_submit": 1, "no_copy": 1, "print_hide": 1},
    ]}, update=True)
    frappe.clear_cache(doctype="Subcontracting Order")
