"""Orden de compra emitida con OTRA compañía que la del proyecto
(api/compra_intercompania.py, docs/plan-compra-otra-razon-social.md).

ERPNext exige que la OC sea de la misma compañía que la Solicitud de Material de la
que sale. Cuando la materia prima del proyecto se compra con la otra razón social,
la OC conserva su liga con la solicitud A PROPÓSITO: es lo que usa todo el control
por lote (lo pedido, los duplicados de «Generar OC», el neteo). Aquí solo se omite
esa comparación de compañía, y solo para esas órdenes; todo lo demás de ERPNext
(renglones, proyecto, cantidades) se valida igual.
"""
import math

from erpnext.buying.doctype.purchase_order.purchase_order import PurchaseOrder
from frappe.utils import flt


class PurchaseOrderYelke(PurchaseOrder):
    def compare_values(self, ref_doc, fields, doc=None):
        if "Material Request" in ref_doc and fields == [["company", "="]]:
            from costeo_yelke.api.compra_intercompania import es_compra_otra_compania

            if es_compra_otra_compania(self):
                ref_doc = {k: v for k, v in ref_doc.items() if k != "Material Request"}
                if not ref_doc:
                    return
        return super().compare_values(ref_doc, fields, doc)

    def limits_crossed_error(self, args, item, qty_or_amount):
        """ERPNext no deja que la OC pida ni una unidad más que el renglón de la
        Solicitud de Material (salvo a quien tenga el rol de sobre-recibo). En la OC
        de materia prima de un proyecto la regla es la de Yelke (api/excedente_oc.py):
        hasta 5 % más, o el redondeo al paquete completo que cubre lo pedido (rollo,
        mazo… un paquete de más como máximo). Dentro de eso se deja pasar; arriba,
        el error nativo de siempre."""
        if (qty_or_amount == "qty" and args.get("target_dt") == "Material Request Item"
                and not self.get("is_subcontracted") and self.get("costeo")):
            from costeo_yelke.api.excedente_oc import TOPE_PCT

            ref = flt(item.get(args["target_ref_field"]))
            pedido = flt(item.get(args["target_field"]))
            if ref > 0:
                tope = ref * (1 + TOPE_PCT / 100.0)
                fila = next((it for it in self.get("items") or []
                             if it.get("material_request_item") == item.get("name")), None)
                cf = flt(fila.conversion_factor) if fila else 1.0
                if fila and cf > 1:
                    from costeo_yelke.api.costeo_api import _es_compra_por_paquete

                    if _es_compra_por_paquete(fila.item_code, fila.uom):
                        tope = max(tope, math.ceil(ref / cf - 1e-6) * cf)
                if pedido <= tope + 1e-6 * max(1.0, tope):
                    return
        return super().limits_crossed_error(args, item, qty_or_amount)
