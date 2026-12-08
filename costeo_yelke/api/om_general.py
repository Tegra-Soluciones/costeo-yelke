"""Orden de manufactura GENERAL por producto (DocType "Orden Manufactura").

Una por producto BASE del costeo (su variante de talla entra como tallas). De ella se
arma la OM de cada orden de maquila (Purchase Order subcontratada):
  - la info general y las tallas van a TODOS los talleres;
  - procesos, observaciones, tablas de medidas y archivos solo a los talleres a los
    que se asignaron ("Para"; vacío = todos).
Un taller que trabaja varios productos recibe un registro por producto.

La OM de la orden de maquila NO se copia: se arma al momento (om_de_oc) desde la
general, así nunca se desincroniza. Costeos sin OM general siguen mostrando la OM
que se capturó directo en la orden de compra (campos om_* de Purchase Order).
"""
import json

import frappe
from frappe import _
from frappe.utils import flt

from costeo_yelke.api import tallas_lote
from costeo_yelke.api.impresion import validar_adjuntos_om, validar_imagenes_tablas
from costeo_yelke.api.costeo_api import _om_decode_tables, _om_encode_tables, get_om
from costeo_yelke.roles import requiere_vista

# La fecha requerida NO va aquí: la ficha de manufactura es una sola para todo el
# costeo y la fecha de entrega es de cada encargo (Subcontracting Order.schedule_date,
# capturada al abrir el lote), así que en la ficha solo podía estar mal o repetida.
# Info general (rediseño 2026-11-26): modelo de prenda, telas (tabla), qué lleva
# (checks) y aberturas (tabla). Los campos viejos (tela, color, forro, combinación,
# ubicación, número de aberturas) siguen en el DocType, ocultos, y ya no se capturan.
GENERAL = ["om_modelo", "om_bordado", "om_estampado", "om_sublimado", "om_reflejante", "om_dtf", "om_vinil"]
CHECKS = ["om_bordado", "om_estampado", "om_sublimado", "om_reflejante", "om_dtf", "om_vinil"]


def _lista(v):
    if isinstance(v, (list, tuple)):
        return [x for x in v if x]
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _base_de(doc, producto):
    for p in doc.costeo_producto:
        if p.finished_item == producto:
            return p.get("variante_talla_de") or producto
    return producto


def _productos_base(doc):
    """[(base, [base + sus variantes])] en el orden del costeo."""
    out = {}
    for p in doc.costeo_producto:
        if not p.finished_item:
            continue
        base = p.get("variante_talla_de") or p.finished_item
        out.setdefault(base, [base])
        if p.finished_item not in out[base]:
            out[base].append(p.finished_item)
    return list(out.items())


def _etiqueta_talla(texto):
    # "XXL - CAB-LETRA,3XL - CAB-LETRA" -> "XXL, 3XL"
    return ", ".join(t.split(" - ")[0].strip() for t in (texto or "").split(",") if t.strip())


def qty_por_producto_de_ov(sales_order):
    """{producto: cantidad} de una orden de venta, o None si no se dio ninguna.
    Un producto con tallas extraordinarias trae VARIOS renglones del mismo artículo,
    así que se suman (mismo criterio que get_reporte_final)."""
    if not sales_order:
        return None
    out = {}
    for r in frappe.get_all("Sales Order Item", filters={"parent": sales_order}, fields=["item_code", "qty"]):
        if r.item_code:
            out[r.item_code] = out.get(r.item_code, 0) + flt(r.qty)
    return out or None


def _desglose_ov(doc, sales_order):
    """Desglose por talla capturado en la OV (api/tallas_ov.py), con el género de
    cada producto tomado del costeo para las líneas viejas que no lo traen."""
    from costeo_yelke.api.tallas_ov import desglose_de_ov

    generos = {t.finished_item: t.genero for t in (doc.get("tabla_tallas_costeo") or []) if t.genero}
    return desglose_de_ov(sales_order, generos)


def ordenar_por_genero(filas):
    """Caballero primero, luego Dama, luego cualquier otro género y al final las filas
    sin género. Orden estable: dentro de cada género se respeta el orden de captura
    (las tallas del producto base y después las tallas extra de sus variantes)."""
    orden = {"caballero": 0, "dama": 1}
    def clave(f):
        g = (f.get("genero") or "").strip().lower()
        return orden.get(g, 2 if g else 3)
    return sorted(filas, key=clave)


