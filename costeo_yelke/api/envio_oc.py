"""«Enviar a» en la orden de compra de materia prima, POR RENGLÓN (patch v0_2_89).

El proveedor puede mandar cada material directo al taller que lo va a usar (un envío
menos), y cada material puede ir a un taller distinto. Es solo una indicación impresa en la OC: en el sistema la compra entra al
almacén de Yelke y de ahí se manda al taller como siempre (recibo + envío al taller).

La sugerencia sale del flujo del costeo: el taller de cada encargo de maquila
(OC subcontratada) y la materia prima que pide el BOM de lo que hace. Si todavía no
hay órdenes de maquila, de las etapas del costeo.
"""
import frappe
from frappe import _
from frappe.utils import cint

from costeo_yelke.api.entregas_taller import direcciones_destino


def _talleres_por_material(costeo):
    """``{item_code: [proveedor, ...]}`` -- qué taller(es) consumen cada material, en
    el orden de sus órdenes de maquila."""
    out = {}

    def _poner(code, supplier):
        if code and supplier and supplier not in out.setdefault(code, []):
            out[code].append(supplier)

    pos = frappe.get_all("Purchase Order",
                         filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": ["<", 2]},
                         fields=["name", "supplier"], order_by="creation asc")
    boms = {}
    for po in pos:
        for it in frappe.get_all("Purchase Order Item", filters={"parent": po.name}, fields=["fg_item", "bom"]):
            bom = it.bom or (frappe.db.get_value("BOM", {"item": it.fg_item, "is_active": 1, "is_default": 1})
                             if it.fg_item else None)
            if not bom:
                continue
            if bom not in boms:
                boms[bom] = frappe.get_all("BOM Item", filters={"parent": bom}, pluck="item_code")
            for code in boms[bom]:
                _poner(code, po.supplier)
    if pos:
        return out

    # Sin órdenes de maquila todavía: de las etapas del costeo.
    from costeo_yelke.api.costeo_api import _match_material_stage

    doc = frappe.get_doc("Costeo", costeo)
    por_material = {}
    for r in doc.get("tabla_materiales_etapa") or []:
        if r.material_id and r.stage_id:
            por_material.setdefault(r.material_id, []).append(r.stage_id)
    for mat in doc.get("costeo_producto_detalle") or []:
        if mat.concept_type != "Materia Prima" or not mat.item:
            continue
        etapas = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == mat.finished_item]
        elegidas = [e for e in etapas if e.stage_id in por_material.get(mat.material_id, [])]
        if not elegidas:
            e = _match_material_stage(mat.etapa, etapas)
            # Sin etapa asignada: la(s) que arrancan de materia prima directa.
            elegidas = [e] if e else [x for x in etapas if not (x.recibe_de or "").strip()]
        for e in elegidas:
            _poner(mat.item, e.proveedor)
    return out


def direcciones_compania(company):
    """Direcciones de la compañía para «Enviar a»: las ligadas a la compañía que NO son
    también de un proveedor o cliente (en los datos hay direcciones de terceros ligadas
    a la compañía), con la principal de la compañía primero."""
    if not company:
        return []
    from frappe.contacts.doctype.address.address import get_company_address

    from costeo_yelke.api.entregas_taller import _direccion_texto

    filas = frappe.db.sql("""
        select a.name from tabAddress a
        join `tabDynamic Link` d on d.parent = a.name and d.parenttype = 'Address'
            and d.link_doctype = 'Company' and d.link_name = %s
        where ifnull(a.disabled, 0) = 0
          and not exists (select 1 from `tabDynamic Link` o where o.parent = a.name and o.parenttype = 'Address'
                          and o.link_doctype in ('Supplier', 'Customer'))
        order by a.is_shipping_address desc, a.is_primary_address desc, a.creation""", company, pluck=True)
    principal = get_company_address(company).get("company_address")
    if principal and principal in filas:
        filas.remove(principal)
        filas.insert(0, principal)
    out, vistos = [], set()
    for n in filas:
        texto = _direccion_texto(n)
        if texto and texto not in vistos:
            vistos.add(texto)
            out.append({"name": n, "texto": texto})
    return out


def sugerencia_envio(doc):
    """Talleres a los que puede ir el material de esta OC, con sus direcciones, y por
    material (``por_item``) los talleres que lo usan; ``sugerido`` por material = el
    único taller que lo usa (si hay uno)."""
    costeo = doc.get("costeo")
    if doc.get("is_subcontracted") or not costeo:
        return None
    por_material = _talleres_por_material(costeo)
    talleres = {}
    por_item = {}
    for it in doc.get("items") or []:
        usan = por_material.get(it.item_code, [])
        por_item[it.item_code] = {"talleres": usan, "sugerido": usan[0] if len(usan) == 1 else None}
        for s in usan:
            talleres.setdefault(s, []).append(it.item_name or it.item_code)
    # Cualquier taller del costeo puede elegirse en cualquier renglón (y los ya elegidos).
    for s in {x for v in por_material.values() for x in v}:
        talleres.setdefault(s, [])
    for it in doc.get("items") or []:
        if it.get("enviar_a_taller") and it.enviar_a_taller not in talleres:
            talleres[it.enviar_a_taller] = []
    return {
        "por_item": por_item,
        # La propia compañía de la orden (la del proyecto) y sus direcciones: la única
        # compañía que se puede elegir como destino.
        "compania": {"name": doc.get("company"), "direcciones": direcciones_compania(doc.get("company"))},
        "talleres": [{
            "supplier": s,
            "supplier_name": frappe.db.get_value("Supplier", s, "supplier_name") or s,
            "materiales": list(dict.fromkeys(mats)),
            "direcciones": direcciones_destino(doc.name, s),
        } for s, mats in talleres.items()],
    }


