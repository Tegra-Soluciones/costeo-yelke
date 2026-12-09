"""Desglose por TALLA (género y talla) de la entrega al cliente, por dirección.

Cada dirección del reparto (RepartoEntrega) lleva cuántas prendas de cada talla van
ahí; la remisión guarda ese desglose en ``Delivery Note Item.desglose_tallas`` (JSON
[{clave, etiqueta, genero, talla, cantidad}]).

Candados:
  · por talla: no más de lo que pide la OV para ese LOTE (reparto por talla del lote,
    api/tallas_lote.py; si el lote no se repartió por talla, lo de la OV), menos lo
    que ya va en remisiones de ese lote;
  · por producto: no más de lo producido y todavía no remisionado (el inventario del
    lote, costeo_api._entrega_de_lote) -- ese candado ya existe y se respeta."""
import json

import frappe
from frappe import _
from frappe.utils import flt


def _base_tallas(costeo, lote_ref, sales_order):
    """{producto: [{clave, etiqueta, genero, talla, cantidad}]} que le toca al lote."""
    from costeo_yelke.api.tallas_lote import desglose_ov, reparto_guardado

    doc = frappe.get_doc("Costeo", costeo)
    del_lote = (reparto_guardado(costeo, doc) or {}).get(lote_ref) or {}
    ov = desglose_ov(costeo, sales_order, doc) if sales_order else {}
    out = {}
    for prod in set(ov) | set(del_lote):
        filas = del_lote.get(prod)
        if filas:
            ref = {f["clave"]: f for f in (ov.get(prod) or [])}
            out[prod] = [dict(ref.get(f["clave"], {}), **f) for f in filas]
        else:
            out[prod] = [dict(f) for f in ov.get(prod) or []]
    return out


def _ya_remisionado(costeo, lote_ref, excepto=None):
    """{producto: {clave: cantidad}} en remisiones (borrador o validadas) del lote."""
    if not frappe.db.has_column("Delivery Note Item", "desglose_tallas"):
        return {}
    filas = frappe.db.sql("""select dni.item_code, dni.desglose_tallas from `tabDelivery Note Item` dni
        join `tabDelivery Note` dn on dn.name = dni.parent
        where dn.docstatus < 2 and dn.costeo = %s and dn.lote_ref = %s and dn.name != %s
          and ifnull(dni.desglose_tallas, '') != ''""", (costeo, lote_ref, excepto or ""), as_dict=True)
    out = {}
    for f in filas:
        try:
            for t in json.loads(f.desglose_tallas) or []:
                d = out.setdefault(f.item_code, {})
                d[t["clave"]] = d.get(t["clave"], 0) + flt(t.get("cantidad"))
        except Exception:
            continue
    return out


@frappe.whitelist()
def get_tallas_entrega(costeo: str, lote_ref: str, sales_order: str = None) -> dict:
    """{producto: [{clave, etiqueta, genero, talla, pendiente}]} por entregar del lote."""
    from costeo_yelke.roles import requiere_vista

    requiere_vista("entrega")
    if not sales_order:
        sales_order = frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name")
    base = _base_tallas(costeo, lote_ref, sales_order)
    ya = _ya_remisionado(costeo, lote_ref)
    out = {}
    for prod, filas in base.items():
        lista = []
        for f in filas:
            pend = flt(f.get("cantidad")) - flt((ya.get(prod) or {}).get(f["clave"]))
            lista.append({"clave": f["clave"], "etiqueta": f.get("etiqueta") or f.get("talla"),
                          "genero": f.get("genero") or "", "talla": f.get("talla") or "",
                          "pendiente": max(pend, 0)})
        if any(x["pendiente"] > 0 for x in lista):
            out[prod] = lista
    return {"sales_order": sales_order, "productos": out}


def validar_tallas_repartos(costeo, lote_ref, sales_order, repartos):
    """Candado por talla del reparto completo (todas las direcciones)."""
    info = get_tallas_entrega(costeo, lote_ref, sales_order)["productos"]
    suma = {}
    for r in repartos:
        for i in r.get("items") or []:
            tallas = i.get("tallas") or {}
            if not tallas:
                continue
            total = sum(flt(v) for v in tallas.values())
            if abs(total - flt(i.get("qty"))) > 0.001:
                frappe.throw(_("{0}: la suma de las tallas ({1}) no coincide con las prendas ({2}).")
                             .format(i["item_code"], total, i.get("qty")))
            for clave, q in tallas.items():
                if flt(q) < 0:
                    frappe.throw(_("Cantidades negativas no."))
                d = suma.setdefault(i["item_code"], {})
                d[clave] = d.get(clave, 0) + flt(q)
    for prod, por_clave in suma.items():
        pend = {f["clave"]: f for f in info.get(prod) or []}
        for clave, q in por_clave.items():
            if q <= 0:
                continue
            f = pend.get(clave)
            if not f:
                frappe.throw(_("{0}: la talla {1} no está en la orden de venta para este lote.").format(prod, clave))
            if q > f["pendiente"] + 0.001:
                frappe.throw(_("{0} · {1}: repartiste {2} y la orden de venta pide {3} para este lote.")
                             .format(prod, f["etiqueta"], q, f["pendiente"]))


def catalogo_tallas(costeo, lote_ref, sales_order):
    """{producto: {clave: {etiqueta, genero, talla}}} para guardar el desglose."""
    base = _base_tallas(costeo, lote_ref, sales_order)
    return {p: {f["clave"]: f for f in filas} for p, filas in base.items()}


def guardar_desglose_remision(dn_name, items, catalogo):
    """Guarda en la remisión el desglose por talla de cada producto."""
    info = {i["item_code"]: i["tallas"] for i in items or [] if i.get("tallas")}
    if not info:
        return
    for it in frappe.get_all("Delivery Note Item", filters={"parent": dn_name}, fields=["name", "item_code"]):
        tallas = info.pop(it.item_code, None)
        if not tallas:
            continue
        filas = []
        for clave, q in tallas.items():
            if flt(q) <= 0:
                continue
            ref = (catalogo.get(it.item_code) or {}).get(clave) or {}
            filas.append({"clave": clave, "etiqueta": ref.get("etiqueta") or clave, "genero": ref.get("genero") or "",
                          "talla": ref.get("talla") or "", "cantidad": flt(q)})
        frappe.db.set_value("Delivery Note Item", it.name, "desglose_tallas",
                            json.dumps(filas, ensure_ascii=False), update_modified=False)