_ORDEN_LETRAS = {t: i for i, t in enumerate(
    ["XXXS", "XXS", "XS", "CH", "S", "M", "MD", "G", "L", "EG", "XL", "XXL", "2XL", "XXXL", "3XL", "4XL", "5XL", "6XL", "7XL", "8XL"])}
_ORDEN_LETRAS["2XL"] = _ORDEN_LETRAS["XXL"]
_ORDEN_LETRAS["XXXL"] = _ORDEN_LETRAS["3XL"]


def _clave_talla(talla, i):
    """Orden de columnas: tallas de letra (XS, S, M… 3XL), luego numéricas de menor a
    mayor, y al final cualquier otra en el orden en que apareció."""
    t = (talla or "").strip().upper()
    if t in _ORDEN_LETRAS:
        return (0, _ORDEN_LETRAS[t], i)
    try:
        return (1, float(t), i)
    except ValueError:
        return (2, 0, i)


def matriz_tallas(filas_o_lotes):
    """Desglose de tallas en forma de tabla para la impresión: columnas = tallas,
    renglones = género (Caballero, Dama…), celda = cantidad.

    Recibe la lista de tallas (tallas_de_producto) o la lista de lotes
    (tallas_por_lote_de_producto). Devuelve
    ``{"tallas": [...], "bloques": [{"lote_ref", "schedule_date", "filas": [{"genero", "cantidades", "total"}], "total"}], "totales": [...], "total": n}``;
    sin lotes hay un solo bloque con lote_ref vacío. Las columnas son las mismas para
    todos los lotes."""
    datos = filas_o_lotes or []
    if datos and "tallas" in datos[0]:
        lotes = datos
    else:
        lotes = [{"lote_ref": "", "schedule_date": None, "tallas": datos}]
    vistas = []
    for l in lotes:
        for f in l.get("tallas") or []:
            t = f.get("talla") or "—"
            if t not in vistas:
                vistas.append(t)
    columnas = [t for _, t in sorted((_clave_talla(t, i), t) for i, t in enumerate(vistas))]
    bloques = []
    for l in lotes:
        por_gen = {}
        for f in ordenar_por_genero(l.get("tallas") or []):
            g = f.get("genero") or "—"
            celdas = por_gen.setdefault(g, {})
            t = f.get("talla") or "—"
            celdas[t] = celdas.get(t, 0) + flt(f.get("cantidad"))
        filas = [{"genero": g, "cantidades": [c.get(t) for t in columnas], "total": sum(c.values())}
                 for g, c in por_gen.items()]
        bloques.append({"lote_ref": l.get("lote_ref") or "", "schedule_date": l.get("schedule_date"),
                        "filas": filas, "total": sum(f["total"] for f in filas)})
    totales = [sum((f["cantidades"][i] or 0) for b in bloques for f in b["filas"]) for i in range(len(columnas))]
    return {"tallas": columnas, "bloques": bloques, "totales": totales, "total": sum(totales)}


