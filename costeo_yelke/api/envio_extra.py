"""Mandarle al taller MÁS material del que pide su encargo, hasta lo que tiene el
PROYECTO según sus recibos (2026-12-09, pedido de Yelke).

Caso: la tela se compró directo para el taller de corte; se le manda toda la que
llegó (171 kg) aunque el encargo pida 164. El sobrante se queda en el almacén del
taller y el sistema ya lo sabe manejar: se descuenta en el siguiente envío o se
registra su devolución (_descontar_lo_que_ya_tiene_el_taller, sobrantes).

Tope de cada material = lo ACEPTADO en los recibos de compra del costeo (las OC de
materia prima del proyecto y sus recibos internos) MENOS lo ya enviado a talleres en
los encargos del costeo. Nunca sale del inventario general (otro proyecto).

- ``Subcontracting Order.envio_material_ajuste``: JSON {material: cantidad en unidad
  de stock} con lo que se le va a mandar; vacío = lo del encargo.
- La transferencia (costeo_api.sub_transferir_material) usa esa cantidad.
- El candado nativo de ERPNext (no mandar más que lo requerido) se cambia por este
  tope en los encargos del costeo (overrides/stock_entry_envio.py)."""
import json

import frappe
from frappe import _
from frappe.utils import flt


def _costeo_de_sco(sco):
    po = frappe.db.get_value("Subcontracting Order", sco, "purchase_order")
    return frappe.db.get_value("Purchase Order", po, "costeo") if po else None


def recibido_proyecto(costeo, item_code):
    """Lo aceptado del material en los recibos de compra del costeo (stock): los de sus
    OC de materia prima y los recibos internos (compra con otra razón social)."""
    interno = " or pr.costeo_origen = %(c)s" if frappe.db.has_column("Purchase Receipt", "costeo_origen") else ""
    return flt(frappe.db.sql(f"""select sum(pri.stock_qty) from `tabPurchase Receipt Item` pri
        join `tabPurchase Receipt` pr on pr.name = pri.parent
        left join `tabPurchase Order` po on po.name = pri.purchase_order
        where pri.docstatus = 1 and pri.item_code = %(i)s
          and ifnull(pri.return_qty_from_rejected_warehouse, 0) = 0
          and ((po.costeo = %(c)s and po.is_subcontracted = 0){interno})""",
                             {"i": item_code, "c": costeo})[0][0])


def enviado_proyecto(costeo, item_code, excepto=None):
    """Lo ya enviado del material a talleres en encargos del costeo (validado)."""
    return flt(frappe.db.sql("""select sum(sed.transfer_qty) from `tabStock Entry Detail` sed
        join `tabStock Entry` se on se.name = sed.parent
        join `tabSubcontracting Order` sco on sco.name = se.subcontracting_order
        join `tabPurchase Order` po on po.name = sco.purchase_order
        where se.docstatus = 1 and se.purpose = 'Send to Subcontractor' and sed.item_code = %s
          and po.costeo = %s and se.name != %s""", (item_code, costeo, excepto or ""))[0][0])


def tope_proyecto(costeo, item_code, excepto=None):
    """Cuánto de ese material del PROYECTO queda por mandar a talleres (stock)."""
    recibido = recibido_proyecto(costeo, item_code)
    if recibido <= 0:
        return None  # no es materia prima comprada por el proyecto (pieza de otra etapa)
    return max(recibido - enviado_proyecto(costeo, item_code, excepto), 0.0)


def ajustes_de(sco):
    raw = frappe.db.get_value("Subcontracting Order", sco, "envio_material_ajuste") \
        if frappe.db.has_column("Subcontracting Order", "envio_material_ajuste") else None
    try:
        return {k: flt(v) for k, v in (json.loads(raw) if raw else {}).items()}
    except Exception:
        return {}


