"""«Enviar a» por RENGLÓN de la orden de compra de materia prima (api/envio_oc.py).

Cada material puede ir a un taller distinto, así que el taller y la dirección se
capturan en cada renglón; o la propia compañía de la orden (la del proyecto, solo
esa), con la opción de que la compañía vaya por el material con el proveedor. Sigue siendo solo informativo: se imprime en la orden y
no cambia el recibo ni el inventario. Los campos del encabezado se ocultan (no se
borran) y lo que tenían se copia a los renglones vacíos de su orden."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({"Purchase Order Item": [
        {"fieldname": "enviar_a_taller", "label": "Enviar a (taller)", "fieldtype": "Link",
         "options": "Supplier", "insert_after": "warehouse", "allow_on_submit": 1, "no_copy": 0,
         "description": "El proveedor manda este material directo a este taller. Vacío = a Yelke. Solo se imprime en la orden."},
        {"fieldname": "enviar_a_compania", "label": "Enviar a nuestra compañía", "fieldtype": "Check",
         "insert_after": "enviar_a_taller", "allow_on_submit": 1,
         "description": "El material va a la compañía de la orden (la del proyecto), no a un taller."},
        {"fieldname": "recoge_compania", "label": "Nosotros vamos por él", "fieldtype": "Check",
         "insert_after": "enviar_a_compania", "allow_on_submit": 1, "depends_on": "eval:doc.enviar_a_compania",
         "description": "La compañía recoge el material con el proveedor (el proveedor no lo envía)."},
        {"fieldname": "enviar_a_direccion", "label": "Dirección de envío", "fieldtype": "Link",
         "options": "Address", "insert_after": "recoge_compania", "allow_on_submit": 1,
         "depends_on": "eval:doc.enviar_a_taller || (doc.enviar_a_compania && !doc.recoge_compania)"},
    ]}, update=True)
    for campo in ("enviar_a_taller", "enviar_a_direccion"):
        nombre = frappe.db.get_value("Custom Field", {"dt": "Purchase Order", "fieldname": campo})
        if nombre:
            frappe.db.set_value("Custom Field", nombre, "hidden", 1)
    frappe.clear_cache(doctype="Purchase Order")
    frappe.clear_cache(doctype="Purchase Order Item")

    if not frappe.db.has_column("Purchase Order", "enviar_a_taller"):
        return
    frappe.db.sql("""
        update `tabPurchase Order Item` i
        join `tabPurchase Order` p on p.name = i.parent
        set i.enviar_a_taller = p.enviar_a_taller, i.enviar_a_direccion = p.enviar_a_direccion
        where ifnull(p.enviar_a_taller, '') != '' and ifnull(i.enviar_a_taller, '') = ''
    """)