def tallas_de_producto(doc, base, qty_ov=None, desglose=None):
    """Tallas heredadas del costeo para el producto base y sus variantes: lo que el
    costeo trae desglosado por talla, y el resto de cada producto como un renglón
    (la variante con su etiqueta de talla; la base, "Sin desglose").

    ``qty_ov`` ({producto: cantidad}, de qty_por_producto_de_ov) es la cantidad de la
    ORDEN DE VENTA activa. La ficha de manufactura es una sola por producto y la
    comparten todas las OV del costeo, pero las tallas que se le imprimen a cada
    taller tienen que ser las de la OV que está produciendo: si esa OV es una réplica
    con otra cantidad, el desglose se recalcula proporcional (mismo criterio que
    get_reporte_final) y los productos que no van en esa OV no aparecen. Sin
    ``qty_ov`` se usan las cantidades del costeo, como siempre."""
    filas = []
    productos = dict(_productos_base(doc)).get(base, [base])
    for prod in productos:
        p = next((x for x in doc.costeo_producto if x.finished_item == prod), None)
        if not p:
            continue
        if qty_ov is not None and prod not in qty_ov:
            continue  # este producto del costeo no forma parte de la OV activa
        if desglose and desglose.get(prod):
            # Desglose capturado en la Orden de Venta (tallas normales del producto
            # principal y tallas extra): manda sobre el del costeo. Ver api/tallas_ov.py.
            for f in desglose[prod]:
                filas.append({"producto": prod, "genero": f.get("genero") or "", "talla": f.get("talla") or "",
                              "cantidad": flt(f.get("cantidad"))})
            continue
        total_costeo = flt(p.qty)
        total = flt(qty_ov[prod]) if qty_ov is not None else total_costeo
        # Proporción OV/costeo: 1.0 cuando coinciden (el caso normal) o cuando el
        # costeo no trae cantidad, para no dividir entre cero.
        factor = (total / total_costeo) if (qty_ov is not None and total_costeo) else 1.0
        desde = len(filas)
        asignado = 0.0
        for t in (doc.get("tabla_tallas_costeo") or []):
            if t.finished_item != prod or flt(t.qty) <= 0:
                continue
            cantidad = round(flt(t.qty) * factor, 2) if factor != 1.0 else flt(t.qty)
            filas.append({"producto": prod, "genero": t.genero or "", "talla": _etiqueta_talla(t.talla),
                          "cantidad": cantidad})
            asignado += cantidad
        resto = round(total - asignado, 2)
        if resto > 0:
            etiqueta = p.get("talla_grupo_label") or ""
            genero = etiqueta.split(" ")[0] if etiqueta else ""
            talla = etiqueta[len(genero):].strip() if etiqueta else ("Sin desglose" if prod == base else prod)
            filas.append({"producto": prod, "genero": genero, "talla": talla or "Sin desglose", "cantidad": resto})
        elif resto and len(filas) > desde:
            # Sin renglón de resto, el redondeo al prorratear no puede cambiar el
            # total de la OV: la diferencia se absorbe en el último desglose.
            filas[-1]["cantidad"] = round(filas[-1]["cantidad"] + resto, 2)
    return ordenar_por_genero(filas)


def tallas_por_lote_de_producto(doc, base, qty_ov=None):
    """Las tallas del producto base y sus variantes repartidas por LOTE de entrega:
    ``[{lote_ref, schedule_date, tallas: [...], total}]``, en orden de entrega.

    La ficha de manufactura es UNA por producto y vale para todos los lotes -- por eso
    sigue existiendo tallas_de_producto con el desglose completo. Esto es lo que le
    pone al mismo dato el corte por lote, para que el taller vea en qué tanda le toca
    cada talla.

    Devuelve lista VACÍA mientras nadie haya repartido tallas por lote (ver
    api/tallas_lote.py): quien la consume debe entonces seguir usando el desglose de
    siempre, que es exactamente el comportamiento anterior."""
    productos = dict(_productos_base(doc)).get(base, [base])
    reparto = tallas_lote.reparto_guardado(doc.name, doc)
    if not reparto:
        return []
    fechas = tallas_lote.fechas_de_lote(doc.name, doc)
    refs = [ref for ref, por_prod in reparto.items() if any(p in por_prod for p in productos)]
    out = []
    for ref in tallas_lote.orden_lotes(refs, fechas):
        filas = []
        for prod in productos:
            if qty_ov is not None and prod not in qty_ov:
                continue  # este producto no va en la OV activa
            for f in (reparto[ref].get(prod) or []):
                filas.append({"producto": prod, "genero": f.get("genero") or "",
                              "talla": f.get("talla") or "", "cantidad": flt(f.get("cantidad"))})
        if filas:
            out.append({"lote_ref": ref,
                        "schedule_date": str(fechas.get(ref)) if fechas.get(ref) else None,
                        "tallas": ordenar_por_genero(filas), "total": sum(f["cantidad"] for f in filas)})
    return out


def talleres_de_producto(doc, base):
    productos = dict(_productos_base(doc)).get(base, [base])
    vistos = []
    for e in sorted(doc.get("tabla_etapas_costeo") or [], key=lambda e: (str(e.etapa or ""), e.idx)):
        if e.producto_terminado in productos and e.proveedor and e.proveedor not in vistos:
            vistos.append(e.proveedor)
    return vistos