def info_envio(sco_doc):
    """{material: {ajuste, tope_proyecto}} para la pantalla del encargo."""
    costeo = _costeo_de_sco(sco_doc.name)
    if not costeo:
        return {}
    aj = ajustes_de(sco_doc.name)
    borrador = frappe.db.get_value("Stock Entry", {"subcontracting_order": sco_doc.name,
                                                   "purpose": "Send to Subcontractor", "docstatus": 0}, "name")
    out = {}
    for code in {r.rm_item_code for r in sco_doc.supplied_items or []}:
        out[code] = {"envio_ajuste": aj.get(code), "tope_proyecto": tope_proyecto(costeo, code, excepto=borrador)}
    return out


@frappe.whitelist()
def guardar_envio_material(sco: str, rm_item_code: str, qty=None) -> dict:
    """Cuánto de un material se le manda al taller en este encargo (unidad de stock).
    ``qty`` vacío = lo que pide el encargo. Tope: lo que tiene el proyecto."""
    from costeo_yelke.roles import requiere_vista

    requiere_vista("talleres", "envios")
    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus != 1:
        frappe.throw(_("Valida el encargo primero."))
    if frappe.db.exists("Stock Entry", {"subcontracting_order": sco, "purpose": "Send to Subcontractor", "docstatus": 1}):
        frappe.throw(_("Ya se le envió material a este encargo: el ajuste se hace en un envío nuevo."))
    costeo = _costeo_de_sco(sco)
    requerido = sum(flt(r.required_qty) for r in doc.supplied_items if r.rm_item_code == rm_item_code)
    aj = ajustes_de(sco)
    if qty in (None, "", "null") or abs(flt(qty) - requerido) < 1e-6:
        aj.pop(rm_item_code, None)
    else:
        qty = flt(qty)
        if qty < 0:
            frappe.throw(_("La cantidad no puede ser negativa."))
        borrador = frappe.db.get_value("Stock Entry", {"subcontracting_order": sco,
                                                       "purpose": "Send to Subcontractor", "docstatus": 0}, "name")
        tope = tope_proyecto(costeo, rm_item_code, excepto=borrador) if costeo else None
        if qty > requerido and tope is None:
            frappe.throw(_("Solo se puede mandar de más materia prima comprada por este proyecto."))
        if tope is not None and qty > max(tope, requerido) + 1e-6:
            frappe.throw(_("Del proyecto solo quedan {0} por mandar de {1} (lo recibido en sus recibos de compra menos lo ya enviado a talleres).")
                         .format(round(tope, 3), rm_item_code))
        aj[rm_item_code] = qty
    frappe.db.set_value("Subcontracting Order", sco, "envio_material_ajuste", json.dumps(aj) if aj else None,
                        update_modified=False)
    # Si ya hay un envío en borrador, se le aplica de una vez.
    borrador = frappe.db.get_value("Stock Entry", {"subcontracting_order": sco,
                                                   "purpose": "Send to Subcontractor", "docstatus": 0}, "name")
    if borrador:
        se = frappe.get_doc("Stock Entry", borrador)
        aplicar_ajustes(se, sco)
        se.flags.ignore_permissions = True
        se.save()
    return {"ok": True, "ajustes": aj}


def aplicar_ajustes(se, sco):
    """Pone en la transferencia la cantidad elegida de cada material (el resto del
    reparto por renglón se respeta: lo extra va al renglón más grande)."""
    aj = ajustes_de(sco)
    if not aj:
        return
    for code, total in aj.items():
        filas = [it for it in se.items if it.item_code == code]
        if not filas:
            continue
        actual = sum(flt(f.qty) * (flt(f.conversion_factor) or 1) for f in filas)
        mayor = max(filas, key=lambda f: flt(f.qty))
        cf = flt(mayor.conversion_factor) or 1
        mayor.qty = flt(flt(mayor.qty) + (total - actual) / cf, mayor.precision("qty"))
        if mayor.qty < 0:
            mayor.qty = 0
        mayor.transfer_qty = flt(mayor.qty) * cf
