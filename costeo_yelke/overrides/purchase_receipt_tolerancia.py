"""Recibo de compra del proyecto con tolerancia de ±5 % contra la OC
(api/contabilidad.validar_recepcion_contra_oc).

ERPNext no deja recibir ni una unidad más que la OC (salvo a quien tenga el rol de
sobre-recibo). En las OC del costeo la regla es la de Yelke: hasta 5 % más se acepta;
lo que pase de eso ya viene recortado como RECHAZADO (reclamación / devolución al
proveedor) por validar_recepcion_contra_oc. Por eso aquí se omite el candado nativo
solo para esas órdenes."""
import frappe
from erpnext.stock.doctype.purchase_receipt.purchase_receipt import PurchaseReceipt


class PurchaseReceiptYelke(PurchaseReceipt):
    def limits_crossed_error(self, args, item, qty_or_amount):
        if qty_or_amount == "qty" and args.get("target_dt") == "Purchase Order Item":
            po = frappe.db.get_value("Purchase Order Item", item.get("name"), "parent")
            if po and frappe.db.get_value("Purchase Order", po, "costeo"):
                return
        return super().limits_crossed_error(args, item, qty_or_amount)