def telas_de_producto(doc, base, om=None):
    """Las telas del producto base según su costeo (materiales con «Tela»), con lo que
    se capturó de cada una en la ficha (composición, color, ubicación).

    La principal es la de mayor consumo por prenda; las demás son secundarias. Se arma
    siempre desde el costeo: si cambia una tela allá, la ficha la sigue (lo capturado
    se conserva por artículo)."""
    guardadas = {t.tela: t for t in ((om.get("om_telas") if om else None) or [])}
    filas, vistos = [], set()
    for d in doc.get("costeo_producto_detalle") or []:
        if d.finished_item != base or d.get("tipo_material") != "Tela" or not d.item or d.item in vistos:
            continue
        vistos.add(d.item)
        g = guardadas.get(d.item)
        filas.append({
            "tela": d.item,
            "nombre": (g.nombre if g and g.nombre else None) or frappe.db.get_value("Item", d.item, "item_name") or d.item,
            "composicion": g.composicion if g else "", "color": g.color if g else "",
            "ubicacion": g.ubicacion if g else "",
            "consumo": flt(d.internal_qty), "uom": d.internal_uom or "", "principal": 0,
        })
    if filas:
        max(filas, key=lambda f: f["consumo"])["principal"] = 1
        filas.sort(key=lambda f: -f["principal"])  # la principal primero, las demás en el orden del costeo
    return filas


PIEZAS_TEJIDO = {"Cuellos y puños": ["Cuellos", "Puños"], "Cuellos": ["Cuellos"], "Puños": ["Puños"]}
BLOQUES = [("base", "Tallas base"), ("extra", "Tallas extra")]


def piezas_de_tejido(t):
    """Las piezas que lleva un tejido: cuellos, puños o lo que se escriba en «Otro»."""
    if t.get("corresponde") == "Otro":
        return [(t.get("otro") or "Otro").strip() or "Otro"]
    return PIEZAS_TEJIDO.get(t.get("corresponde") or "Cuellos y puños", ["Cuellos", "Puños"])


def desglose_tejido(t, tallas, base):
    """El desglose de un tejido como lo maneja Yelke (hoja «Cuellos y puños»): por género,
    dos bloques -- tallas base (las del producto base) y tallas extra (las de sus
    variantes) --, cada uno con su medida por pieza; y la solicitud al taller: piezas
    por medida y color. Cantidades: las tallas de la orden de venta (tallas_de_producto).

    ``t`` trae ``medidas`` = {pieza: {"Caballero|base": "40*8.5 cm", ...}}."""
    medidas = t.get("medidas") or {}
    if isinstance(medidas, str):
        medidas = json.loads(medidas or "{}")
    piezas = piezas_de_tejido(t)
    generos = []
    for f in tallas or []:
        g = f.get("genero") or "Sin género"
        if g not in generos:
            generos.append(g)
    out = []
    for g in generos:
        bloques = []
        for clave, titulo in BLOQUES:
            filas = [f for f in tallas if (f.get("genero") or "Sin género") == g
                     and ((f.get("producto") or base) == base) == (clave == "base")]
            tallas_b, vistos = [], {}
            for f in filas:
                if f["talla"] in vistos:
                    vistos[f["talla"]]["cantidad"] += flt(f.get("cantidad"))
                else:
                    vistos[f["talla"]] = {"talla": f["talla"], "cantidad": flt(f.get("cantidad"))}
                    tallas_b.append(vistos[f["talla"]])
            bloques.append({"clave": clave, "titulo": titulo, "tallas": tallas_b,
                            "subtotal": sum(x["cantidad"] for x in tallas_b),
                            "medidas": {pz: ((medidas.get(pz) or {}).get(f"{g}|{clave}") or "") for pz in piezas}})
        if not any(b["tallas"] for b in bloques):
            continue
        # Solicitud: una línea por pieza y medida (si los dos bloques llevan la misma
        # medida, se juntan); los puños se piden en pares.
        lineas = []
        for pz in piezas:
            por_medida = {}
            for b in bloques:
                if not b["tallas"] and not b["medidas"][pz]:
                    continue
                m = b["medidas"][pz]
                por_medida.setdefault(m, 0)
                por_medida[m] += b["subtotal"]
            for m, n in por_medida.items():
                nombre = f"Pares de puños {g.lower()}" if pz == "Puños" else f"{pz} {g.lower()}"
                lineas.append({"texto": f"{nombre}{(' medida ' + m) if m else ''}", "cantidad": n})
        out.append({"genero": g, "bloques": bloques, "total": sum(b["subtotal"] for b in bloques),
                    "titulo": " · ".join(x for x in [g, t.get("tipo_tejido"), (f"{t.get('hebras')} hebras" if t.get("hebras") else ""),
                                                      (f"color {t.get('color')}" if t.get("color") else "")] if x),
                    "solicitud": lineas})
    return out


