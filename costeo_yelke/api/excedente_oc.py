"""Pedir MÁS material en una orden de compra de materia prima (hasta 5 %).

Quien compra (p. ej. Lupita) puede subir la cantidad de un renglón de la OC sobre lo
que el sistema propuso (lo que pide la solicitud de material del lote), con un TOPE
de 5 %. La OC de todos modos pasa por su doble validación (revisa → valida); lo que
se agrega aquí es que quien valida (Juan, Sandra) VEA en el aviso y en el panel que
se está pidiendo más, cuánto y en qué porcentaje.

- ``Purchase Order Item.stock_qty_propuesta``: la cantidad propuesta, en unidades de
  STOCK (así un cambio de UDM no la mueve). Se fija la primera vez que se guarda el
  renglón y ya no cambia.
- ``Purchase Order.excedente_material``: el resumen («CINTA …: 1,158 → 1,215 Metro
  (+57, +4.9 %)»), recalculado en cada guardado; vacío si no se pide de más.

Paquete completo (rollo, mazo…): si la UDM obliga a redondear hacia arriba, lo que
fuerza el paquete se permite aunque pase del 5 % (29 m en rollos de 100 m = 1 rollo),
pero no un paquete de más."""
import math

import frappe
from frappe import _
from frappe.utils import flt

TOPE_PCT = 5.0
_EPS = 1e-6


def _aplica(doc):
    return (doc.doctype == "Purchase Order" and not doc.get("is_subcontracted")
            and doc.get("costeo") and doc.meta.has_field("excedente_material"))


def _tope_stock(it, propuesta):
    """Máximo permitido en unidades de stock para el renglón."""
    tope = propuesta * (1 + TOPE_PCT / 100.0)
    cf = flt(it.conversion_factor) or 1.0
    if cf > 1:
        from costeo_yelke.api.costeo_api import _es_compra_por_paquete

        if _es_compra_por_paquete(it.item_code, it.uom):
            # Los paquetes mínimos que cubren lo propuesto, aunque pasen del 5 %.
            tope = max(tope, math.ceil(propuesta / cf - _EPS) * cf)
    return tope


def _fmt(n):
    n = flt(n, 3)
    return f"{n:,.3f}".rstrip("0").rstrip(".")


def renglones_excedente(doc):
    """[{item_code, item_name, propuesta, pedido, extra, pct, uom}] de lo pedido de más."""
    out = []
    for it in doc.get("items") or []:
        propuesta = flt(it.get("stock_qty_propuesta"))
        if propuesta <= 0:
            continue
        pedido = flt(it.get("stock_qty")) or flt(it.qty) * (flt(it.conversion_factor) or 1)
        extra = pedido - propuesta
        if extra <= _EPS * max(1.0, propuesta):
            continue
        out.append(frappe._dict(item_code=it.item_code, item_name=it.get("item_name") or it.item_code,
                                propuesta=propuesta, pedido=pedido, extra=extra,
                                pct=extra / propuesta * 100.0, uom=it.get("stock_uom") or it.uom))
    return out


def texto_excedente(filas):
    return "\n".join(
        _("{0}: de {1} a {2} {3} (+{4} {3}, +{5} %)").format(
            f.item_name, _fmt(f.propuesta), _fmt(f.pedido), f.uom, _fmt(f.extra), round(f.pct, 1))
        for f in filas)


def al_validar_oc(doc, method=None):
    """Hook validate de Purchase Order: fija la cantidad propuesta, aplica el tope del
    5 % y deja el resumen para los avisos de aprobación."""
    if not _aplica(doc):
        return
    for it in doc.get("items") or []:
        stock_qty = flt(it.get("stock_qty")) or flt(it.qty) * (flt(it.conversion_factor) or 1)
        if not flt(it.get("stock_qty_propuesta")) and stock_qty > 0:
            it.stock_qty_propuesta = stock_qty

    if doc.docstatus == 0:
        pasados = []
        for it in doc.get("items") or []:
            propuesta = flt(it.get("stock_qty_propuesta"))
            if propuesta <= 0:
                continue
            pedido = flt(it.get("stock_qty")) or flt(it.qty) * (flt(it.conversion_factor) or 1)
            tope = _tope_stock(it, propuesta)
            if pedido > tope + _EPS * max(1.0, tope):
                uom = it.get("stock_uom") or it.uom
                pasados.append(_("{0}: lo propuesto es {1} {2}; el máximo (+{3} %) es {4} {2} y pediste {5} {2} (+{6} %).").format(
                    it.get("item_name") or it.item_code, _fmt(propuesta), uom, _fmt(TOPE_PCT), _fmt(tope),
                    _fmt(pedido), round((pedido / propuesta - 1) * 100, 1)))
        if pasados:
            frappe.throw("<br>".join(pasados), title=_("Solo se puede pedir hasta {0} % más").format(_fmt(TOPE_PCT)))

    doc.excedente_material = texto_excedente(renglones_excedente(doc)) or None


def nota_para_aviso(doctype, name):
    """(sufijo del asunto, texto del mensaje) cuando una OC pide más material."""
    if doctype != "Purchase Order":
        return "", ""
    texto = frappe.db.get_value("Purchase Order", name, "excedente_material") \
        if frappe.db.has_column("Purchase Order", "excedente_material") else None
    if not (texto or "").strip():
        return "", ""
    doc = frappe.get_doc("Purchase Order", name)
    filas = renglones_excedente(doc)
    mayor = max((f.pct for f in filas), default=0)
    return (_(" · pide más material (+{0} %)").format(round(mayor, 1)),
            _("Pide más material que lo propuesto:") + "\n" + texto)
