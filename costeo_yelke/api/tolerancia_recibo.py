"""Devolución al proveedor de lo que llegó de más de 5 % (rechazado al recibir, ver
api/contabilidad.validar_recepcion_contra_oc). Usa la devolución nativa de ERPNext
contra el almacén de rechazados: sale de «Devoluciones a proveedor», no del
inventario bueno."""
import frappe
from frappe import _
from frappe.utils import flt


@frappe.whitelist()
def devolver_rechazado(purchase_receipt: str) -> dict:
    from costeo_yelke.roles import requiere_vista
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
        make_purchase_return_against_rejected_warehouse,
    )

    requiere_vista("materia", "envios")
    pr = frappe.get_doc("Purchase Receipt", purchase_receipt)
    if pr.docstatus != 1:
        frappe.throw(_("Valida el recibo primero."))
    ya = frappe.db.get_value("Purchase Receipt", {"return_against": pr.name, "docstatus": ["<", 2],
                                                  "is_return": 1}, "name")
    if ya:
        return {"name": ya, "ya_existia": True}
    if not any(flt(i.rejected_qty) > 0 for i in pr.items):
        frappe.throw(_("Este recibo no tiene material rechazado por devolver."))
    ret = make_purchase_return_against_rejected_warehouse(pr.name)
    ret.flags.ignore_permissions = True
    ret.insert()
    ret.submit()
    pr.add_comment("Comment", _("Devolución al proveedor del excedente: {0}").format(ret.name))
    return {"name": ret.name}


def devoluciones_de(purchase_receipt):
    return frappe.get_all("Purchase Receipt", filters={"return_against": purchase_receipt, "docstatus": ["<", 2]},
                          fields=["name", "docstatus"])