def _tejidos(om):
    return [{"hebras": r.hebras, "tipo_tejido": r.tipo_tejido, "color": r.color,
             "corresponde": r.corresponde or "Cuellos y puños", "otro": r.otro,
             "medidas": json.loads(r.medidas or "{}"), "proveedor": r.proveedor, "imagen": r.imagen}
            for r in (om.get("om_tejidos") or [])]


def _om_doc(costeo, producto):
    name = frappe.db.get_value("Orden Manufactura", {"costeo": costeo, "producto": producto}, "name")
    return frappe.get_doc("Orden Manufactura", name) if name else None


def _serializar(om, doc=None):
    if not om:
        return None
    general = {f: om.get(f) for f in GENERAL}
    if not general.get("om_modelo"):
        general["om_modelo"] = frappe.db.get_value("Item", om.producto, "item_name") or om.producto
    return {
        "name": om.name,
        "general": general,
        "telas": telas_de_producto(doc or frappe.get_doc("Costeo", om.costeo), om.producto, om),
        "aberturas": [{"numero": r.numero, "ubicacion": r.ubicacion, "descripcion": r.descripcion}
                      for r in (om.get("om_aberturas_detalle") or [])],
        "bolsas": [{"numero": r.numero, "ubicacion": r.ubicacion, "descripcion": r.descripcion}
                   for r in (om.get("om_bolsas") or [])],
        "tejidos": _tejidos(om),
        "procesos": [{"nombre_proceso": r.nombre_proceso, "ubicacion": r.ubicacion, "colores": r.colores,
                      "descripcion": r.get("descripcion"), "medida": r.get("medida"),
                      "proveedores": _lista(r.proveedores)} for r in om.om_procesos],
        "observaciones": [{"texto": r.texto, "proveedores": _lista(r.proveedores)} for r in om.om_observaciones],
        "tablas": _om_decode_tables(om),
        "archivos": [{"archivo": r.archivo, "descripcion": r.descripcion, "proveedores": _lista(r.proveedores)}
                     for r in om.om_archivos],
    }


def exigir_om_para_validar(doc, method=None):
    """before_submit de Purchase Order: una orden a un taller (maquila) no se valida si
    falta la orden de manufactura general de algún producto de su orden de venta.

    Es la misma regla que la pantalla (omCompleta: cada producto de get_oms_generales
    con su ficha) puesta en el documento, para que tampoco pase por la aprobación de
    Dirección, el escritorio de ERPNext o cualquier API. Costeos sin productos base
    (no aplica) y órdenes de materia prima no se tocan."""
    if not doc.get("is_subcontracted") or not doc.get("costeo"):
        return
    sales_order = None
    if doc.get("production_plan"):
        sales_order = frappe.db.get_value("Production Plan Sales Order", {"parent": doc.production_plan}, "sales_order")
    productos = get_oms_generales(doc.costeo, sales_order).get("productos") or []
    faltan = [p["item_name"] or p["producto"] for p in productos if not p.get("om")]
    if faltan:
        frappe.throw(
            _("Falta capturar la orden de manufactura de: {0}. Sin ella la orden al taller no se puede validar "
              "(Producción · Preparar · Orden de manufactura).").format(", ".join(faltan)),
            title=_("Falta la orden de manufactura"))


