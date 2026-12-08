"""Orden de compra emitida con OTRA compañía que la del proyecto
(api/compra_intercompania.py, docs/plan-compra-otra-razon-social.md).

ERPNext exige que la OC sea de la misma compañía que la Solicitud de Material de la
que sale. Cuando la materia prima del proyecto se compra con la otra razón social,
la OC conserva su liga con la solicitud A PROPÓSITO: es lo que usa todo el control
por lote (lo pedido, los duplicados de «Generar OC», el neteo). Aquí solo se omite
esa comparación de compañía, y solo para esas órdenes; todo lo demás de ERPNext
(renglones, proyecto, cantidades) se valida igual.
"""
from erpnext.buying.doctype.purchase_order.purchase_order import PurchaseOrder


class PurchaseOrderYelke(PurchaseOrder):
    def compare_values(self, ref_doc, fields, doc=None):
        if "Material Request" in ref_doc and fields == [["company", "="]]:
            from costeo_yelke.api.compra_intercompania import es_compra_otra_compania

            if es_compra_otra_compania(self):
                ref_doc = {k: v for k, v in ref_doc.items() if k != "Material Request"}
                if not ref_doc:
                    return
        return super().compare_values(ref_doc, fields, doc)
