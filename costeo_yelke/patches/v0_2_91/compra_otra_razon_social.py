"""Compra con otra razón social (api/compra_intercompania.py,
docs/plan-compra-otra-razon-social.md).

1. Campos de la cadena interna: `oc_origen`, `costeo_origen` y `lote_origen` en la
   remisión, el recibo y las facturas internas, y en los renglones de la remisión el
   renglón de recibo y de OC de donde sale. Los internos NO usan el `costeo` nativo
   de la remisión / factura de venta (ese mueve entregado/facturado del proyecto).
2. Estado de aprobación en Remisión, Recibo y Factura de venta (los campos de
   v0_2_60): solo los INTERNOS pasan por Dirección (roles.nivel_aprobacion). Lo ya
   existente queda Aprobado (validado/cancelado) o Borrador, como en v0_2_60.
3. Relación interna entre las dos compañías del grupo, en los dos sentidos: un
   proveedor interno y un cliente interno que representan a cada una. Solo crea o
   ajusta; nunca borra. Idempotente.
"""
import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from costeo_yelke.patches.v0_2_60.campos_aprobacion import _campos as _campos_aprobacion

INTERNOS = ("Delivery Note", "Purchase Receipt", "Sales Invoice")


def _origen(insert_after):
    base = {"read_only": 1, "no_copy": 1, "allow_on_submit": 1, "print_hide": 1}
    return [
        {**base, "fieldname": "oc_origen", "label": "OC de origen (otra razón social)", "fieldtype": "Link",
         "options": "Purchase Order", "insert_after": insert_after, "search_index": 1},
        {**base, "fieldname": "costeo_origen", "label": "Costeo de origen", "fieldtype": "Link",
         "options": "Costeo", "insert_after": "oc_origen", "search_index": 1},
        {**base, "fieldname": "lote_origen", "label": "Lote de origen", "fieldtype": "Data",
         "insert_after": "costeo_origen"},
    ]


def execute():
    oculto = {"read_only": 1, "hidden": 1, "no_copy": 1, "print_hide": 1}
    campos = {
        "Delivery Note": _origen("customer"),
        "Purchase Receipt": _origen("supplier"),
        "Sales Invoice": _origen("customer"),
        "Purchase Invoice": _origen("supplier"),
        "Delivery Note Item": [
            {**oculto, "fieldname": "recibo_origen_item", "label": "Renglón del recibo de origen",
             "fieldtype": "Data", "insert_after": "item_code", "search_index": 1},
            {**oculto, "fieldname": "oc_origen_item", "label": "Renglón de la OC de origen",
             "fieldtype": "Data", "insert_after": "recibo_origen_item"},
        ],
    }
    for dt in INTERNOS:
        campos[dt] = campos[dt] + _campos_aprobacion()
    create_custom_fields(campos, ignore_validate=True, update=True)
    for dt in INTERNOS:
        frappe.clear_cache(doctype=dt)
        frappe.db.sql(f"""update `tab{dt}` set estado_aprobacion_yelke='Aprobado' where docstatus in (1, 2)""")
        frappe.db.sql(f"""update `tab{dt}` set estado_aprobacion_yelke='Borrador'
                          where docstatus = 0 and ifnull(estado_aprobacion_yelke, '') = ''""")

    companias = frappe.get_all("Company", pluck="name")
    if len(companias) != 2:
        return  # la relación interna es de las dos razones sociales del grupo
    a, b = companias
    for representa, otra in ((a, b), (b, a)):
        _proveedor_interno(representa, otra)
        _cliente_interno(representa, otra)


def _permitir(doc, compania):
    if not any(r.company == compania for r in doc.get("companies") or []):
        doc.append("companies", {"company": compania})


def _grupo(doctype, campo_settings, settings):
    return frappe.db.get_single_value(settings, campo_settings) or frappe.db.get_value(
        doctype, {"is_group": 0}, "name")


def _proveedor_interno(representa, compra):
    """Proveedor «<representa>» que representa a esa compañía y le vende a ``compra``."""
    nombre = frappe.db.get_value("Supplier", {"is_internal_supplier": 1, "represents_company": representa}, "name") \
        or frappe.db.get_value("Supplier", {"supplier_name": representa}, "name")
    doc = frappe.get_doc("Supplier", nombre) if nombre else frappe.new_doc("Supplier")
    if not nombre:
        doc.supplier_name = representa
        doc.supplier_group = _grupo("Supplier Group", "supplier_group", "Buying Settings")
        doc.supplier_type = "Company"
        doc.country = frappe.db.get_value("Company", representa, "country")
    doc.is_internal_supplier = 1
    doc.represents_company = representa
    if not doc.get("tax_id"):
        doc.tax_id = frappe.db.get_value("Company", representa, "tax_id")
    _permitir(doc, compra)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    doc.save() if nombre else doc.insert()


def _cliente_interno(representa, vende):
    """Cliente «<representa>» que representa a esa compañía y le compra a ``vende``."""
    nombre = frappe.db.get_value("Customer", {"is_internal_customer": 1, "represents_company": representa}, "name") \
        or frappe.db.get_value("Customer", {"customer_name": representa}, "name")
    doc = frappe.get_doc("Customer", nombre) if nombre else frappe.new_doc("Customer")
    if not nombre:
        doc.customer_name = representa
        doc.customer_group = _grupo("Customer Group", "customer_group", "Selling Settings")
        doc.territory = _grupo("Territory", "territory", "Selling Settings")
        doc.customer_type = "Company"
    doc.is_internal_customer = 1
    doc.represents_company = representa
    if not doc.get("tax_id"):
        doc.tax_id = frappe.db.get_value("Company", representa, "tax_id")
    _permitir(doc, vende)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    doc.save() if nombre else doc.insert()