@frappe.whitelist()
def get_oms_generales(costeo: str, sales_order: str = None) -> dict:
    """Las órdenes de manufactura generales del costeo, una por producto base, con sus
    talleres (para asignar) y sus tallas heredadas.

    ``sales_order``, si se manda, es la OV activa del SPA: la ficha es la misma para
    todas las OV del costeo, pero las tallas que se muestran son las de esa OV (ver
    tallas_de_producto). Sin ella, las del costeo completo, como siempre."""
    doc = frappe.get_doc("Costeo", costeo)
    qty_ov = qty_por_producto_de_ov(sales_order)
    desglose = _desglose_ov(doc, sales_order)
    out = []
    for base, productos in _productos_base(doc):
        tallas = tallas_de_producto(doc, base, qty_ov, desglose)
        if qty_ov is not None and not tallas:
            continue  # ningún producto de esta ficha va en la OV activa
        item_name = frappe.db.get_value("Item", base, "item_name") or base
        out.append({
            "producto": base,
            "item_name": item_name,
            # Para una ficha sin capturar: el modelo y las telas ya salen del costeo.
            "modelo": item_name,
            "telas": telas_de_producto(doc, base),
            "variantes": [p for p in productos if p != base],
            "talleres": talleres_de_producto(doc, base),
            "tallas": tallas,
            "tallas_lotes": tallas_por_lote_de_producto(doc, base, qty_ov),
            "om": _serializar(_om_doc(costeo, base), doc),
        })
    return {"productos": out, "sales_order": sales_order or None}


@frappe.whitelist()
def guardar_om_general(costeo: str, producto: str, datos) -> dict:
    requiere_vista("om")
    datos = json.loads(datos) if isinstance(datos, str) else (datos or {})
    doc = frappe.get_doc("Costeo", costeo)
    base = _base_de(doc, producto)
    om = _om_doc(costeo, base) or frappe.new_doc("Orden Manufactura")
    om.costeo, om.producto = costeo, base
    for f, v in (datos.get("general") or {}).items():
        if f in GENERAL:
            om.set(f, v or (0 if f in CHECKS else None))
    if not om.get("om_modelo"):
        om.om_modelo = frappe.db.get_value("Item", base, "item_name") or base
    # Telas: solo las del costeo (el artículo no se cambia aquí); se guarda lo capturado.
    capturadas = {t.get("tela"): t for t in (datos.get("telas") or []) if t.get("tela")}
    om.set("om_telas", [
        {"tela": t["tela"], "nombre": (capturadas.get(t["tela"]) or {}).get("nombre") or t["nombre"],
         "composicion": (capturadas.get(t["tela"]) or {}).get("composicion") or "",
         "color": (capturadas.get(t["tela"]) or {}).get("color") or "",
         "ubicacion": (capturadas.get(t["tela"]) or {}).get("ubicacion") or "",
         "principal": t["principal"]}
        for t in telas_de_producto(doc, base)])
    om.set("om_aberturas_detalle", [
        {"numero": int(flt(r.get("numero"))), "ubicacion": r.get("ubicacion"), "descripcion": r.get("descripcion")}
        for r in (datos.get("aberturas") or [])
        if (flt(r.get("numero")) or (r.get("ubicacion") or "").strip() or (r.get("descripcion") or "").strip())])
    om.set("om_tejidos", [
        {"hebras": r.get("hebras"), "tipo_tejido": r.get("tipo_tejido"), "color": r.get("color"),
         "corresponde": r.get("corresponde") or "Cuellos y puños", "otro": r.get("otro"),
         "medidas": json.dumps(r.get("medidas") or {}, ensure_ascii=False),
         "proveedor": r.get("proveedor") or None, "imagen": r.get("imagen")}
        for r in (datos.get("tejidos") or [])
        if any((str(r.get(k) or "")).strip() for k in ("hebras", "tipo_tejido", "color", "proveedor", "imagen"))])
    om.set("om_bolsas", [
        {"numero": int(flt(r.get("numero"))), "ubicacion": r.get("ubicacion"), "descripcion": r.get("descripcion")}
        for r in (datos.get("bolsas") or [])
        if (flt(r.get("numero")) or (r.get("ubicacion") or "").strip() or (r.get("descripcion") or "").strip())])
    # La tabla guardada lleva el corte por lote cuando ya se repartió (columna
    # "Lote"); si no, el desglose completo de siempre, con la columna vacía.
    por_lote = tallas_por_lote_de_producto(doc, base)
    om.set("om_tallas", [dict(f, lote=l["lote_ref"]) for l in por_lote for f in l["tallas"]]
           if por_lote else tallas_de_producto(doc, base))
    om.set("om_procesos", [
        {"proceso": f"Proceso {i}", "nombre_proceso": r.get("nombre_proceso"), "ubicacion": r.get("ubicacion"),
         "colores": r.get("colores"), "descripcion": r.get("descripcion"), "medida": r.get("medida"),
         "proveedores": ", ".join(_lista(r.get("proveedores")))}
        for i, r in enumerate(datos.get("procesos") or [], 1)
        if (r.get("nombre_proceso") or r.get("ubicacion") or r.get("colores") or r.get("descripcion") or r.get("medida"))])
    om.set("om_observaciones", [
        {"texto": r.get("texto"), "proveedores": ", ".join(_lista(r.get("proveedores")))}
        for r in (datos.get("observaciones") or []) if (r.get("texto") or "").strip()])
    validar_imagenes_tablas(datos.get("tablas"))
    _om_encode_tables(om, datos.get("tablas") or [])
    # Solo imagen simple o PDF: es lo único que el formato puede imprimir (la imagen
    # en la galería, el PDF unido al final como hojas aparte). Lo ya guardado antes
    # de esta regla se respeta -- ver validar_adjuntos_om.
    validar_adjuntos_om(datos.get("archivos"), [r.archivo for r in (om.get("om_archivos") or [])])
    om.set("om_archivos", [
        {"archivo": r.get("archivo"), "descripcion": r.get("descripcion"),
         "proveedores": ", ".join(_lista(r.get("proveedores")))}
        for r in (datos.get("archivos") or []) if r.get("archivo")])
    om.flags.ignore_permissions = True
    om.save()
    return {"ok": True, "name": om.name, "om": _serializar(om, doc)}


