"""Pedir más material en la OC de materia prima, hasta 5 % (api/excedente_oc.py):
la cantidad propuesta de cada renglón (en unidades de stock) y el resumen de lo pedido
de más, que va en los avisos de aprobación. Las OC que ya existen toman como
propuesta su cantidad actual."""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({
        "Purchase Order Item": [
            {"fieldname": "stock_qty_propuesta", "label": "Cantidad propuesta (stock)", "fieldtype": "Float",
             "insert_after": "stock_qty", "read_only": 1, "no_copy": 1, "print_hide": 1,
             "description": "Lo que propuso el sistema para este renglón; se puede pedir hasta 5 % más."},
        ],
        "Purchase Order": [
            {"fieldname": "excedente_material", "label": "Pide más material", "fieldtype": "Small Text",
             "insert_after": "costeo", "read_only": 1, "no_copy": 1, "print_hide": 1},
        ],
    }, update=True)
    frappe.clear_cache(doctype="Purchase Order")
    frappe.clear_cache(doctype="Purchase Order Item")
    frappe.cache.hdel("table_columns", "tabPurchase Order Item")
    frappe.db.sql("""update `tabPurchase Order Item` poi join `tabPurchase Order` po on po.name = poi.parent
        set poi.stock_qty_propuesta = poi.stock_qty
        where po.is_subcontracted = 0 and ifnull(po.costeo, '') != '' and ifnull(poi.stock_qty_propuesta, 0) = 0""")
