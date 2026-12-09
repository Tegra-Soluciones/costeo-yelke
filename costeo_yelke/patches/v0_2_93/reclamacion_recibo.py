"""Recibo con tolerancia de ±5 %: lo que llega de más de 5 % entra como rechazado y la
reclamación queda anotada aquí (api/contabilidad.validar_recepcion_contra_oc)."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({"Purchase Receipt": [
        {"fieldname": "reclamacion_proveedor", "label": "Reclamación al proveedor", "fieldtype": "Small Text",
         "insert_after": "supplier_name", "read_only": 1, "no_copy": 1, "print_hide": 1},
    ]}, update=True)
    frappe.clear_cache(doctype="Purchase Receipt")