def _ov_de_oc(po_doc):
    """La orden de venta que produce una orden de maquila. Sus líneas traen
    ``sales_order`` (lo copia plan_crear_subcontratacion); las más viejas solo traen
    ``production_plan``, de donde se resuelve la OV por la tabla hija nativa. None si
    no se puede resolver: entonces se usan las cantidades del costeo, como antes."""
    for it in po_doc.items:
        if it.get("sales_order"):
            return it.get("sales_order")
    for it in po_doc.items:
        if it.get("production_plan"):
            so = frappe.db.get_value(
                "Production Plan Sales Order", {"parent": it.get("production_plan")}, "sales_order")
            if so:
                return so
    return None


def _para(fila_proveedores, supplier):
    lista = fila_proveedores if isinstance(fila_proveedores, list) else _lista(fila_proveedores)
    return not lista or supplier in lista


@frappe.whitelist()
def om_de_oc(po: str) -> list:
    """La OM de UNA orden de maquila: un registro por producto que trabaja ese taller,
    con la info general y tallas completas y solo lo asignado a su proveedor. Sin OM
    general, la que se capturó directo en la orden de compra (como antes)."""
    po_doc = frappe.get_doc("Purchase Order", po)
    costeo = po_doc.get("costeo")
    registros = []
    if costeo and frappe.db.exists("Costeo", costeo):
        doc = frappe.get_doc("Costeo", costeo)
        ov = _ov_de_oc(po_doc)
        qty_ov = qty_por_producto_de_ov(ov)
        desglose = _desglose_ov(doc, ov)
        bases = []
        for it in po_doc.items:
            prod = it.get("producto_terminado") or (it.get("fg_item") or "").split(" · ")[0]
            base = _base_de(doc, prod) if prod else None
            if base and base not in bases:
                bases.append(base)
        for base in bases:
            om = _serializar(_om_doc(costeo, base), doc)
            if not om:
                continue
            sup = po_doc.supplier
            tallas_r = tallas_de_producto(doc, base, qty_ov, desglose)
            registros.append({
                "tejidos": [dict(t, desglose=desglose_tejido(t, tallas_r, base))
                            for t in om["tejidos"] if t.get("proveedor") == sup],
                "producto": base,
                "item_name": frappe.db.get_value("Item", base, "item_name") or base,
                "general": om["general"],
                "telas": om["telas"],
                "aberturas": om["aberturas"],
                "bolsas": om["bolsas"],
                "tallas": tallas_r,
                "tallas_lotes": tallas_por_lote_de_producto(doc, base, qty_ov),
                "procesos": [r for r in om["procesos"] if _para(r["proveedores"], sup)],
                "observaciones": [r for r in om["observaciones"] if _para(r["proveedores"], sup)],
                "tablas": [t for t in om["tablas"] if _para(t.get("proveedores"), sup)],
                "archivos": [r for r in om["archivos"] if _para(r["proveedores"], sup)],
                "origen": "general",
            })
    if not registros:
        legacy = get_om(po)
        g = legacy.get("general") or {}
        if any(v for k, v in g.items() if k.startswith("om_")) or legacy.get("procesos") or legacy.get("tablas") or legacy.get("archivos") or g.get("om_observaciones"):
            registros.append({
                "producto": "", "item_name": "", "general": g, "tallas": [], "tallas_lotes": [],
                "procesos": legacy.get("procesos") or [],
                "observaciones": [{"texto": g.get("om_observaciones")}] if g.get("om_observaciones") else [],
                "tablas": legacy.get("tablas") or [], "archivos": legacy.get("archivos") or [],
                "tallas_caballero": legacy.get("tallas_caballero"), "tallas_dama": legacy.get("tallas_dama"),
                "origen": "orden_compra",
            })
    return registros