def prellenar_envio(doc, method=None):
    """before_insert de Purchase Order: cada renglón de materia prima nace con el
    taller que usa ese material (si lo usa uno solo) y su dirección. Se puede cambiar
    o dejar vacío (se manda a Yelke)."""
    items = doc.get("items") or []
    if not items or not items[0].meta.has_field("enviar_a_taller") or any(it.get("enviar_a_taller") for it in items):
        return
    try:
        sug = sugerencia_envio(doc)
    except Exception:
        # Es solo una sugerencia: nunca impide crear la orden.
        return
    if not sug:
        return
    dirs = {t["supplier"]: t["direcciones"] for t in sug["talleres"]}
    for it in items:
        taller = (sug["por_item"].get(it.item_code) or {}).get("sugerido")
        if taller:
            it.enviar_a_taller = taller
            it.enviar_a_direccion = dirs.get(taller)[0]["name"] if dirs.get(taller) else None


FORMAS_ENVIO = ("Recolección", "Paquetería", "Entrega del proveedor")


def aplicar_envio_renglon(doc, row, taller, direccion, compania=0, forma=None):
    """Fija «Enviar a» y su forma de envío en un renglón (sin guardar). ``compania`` =
    va a la compañía de la orden (la del proyecto, la única permitida). ``forma`` =
    Recolección | Paquetería | Entrega del proveedor. Sin taller ni compañía = sin
    indicar (y sin forma)."""
    from frappe.utils import cint

    taller = (taller or "").strip() or None
    direccion = (direccion or "").strip() or None
    compania = 1 if (cint(compania) and not taller) else 0
    forma = (forma or "").strip() or None
    if forma and forma not in FORMAS_ENVIO:
        frappe.throw(_("Forma de envío no válida: {0}.").format(forma))
    if taller and not frappe.db.exists("Supplier", taller):
        frappe.throw(_("El taller {0} no existe.").format(taller))
    if taller:
        validas = [d["name"] for d in direcciones_destino(doc.name, taller)]
    elif compania:
        validas = [d["name"] for d in direcciones_compania(doc.get("company"))]
    else:
        validas, direccion, forma = [], None, None
    if direccion and direccion not in validas:
        frappe.throw(_("La dirección {0} no es del destino elegido.").format(direccion))
    # Solo se escribe lo que de verdad cambió: pasar de "" a None contaba como cambio
    # y, en una OC ya revisada, borraba la revisión (aprobaciones.al_guardar).
    _poner(row, "enviar_a_taller", taller)
    _poner(row, "enviar_a_direccion", direccion)
    if row.meta.has_field("enviar_a_compania"):
        _poner(row, "enviar_a_compania", compania, numero=True)
        _poner(row, "recoge_compania", 0, numero=True)
    if row.meta.has_field("forma_envio"):
        _poner(row, "forma_envio", forma)


def _poner(row, campo, valor, numero=False):
    actual = cint(row.get(campo)) if numero else (row.get(campo) or None)
    nuevo = cint(valor) if numero else (valor or None)
    if actual != nuevo:
        row.set(campo, nuevo)


def aplicar_envio(doc, taller, direccion):
    """Compatibilidad: un mismo «Enviar a» para todos los renglones."""
    for row in doc.get("items") or []:
        aplicar_envio_renglon(doc, row, taller, direccion)


def texto_forma_envio(forma, compania=None):
    return {"Recolección": f"Recolección por {compania or 'nosotros'} con el proveedor",
            "Paquetería": "Envío por paquetería externa",
            "Entrega del proveedor": "Entrega del proveedor con sus propias unidades"}.get(forma or "", "")


def envio_renglon(row, doc=None):
    """Método jinja: «Enviar a» de un renglón y su forma de envío, para imprimirlo
    debajo del material. ``{"nombre", "direccion", "forma"}``; None si no se indicó."""
    if not hasattr(row, "get"):
        return None
    from costeo_yelke.api.impresion import direccion_lineas

    compania = (doc.get("company") if doc is not None else None) or ""
    taller = row.get("enviar_a_taller")
    if taller:
        nombre = frappe.db.get_value("Supplier", taller, "supplier_name") or taller
    elif row.get("enviar_a_compania"):
        nombre = compania
    else:
        return None
    forma = row.get("forma_envio") or ("Recolección" if row.get("recoge_compania") else "")
    return {"nombre": nombre, "direccion": direccion_lineas(row.get("enviar_a_direccion")),
            "forma": texto_forma_envio(forma, compania)}


def envio_impresion(doc):
    """«Enviar a» del ENCABEZADO (órdenes de antes del patch v0_2_89), o None. Ya no se
    usa cuando los renglones traen el suyo."""
    if any(r.get("enviar_a_taller") or r.get("enviar_a_compania") for r in (doc.get("items") or [])):
        return None
    taller = doc.get("enviar_a_taller")
    if not taller:
        return None
    from costeo_yelke.api.impresion import direccion_lineas

    return {"nombre": frappe.db.get_value("Supplier", taller, "supplier_name") or taller,
            "direccion": direccion_lineas(doc.get("enviar_a_direccion"))}
