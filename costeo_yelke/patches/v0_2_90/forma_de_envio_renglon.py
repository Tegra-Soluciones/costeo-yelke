"""«Forma de envío» por renglón de la orden de compra de materia prima, junto a su
«Enviar a» (api/envio_oc.py): Recolección (la compañía va por el material con el
proveedor), Paquetería (el proveedor lo manda por paquetería externa) o Entrega del
proveedor (con sus propias unidades). Se imprime en la orden; es informativo.
Reemplaza la casilla «Nosotros vamos por él» (recoge_compania), que se oculta y
pasa a «Recolección»."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({"Purchase Order Item": [
        {"fieldname": "forma_envio", "label": "Forma de envío", "fieldtype": "Select",
         "options": "\nRecolección\nPaquetería\nEntrega del proveedor", "insert_after": "enviar_a_direccion",
         "allow_on_submit": 1, "depends_on": "eval:doc.enviar_a_taller || doc.enviar_a_compania",
         "description": "Recolección = nosotros vamos por él con el proveedor. Paquetería = el proveedor lo manda por paquetería externa. Entrega del proveedor = con sus propias unidades."},
    ]}, update=True)
    for campo, cambios in (("recoge_compania", {"hidden": 1}),
                           ("enviar_a_direccion", {"depends_on": "eval:doc.enviar_a_taller || doc.enviar_a_compania"})):
        nombre = frappe.db.get_value("Custom Field", {"dt": "Purchase Order Item", "fieldname": campo})
        if nombre:
            frappe.db.set_value("Custom Field", nombre, cambios)
    frappe.clear_cache(doctype="Purchase Order Item")
    if frappe.db.has_column("Purchase Order Item", "recoge_compania"):
        frappe.db.sql("""update `tabPurchase Order Item` set forma_envio = 'Recolección'
                         where recoge_compania = 1 and ifnull(forma_envio, '') = ''""")