def om_general_registro(om_name: str) -> dict:
    """La ficha GENERAL de un producto, completa (sin filtrar por taller), para el
    formato «Orden de Manufactura General». Las tallas son las de la orden de venta que
    se pidió en la vista previa (frappe.flags.om_sales_order) o, sin ella, las del costeo."""
    om = frappe.get_doc("Orden Manufactura", om_name)
    doc = frappe.get_doc("Costeo", om.costeo)
    ov = frappe.flags.get("om_sales_order") or None
    qty_ov = qty_por_producto_de_ov(ov)
    tallas = tallas_de_producto(doc, om.producto, qty_ov, _desglose_ov(doc, ov))
    s = _serializar(om, doc)
    registro = dict(s, producto=om.producto, item_name=frappe.db.get_value("Item", om.producto, "item_name") or om.producto,
                    tallas=tallas, tallas_lotes=tallas_por_lote_de_producto(doc, om.producto, qty_ov),
                    tejidos=[dict(t, desglose=desglose_tejido(t, tallas, om.producto)) for t in s["tejidos"]],
                    origen="general")
    return {"registro": registro, "encabezado": {
        "name": om.name, "compañia": doc.get("compañia"), "creation": om.modified, "docstatus": 1,
        "costeo": doc.name, "cliente": doc.get("cliente") or doc.get("cliente_nuevo"), "sales_order": ov,
        "talleres": ", ".join(talleres_de_producto(doc, om.producto))}}


@frappe.whitelist()
def ver_om_general(costeo: str, producto: str, sales_order: str = None):
    """PDF de la ficha general de un producto (vista previa: todo lo de todos los
    talleres), con los PDF adjuntos unidos al final. Se abre en el navegador."""
    from costeo_yelke.api.impresion import hojas_de_archivos, unir_pdfs

    frappe.has_permission("Costeo", "read", doc=costeo, throw=True)
    doc = frappe.get_doc("Costeo", costeo)
    om = _om_doc(costeo, _base_de(doc, producto))
    if not om:
        frappe.throw(_("Guarda primero la orden de manufactura de este producto."))
    frappe.flags.om_sales_order = sales_order or None
    frappe.flags.om_imagenes_aparte = True
    try:
        principal = frappe.get_print("Orden Manufactura", om.name, print_format="Orden de Manufactura General", as_pdf=True)
    finally:
        frappe.flags.om_imagenes_aparte = False
    anexos = hojas_de_archivos(om.om_archivos)
    frappe.local.response.filename = f"Orden de manufactura general - {om.producto}.pdf"
    frappe.local.response.filecontent = unir_pdfs(principal, anexos)
    frappe.local.response.type = "pdf"
