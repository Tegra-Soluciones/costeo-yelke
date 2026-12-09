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
        # Contra la OC y contra la Solicitud de Material: en ambos casos manda la regla
        # de Yelke (la OC ya viene acotada a +5 % o al paquete; el recibo a ±5 % de la
        # OC, con lo de más como rechazado).
        if qty_or_amount == "qty" and args.get("target_dt") in ("Purchase Order Item", "Material Request Item"):
            if any(frappe.db.get_value("Purchase Order", it.purchase_order, "costeo")
                   for it in self.get("items") or [] if it.get("purchase_order")):
                return
        return super().limits_crossed_error(args, item, qty_or_amount)


from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import PurchaseInvoice  # noqa: E402


class PurchaseInvoiceYelke(PurchaseInvoice):
    """Factura de lo recibido con hasta 5 % más que la OC del costeo: ERPNext la
    frena por «sobre-facturación» contra la OC. Lo que se factura ya viene acotado a
    lo aceptado en los recibos (costeo_api._recortar_a_no_facturado)."""

    def limits_crossed_error(self, args, item, qty_or_amount):
        if args.get("target_dt") in ("Purchase Order Item", "Purchase Receipt Item", "Material Request Item"):
            if any(frappe.db.get_value("Purchase Order", it.purchase_order, "costeo")
                   for it in self.get("items") or [] if it.get("purchase_order")):
                return
        return super().limits_crossed_error(args, item, qty_or_amount)
