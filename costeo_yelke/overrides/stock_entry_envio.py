"""Envío a taller con MÁS material del que pide el encargo (api/envio_extra.py).

ERPNext no deja transferir más de lo requerido por el encargo (Buying Settings ›
over_transfer_allowance). En los encargos de un costeo, la materia prima comprada por
el proyecto se puede mandar hasta lo que el PROYECTO tiene según sus recibos; las
piezas de otras etapas siguen con el candado nativo."""
import frappe
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from frappe import _
from frappe.utils import flt


class StockEntryYelke(StockEntry):
    def validate_subcontract_order(self):
        sco = self.get("subcontracting_order")
        if self.purpose != "Send to Subcontractor" or not sco:
            return super().validate_subcontract_order()
        from costeo_yelke.api.envio_extra import _costeo_de_sco, tope_proyecto

        costeo = _costeo_de_sco(sco)
        if not costeo:
            return super().validate_subcontract_order()
        orden = frappe.get_doc("Subcontracting Order", sco)
        requerido, enviado = {}, {}
        for d in orden.supplied_items:
            requerido[d.rm_item_code] = requerido.get(d.rm_item_code, 0) + flt(d.required_qty)
            enviado[d.rm_item_code] = enviado.get(d.rm_item_code, 0) + flt(d.supplied_qty)
        esta = {}
        for it in self.items:
            code = it.original_item or it.item_code
            if code not in requerido:
                frappe.throw(_("{0} no está entre los materiales del encargo {1}.").format(code, sco))
            esta[code] = esta.get(code, 0) + flt(it.transfer_qty)
        for code, qty in esta.items():
            pendiente = max(requerido[code] - enviado.get(code, 0), 0.0)
            # Lo que pide el encargo siempre se puede mandar (redondeado a la unidad,
            # como siempre); DE MÁS, solo materia prima del proyecto y hasta su tope.
            limite = pendiente + 1.0
            tope = tope_proyecto(costeo, code, excepto=self.name)
            if tope is not None:
                limite = max(limite, tope)
            if qty > limite + 1e-6:
                if tope is None:
                    frappe.throw(_("{0}: se envían {1} y el encargo pide {2}.").format(code, round(qty, 3), round(pendiente, 3)))
                frappe.throw(_("{0}: se envían {1} pero del proyecto solo quedan {2} (sus recibos de compra menos lo ya enviado a talleres).")
                             .format(code, round(qty, 3), round(tope, 3)))
