"""Consumo por prenda en la orden de compra de materia prima (solo informativo).

En la pantalla de la OC (no en el PDF: es dato interno), arriba del desglose, sale
por cada material el consumo por prenda
que trae el costeo multiplicado por las prendas de cada talla del lote, con su
total, para revisar que lo pedido cuadre. No cambia nada de la orden.

Las prendas salen del reparto por talla del lote (api/tallas_lote.py); si el lote
no se repartió por talla, de las piezas del lote; y si la OC no es de un lote, de
la cantidad del costeo.
"""
import frappe
from frappe.utils import flt

from costeo_yelke.api import tallas_lote
from costeo_yelke.api.om_general import _clave_talla, _etiqueta_talla


def _prendas_del_lote(doc, lote_ref):
    """{producto: [{genero, talla, cantidad}]} de las prendas que cubre la OC."""
    reparto = tallas_lote.reparto_guardado(doc.name, doc)
    lotes = doc.get("tabla_lotes_costeo") or []
    if not lote_ref and len({r.lote_ref for r in lotes}) == 1:
        lote_ref = lotes[0].lote_ref
    if lote_ref and reparto.get(lote_ref):
        return {p: [{"genero": f.get("genero") or "", "talla": f.get("talla") or "",
                     "cantidad": flt(f.get("cantidad"))} for f in filas]
                for p, filas in reparto[lote_ref].items()}
    if lote_ref:
        piezas = {r.producto_terminado: flt(r.piezas) for r in lotes if r.lote_ref == lote_ref and flt(r.piezas)}
        if piezas:
            return {p: [{"genero": "", "talla": "Prendas", "cantidad": q}] for p, q in piezas.items()}
    # Sin lote: lo del costeo completo, con su desglose por talla si lo trae.
    out = {}
    for p in doc.get("costeo_producto") or []:
        filas = [{"genero": t.genero or "", "talla": _etiqueta_talla(t.talla), "cantidad": flt(t.qty)}
                 for t in (doc.get("tabla_tallas_costeo") or []) if t.finished_item == p.finished_item and flt(t.qty) > 0]
        resto = flt(p.qty) - sum(f["cantidad"] for f in filas)
        if resto > 0:
            filas.append({"genero": "", "talla": "Prendas" if not filas else "Sin desglose", "cantidad": resto})
        if filas:
            out[p.finished_item] = filas
    return out


def _etiqueta_producto(doc, producto, base_de):
    """«Tallas extra» para la variante de talla, vacío para el producto base."""
    return "Tallas extra" if base_de.get(producto) and base_de[producto] != producto else ""


def consumo_de_oc(po) -> list:
    """Para la pantalla de la OC (get de documento de compra). Por material de la OC: ``{item_code, item_name, uom, grupos,
    tallas, total, pedido, pedido_uom}``; cada grupo (género + producto) trae su
    consumo por prenda, las prendas por talla y el material por talla. Lista vacía
    cuando no aplica (OC de maquila, sin costeo o sin consumo capturado)."""
    doc_po = po if not isinstance(po, str) else frappe.get_doc("Purchase Order", po)
    costeo = doc_po.get("costeo")
    if doc_po.get("is_subcontracted") or not costeo or not frappe.db.exists("Costeo", costeo):
        return []
    try:
        doc = frappe.get_doc("Costeo", costeo)
        prendas = _prendas_del_lote(doc, doc_po.get("lote_ref"))
        if not prendas:
            return []
        base_de = {p.finished_item: (p.get("variante_talla_de") or p.finished_item) for p in doc.costeo_producto}
        out = []
        vistos = []
        for it in doc_po.items:
            if it.item_code in vistos:
                continue
            vistos.append(it.item_code)
            consumos = [d for d in doc.costeo_producto_detalle
                        if d.item == it.item_code and d.concept_type == "Materia Prima" and flt(d.internal_qty) > 0
                        and d.finished_item in prendas]
            if not consumos:
                continue
            grupos = {}
            uom = consumos[0].internal_uom or it.stock_uom
            for d in consumos:
                extra = _etiqueta_producto(doc, d.finished_item, base_de)
                for f in prendas[d.finished_item]:
                    g = grupos.setdefault((f["genero"] or "—", extra, d.finished_item),
                                          {"genero": f["genero"] or "—", "extra": extra, "producto": d.finished_item,
                                           "consumo": flt(d.internal_qty), "prendas": {}, "material": {}})
                    g["prendas"][f["talla"]] = g["prendas"].get(f["talla"], 0) + f["cantidad"]
                    g["material"][f["talla"]] = g["material"].get(f["talla"], 0) + f["cantidad"] * flt(d.internal_qty)
            vistas = []
            for g in grupos.values():
                for t in g["prendas"]:
                    if t not in vistas:
                        vistas.append(t)
            columnas = [t for _, t in sorted((_clave_talla(t, i), t) for i, t in enumerate(vistas))]
            orden_gen = {"caballero": 0, "dama": 1}
            filas = []
            for g in sorted(grupos.values(), key=lambda g: (orden_gen.get(g["genero"].lower(), 2), g["extra"] != "", g["producto"])):
                filas.append({"genero": g["genero"], "extra": g["extra"], "consumo": g["consumo"],
                              "prendas": [g["prendas"].get(t) for t in columnas],
                              "material": [g["material"].get(t) for t in columnas],
                              "total_prendas": sum(g["prendas"].values()),
                              "total_material": sum(g["material"].values())})
            pedido = sum(flt(x.stock_qty) for x in doc_po.items if x.item_code == it.item_code)
            total = sum(f["total_material"] for f in filas)
            out.append({"item_code": it.item_code, "item_name": it.item_name or it.item_code, "uom": uom,
                        "tallas": columnas, "filas": filas, "total": total,
                        "total_prendas": sum(f["total_prendas"] for f in filas),
                        "pedido": pedido, "pedido_uom": it.stock_uom, "diferencia": round(pedido - total, 3)})
        return out
    except Exception:
        # Es solo información: nunca debe impedir imprimir la orden.
        frappe.log_error(title="Consumo por prenda en la OC")
        return []
