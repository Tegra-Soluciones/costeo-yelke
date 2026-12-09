"""Comprar materia prima con OTRA razón social del grupo y pasarla a la del proyecto
(docs/plan-compra-otra-razon-social.md).

El proyecto (costeo, OV, solicitud de material, lotes, talleres, factura al cliente)
vive en UNA compañía: la del costeo (`Costeo.compañia`). Cuando el proveedor le
factura a la otra compañía del grupo, la OC se emite en ESA compañía («Compra con») y
después, como pasos aparte que el personal crea, revisa y Dirección valida:

    OC (otra) → Recibo (otra) → Remisión interna (otra → proyecto)
              → Recibo interno (proyecto) → [todo lo demás igual que hoy]

y en la bandeja de Facturas: factura de venta interna (otra) y factura de compra
interna (proyecto).

Límites (pedidos por Yelke):
  - La OC SOLO cambia de compañía. La liga con la solicitud de material se conserva
    (ver overrides/purchase_order_compania.py): así el neteo por lote, «Generar OC»
    y los duplicados siguen funcionando sin tocarlos.
  - Nada se crea solo al validar: los botones crean el borrador.
  - El material entra al proyecto por el RECIBO INTERNO, al almacén de materia prima
    del costeo, ligado a la solicitud de material: es el que cuenta como «recibido».
    El recibo de la otra compañía NO cuenta (se le quita la liga a la solicitud).
  - Venta interna AL COSTO: el precio del material en la OC (no la valuación del
    almacén, que puede traer flete). El flete NO se traslada: los documentos
    internos no llevan renglón de flete (candado `sin_flete_interno`).
  - Los documentos internos (remisión, recibo, factura de venta) pasan por la
    aprobación de Dirección (roles.nivel_aprobacion); la factura de compra ya pasaba.
  - Los internos NO llevan `costeo` en su campo nativo de remisión/factura (ese campo
    mueve el «entregado/facturado/cobrado» del proyecto): usan `costeo_origen`,
    `lote_origen` y `oc_origen`.
"""
import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate

from costeo_yelke.roles import requiere_vista

TOL = 0.0001


# ─────────────────────────────────────────────────────────────────────────────
# Compañías y terceros internos
# ─────────────────────────────────────────────────────────────────────────────

def compania_proyecto(costeo):
    return frappe.db.get_value("Costeo", costeo, "compañia") if costeo else None


def _po_de(po):
    return po if not isinstance(po, str) else frappe.get_doc("Purchase Order", po)


def es_compra_otra_compania(po) -> bool:
    """OC de materia prima de un costeo, emitida en una compañía que NO es la del
    proyecto."""
    if isinstance(po, str):
        d = frappe.db.get_value("Purchase Order", po, ["company", "costeo", "is_subcontracted"], as_dict=True)
        if not d:
            return False
        company, costeo, sub = d.company, d.costeo, d.is_subcontracted
    else:
        company, costeo, sub = po.get("company"), po.get("costeo"), po.get("is_subcontracted")
    if sub or not costeo:
        return False
    proyecto = compania_proyecto(costeo)
    return bool(proyecto and company and company != proyecto)


def _permitida(doctype_parte, nombre, compania):
    return bool(frappe.db.exists("Allowed To Transact With", {
        "parenttype": doctype_parte, "parent": nombre, "company": compania}))


def proveedor_interno(representa, en_compania):
    """Proveedor interno que representa a ``representa`` y puede operar con
    ``en_compania`` (la que compra)."""
    for s in frappe.get_all("Supplier", filters={"is_internal_supplier": 1, "represents_company": representa,
                                                  "disabled": 0}, pluck="name"):
        if _permitida("Supplier", s, en_compania):
            return s
    return None


def cliente_interno(representa, en_compania):
    """Cliente interno que representa a ``representa`` y puede operar con
    ``en_compania`` (la que vende)."""
    for c in frappe.get_all("Customer", filters={"is_internal_customer": 1, "represents_company": representa,
                                                  "disabled": 0}, pluck="name"):
        if _permitida("Customer", c, en_compania):
            return c
    return None


def companias_para_comprar(proyecto):
    """La del proyecto y las que tienen la relación interna completa con ella (pueden
    venderle: cliente interno en la otra y proveedor interno en la del proyecto)."""
    out = [proyecto]
    for c in frappe.get_all("Company", pluck="name"):
        if c != proyecto and proveedor_interno(c, proyecto) and cliente_interno(proyecto, c):
            out.append(c)
    return out


def es_documento_interno(doctype, doc) -> bool:
    """Remisión / factura de venta a un cliente interno, o recibo / factura de compra
    de un proveedor interno, de OTRA compañía (no traspasos dentro de la misma)."""
    if isinstance(doc, str):
        campos = {"Delivery Note": ["company", "customer"], "Sales Invoice": ["company", "customer"],
                  "Purchase Receipt": ["company", "supplier"], "Purchase Invoice": ["company", "supplier"]}.get(doctype)
        if not campos or not frappe.db.exists(doctype, doc):
            return False
        d = frappe.db.get_value(doctype, doc, campos, as_dict=True)
    else:
        d = doc
    if doctype in ("Delivery Note", "Sales Invoice"):
        parte = d.get("customer")
        if not parte:
            return False
        rep = frappe.db.get_value("Customer", parte, ["is_internal_customer", "represents_company"], as_dict=True)
        return bool(rep and rep.is_internal_customer and rep.represents_company
                    and rep.represents_company != d.get("company"))
    if doctype in ("Purchase Receipt", "Purchase Invoice"):
        parte = d.get("supplier")
        if not parte:
            return False
        rep = frappe.db.get_value("Supplier", parte, ["is_internal_supplier", "represents_company"], as_dict=True)
        return bool(rep and rep.is_internal_supplier and rep.represents_company
                    and rep.represents_company != d.get("company"))
    return False


def _almacen_mp(company, costeo=None):
    """Almacén de materia prima: el del costeo si es de esa compañía; si no, el de
    materia prima por defecto de la compañía."""
    if costeo:
        wh = frappe.db.get_value("Costeo", costeo, "almacen_materias_primas")
        if wh and frappe.db.get_value("Warehouse", wh, "company") == company:
            return wh
    from costeo_yelke.api.costeo_api import get_company_defaults

    wh = (get_company_defaults(company) or {}).get("almacen_materias_primas")
    if not wh:
        frappe.throw(_("La compañía {0} no tiene almacén de materia prima.").format(company))
    return wh


# ─────────────────────────────────────────────────────────────────────────────
# 1. «Compra con» en la OC
# ─────────────────────────────────────────────────────────────────────────────

def info_compra_con(po_doc):
    """Para la pantalla de la OC: compañía actual, la del proyecto, opciones y si se
    puede cambiar."""
    if po_doc.doctype != "Purchase Order" or po_doc.get("is_subcontracted") or not po_doc.get("costeo"):
        return None
    proyecto = compania_proyecto(po_doc.costeo)
    if not proyecto:
        return None
    opciones = companias_para_comprar(proyecto)
    if len(opciones) < 2 and po_doc.company == proyecto:
        return None
    recibos = frappe.db.exists("Purchase Receipt Item", {"purchase_order": po_doc.name, "docstatus": ["<", 2]})
    return {"actual": po_doc.company, "proyecto": proyecto, "opciones": opciones,
            "otra": po_doc.company != proyecto,
            "editable": po_doc.docstatus == 0 and not recibos}


@frappe.whitelist()
def cambiar_compania_oc(po: str, company: str) -> dict:
    """Emite la OC (en borrador, sin recibos) en otra compañía: crea la misma orden en
    ``company`` --con su folio, almacén, centro de costos e IVA-- y borra el borrador
    anterior. Conserva proveedor, renglones, cantidades, UDM, precios, «Enviar a» y la
    liga con la solicitud de material. Regresa el nombre de la orden nueva."""
    requiere_vista("materia")
    old = frappe.get_doc("Purchase Order", po)
    if old.docstatus != 0:
        frappe.throw(_("Solo se puede cambiar la compañía de una orden en borrador."))
    if old.get("is_subcontracted") or not old.get("costeo"):
        frappe.throw(_("Solo aplica a órdenes de materia prima de un proyecto."))
    if company == old.company:
        return {"name": old.name}
    proyecto = compania_proyecto(old.costeo)
    if company not in companias_para_comprar(proyecto):
        frappe.throw(_("No se puede comprar con {0}: falta su relación interna con {1}.").format(company, proyecto))
    if frappe.db.exists("Purchase Receipt Item", {"purchase_order": old.name, "docstatus": ["<", 2]}):
        frappe.throw(_("La orden ya tiene recibos: no se puede cambiar de compañía."))

    from costeo_yelke.api.costeo_api import _aplicar_impuestos_doc

    lote_ref = old.get("lote_ref")
    new = frappe.copy_doc(old)
    new.company = company
    # El folio lleva la abreviatura de la compañía (SI-OC-…): la copia traía la de antes.
    if new.meta.has_field("custom_abbr"):
        new.custom_abbr = frappe.get_cached_value("Company", company, "abbr")
    wh = _almacen_mp(company, old.costeo)
    cc = frappe.get_cached_value("Company", company, "cost_center")
    if new.meta.has_field("set_warehouse"):
        new.set_warehouse = wh
    if new.meta.has_field("cost_center"):
        new.cost_center = cc
    for it in new.items:
        it.warehouse = wh
        it.cost_center = cc
        it.expense_account = None
    # IVA de la compañía nueva (el flete de la OC, si lo hubiera, NO se cambia de
    # compañía: se quita y se captura en el recibo, como siempre).
    new.set("taxes", [])
    new.taxes_and_charges = None
    _aplicar_impuestos_doc(new)
    # Direcciones de la compañía que compra (facturación / envío de la OC).
    from frappe.contacts.doctype.address.address import get_company_address

    dir_compania = get_company_address(company).get("company_address")
    for campo in ("billing_address", "shipping_address"):
        if new.meta.has_field(campo):
            new.set(campo, dir_compania)
    for campo in ("billing_address_display", "shipping_address_display"):
        if new.meta.has_field(campo):
            new.set(campo, None)
    new.flags.ignore_permissions = True
    new.insert()
    if lote_ref and new.meta.has_field("lote_ref"):
        new.db_set("lote_ref", lote_ref, update_modified=False)
    new.add_comment("Info", _("Orden emitida con {0} (antes {1}, borrador {2}).").format(company, old.company, old.name))
    frappe.delete_doc("Purchase Order", old.name, ignore_permissions=True)
    return {"name": new.name, "company": company}


# ─────────────────────────────────────────────────────────────────────────────
# 2. Recibo de la compañía que compró (lo llama costeo_api.crear_recibo_oc)
# ─────────────────────────────────────────────────────────────────────────────

def ajustar_recibo_otra_compania(pr, po_doc):
    """El recibo de una OC comprada con otra compañía entra al almacén de materia prima
    de ESA compañía y NO lleva la liga a la solicitud de material: el material todavía
    no es del proyecto (entra con el recibo interno)."""
    wh = _almacen_mp(po_doc.company, po_doc.costeo)
    pr.set_warehouse = wh
    for it in pr.items:
        it.warehouse = wh
        it.material_request = None
        it.material_request_item = None


# ─────────────────────────────────────────────────────────────────────────────
# Estado de la cadena interna de una OC
# ─────────────────────────────────────────────────────────────────────────────

def _recibos_validados(po):
    return list(dict.fromkeys(frappe.get_all(
        "Purchase Receipt Item", filters={"purchase_order": po, "docstatus": 1, "parenttype": "Purchase Receipt"},
        pluck="parent")))


def _remitido_por_recibo_item(po):
    """{pr_item: qty en UDM de stock ya remitida (remisiones vivas)}."""
    out = {}
    for r in frappe.db.sql("""select dni.recibo_origen_item, sum(dni.stock_qty) q
                                from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
                               where dn.oc_origen = %s and dn.docstatus < 2 and ifnull(dni.recibo_origen_item, '') != ''
                            group by dni.recibo_origen_item""", po, as_dict=True):
        out[r.recibo_origen_item] = flt(r.q)
    return out


def remisiones_de_oc(po):
    return frappe.get_all("Delivery Note", filters={"oc_origen": po, "docstatus": ["<", 2]},
                          fields=["name", "docstatus", "estado_aprobacion_yelke", "posting_date", "grand_total"],
                          order_by="creation asc")


def recibos_internos_de_oc(po):
    return frappe.get_all("Purchase Receipt", filters={"oc_origen": po, "docstatus": ["<", 2]},
                          fields=["name", "docstatus", "estado_aprobacion_yelke", "posting_date", "grand_total",
                                  "inter_company_reference"],
                          order_by="creation asc")


def recibido_interno_por_item(po):
    """{item_code: stock_qty} que ya entró al proyecto por recibos internos validados."""
    out = {}
    for r in frappe.db.sql("""select pri.item_code, sum(pri.stock_qty) q
                                from `tabPurchase Receipt Item` pri join `tabPurchase Receipt` pr on pr.name = pri.parent
                               where pr.oc_origen = %s and pr.docstatus = 1
                            group by pri.item_code""", po, as_dict=True):
        out[r.item_code] = flt(r.q)
    return out


def estado_interno_oc(po) -> dict:
    """Pasos internos de una OC comprada con otra compañía, para el panel del lote."""
    po_doc = _po_de(po)
    if not es_compra_otra_compania(po_doc):
        return {"aplica": False}
    proyecto = compania_proyecto(po_doc.costeo)
    recibido_otra = 0.0
    for pr in _recibos_validados(po_doc.name):
        recibido_otra += flt(frappe.db.sql("select sum(stock_qty) from `tabPurchase Receipt Item` where parent=%s",
                                           pr)[0][0])
    remitido = sum(_remitido_por_recibo_item(po_doc.name).values())
    rems = remisiones_de_oc(po_doc.name)
    rints = recibos_internos_de_oc(po_doc.name)
    remitido_validado = flt(frappe.db.sql("""select sum(dni.stock_qty) from `tabDelivery Note Item` dni
        join `tabDelivery Note` dn on dn.name = dni.parent where dn.oc_origen=%s and dn.docstatus=1""",
                                          po_doc.name)[0][0])
    interno = sum(recibido_interno_por_item(po_doc.name).values())
    pedido = sum(flt(it.stock_qty) for it in po_doc.items)
    return {
        "aplica": True, "compania_compra": po_doc.company, "compania_proyecto": proyecto,
        "pedido": pedido, "recibido_otra": recibido_otra,
        "por_remitir": max(0.0, recibido_otra - remitido),
        "remisiones": rems, "recibos_internos": rints,
        "remitido_validado": remitido_validado, "recibido_interno": interno,
        "por_recibir_interno": max(0.0, remitido_validado - interno),
        "remision_completa": recibido_otra > TOL and recibido_otra - remitido_validado <= TOL
                             and remitido_validado >= pedido - 0.001 * max(pedido, 1),
        "interno_completo": interno > TOL and interno >= pedido - 0.001 * max(pedido, 1),
        "facturacion": facturacion_interna_de_oc(po_doc.name),
    }


def facturacion_interna_de_oc(po) -> dict:
    """Lo que falta FACTURAR entre compañías de una OC comprada con otra razón social:
    la venta interna (por cada remisión interna validada) y la compra interna (por
    cada recibo interno validado) que todavía no tienen su factura validada. Es el
    aviso de «queda pendiente facturar» del lote, del panel y de la bandeja."""
    venta = compra = 0
    monto_venta = monto_compra = 0.0
    for dn in frappe.get_all("Delivery Note", filters={"oc_origen": po, "docstatus": 1},
                             fields=["name", "base_net_total"]):
        if not frappe.db.get_value("Sales Invoice Item", {"delivery_note": dn.name, "docstatus": 1}, "parent"):
            venta += 1
            monto_venta += flt(dn.base_net_total)
    for pr in frappe.get_all("Purchase Receipt", filters={"oc_origen": po, "docstatus": 1},
                             fields=["name", "base_net_total"]):
        if not frappe.db.get_value("Purchase Invoice Item", {"purchase_receipt": pr.name, "docstatus": 1}, "parent"):
            compra += 1
            monto_compra += flt(pr.base_net_total)
    # La venta y la compra interna son el MISMO CFDI visto desde cada compañía: el
    # importe pendiente es uno solo (el mayor de los dos lados), no la suma.
    return {"venta_pendientes": venta, "compra_pendientes": compra, "pendientes": venta + compra,
            "monto": max(monto_venta, monto_compra)}


# ─────────────────────────────────────────────────────────────────────────────
# 3. Remisión interna (compañía que compró → proyecto)
# ─────────────────────────────────────────────────────────────────────────────

@frappe.whitelist()
def crear_remision_interna(po: str) -> dict:
    """Borrador de la remisión interna con lo RECIBIDO por la compañía que compró y
    aún no remitido. Precio al costo: el del material en la OC. Sin flete."""
    requiere_vista("materia", "envios")
    po_doc = frappe.get_doc("Purchase Order", po)
    if not es_compra_otra_compania(po_doc) or po_doc.docstatus != 1:
        frappe.throw(_("La orden {0} no es una compra con otra razón social validada.").format(po))
    borrador = frappe.db.get_value("Delivery Note", {"oc_origen": po, "docstatus": 0}, "name")
    if borrador:
        return {"name": borrador, "ya_existia": True}
    proyecto = compania_proyecto(po_doc.costeo)
    cliente = cliente_interno(proyecto, po_doc.company)
    if not cliente:
        frappe.throw(_("Falta el cliente interno {0} en {1}.").format(proyecto, po_doc.company))
    remitido = _remitido_por_recibo_item(po)
    precio = {it.name: it for it in po_doc.items}

    dn = frappe.new_doc("Delivery Note")
    dn.company = po_doc.company
    dn.customer = cliente
    dn.posting_date = nowdate()
    dn.currency = po_doc.currency
    dn.conversion_rate = flt(po_doc.conversion_rate) or 1
    dn.oc_origen = po
    dn.costeo_origen = po_doc.costeo
    dn.lote_origen = po_doc.get("lote_ref")
    for pr in _recibos_validados(po):
        for r in frappe.get_all("Purchase Receipt Item", filters={"parent": pr, "purchase_order": po},
                                fields=["name", "item_code", "item_name", "qty", "stock_qty", "uom", "stock_uom",
                                        "conversion_factor", "warehouse", "purchase_order_item"]):
            pend_stock = flt(r.stock_qty) - remitido.get(r.name, 0.0)
            if pend_stock <= TOL:
                continue
            cf = flt(r.conversion_factor) or 1.0
            poi = precio.get(r.purchase_order_item)
            dn.append("items", {
                "item_code": r.item_code, "item_name": r.item_name,
                "qty": pend_stock / cf, "uom": r.uom, "stock_uom": r.stock_uom, "conversion_factor": cf,
                "rate": flt(poi.rate) if poi else 0.0, "warehouse": r.warehouse,
                "recibo_origen_item": r.name, "oc_origen_item": r.purchase_order_item,
            })
    if not dn.items:
        frappe.throw(_("No hay material recibido pendiente de remitir en la orden {0}.").format(po))
    # ERPNext solo deja remitir/facturar artículos «de venta»; la materia prima nace
    # solo «de compra». Venderla a la otra compañía del grupo la vuelve vendible
    # (dato del artículo, no cambia su costo ni su inventario).
    for code in {it.item_code for it in dn.items}:
        if not frappe.db.get_value("Item", code, "is_sales_item"):
            frappe.db.set_value("Item", code, "is_sales_item", 1, update_modified=False)
    dn.set_warehouse = dn.items[0].warehouse
    _impuestos_venta(dn)
    dn.flags.ignore_permissions = True
    dn.insert()
    return {"name": dn.name}


def _impuestos_venta(doc):
    from erpnext.controllers.accounts_controller import get_taxes_and_charges

    from costeo_yelke.api.costeo_api import _get_sales_tax_template

    tpl = _get_sales_tax_template(doc.company)
    doc.set("taxes", [])
    doc.taxes_and_charges = tpl
    for t in (get_taxes_and_charges("Sales Taxes and Charges Template", tpl) or []) if tpl else []:
        doc.append("taxes", t)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Recibo interno en la compañía del proyecto
# ─────────────────────────────────────────────────────────────────────────────

@frappe.whitelist()
def crear_recibo_interno(remision: str) -> dict:
    """Borrador del recibo interno en la compañía del proyecto, desde una remisión
    interna validada: entra al almacén de materia prima del costeo, ligado a la
    solicitud de material del lote (así cuenta como «recibido»). Sin flete."""
    requiere_vista("materia", "envios")
    dn = frappe.get_doc("Delivery Note", remision)
    if dn.docstatus != 1 or not dn.get("oc_origen"):
        frappe.throw(_("Valida primero la remisión interna {0}.").format(remision))
    borrador = frappe.db.get_value("Purchase Receipt", {"inter_company_reference": remision, "docstatus": 0}, "name")
    if borrador:
        return {"name": borrador, "ya_existia": True}
    po_doc = frappe.get_doc("Purchase Order", dn.oc_origen)
    proyecto = compania_proyecto(po_doc.costeo)
    proveedor = proveedor_interno(dn.company, proyecto)
    if not proveedor:
        frappe.throw(_("Falta el proveedor interno {0} en {1}.").format(dn.company, proyecto))
    wh = frappe.db.get_value("Costeo", po_doc.costeo, "almacen_materias_primas")
    if not wh or frappe.db.get_value("Warehouse", wh, "company") != proyecto:
        frappe.throw(_("El costeo {0} no tiene almacén de materia prima de {1}.").format(po_doc.costeo, proyecto))
    poi = {it.name: it for it in po_doc.items}

    pr = frappe.new_doc("Purchase Receipt")
    pr.company = proyecto
    pr.supplier = proveedor
    pr.posting_date = nowdate()
    pr.currency = dn.currency
    pr.conversion_rate = flt(dn.conversion_rate) or 1
    pr.set_warehouse = wh
    pr.inter_company_reference = dn.name
    pr.oc_origen = po_doc.name
    pr.costeo_origen = po_doc.costeo
    pr.lote_origen = po_doc.get("lote_ref")
    for it in dn.items:
        pend = flt(it.qty) - flt(it.get("received_qty"))
        if pend <= TOL:
            continue
        origen = poi.get(it.get("oc_origen_item"))
        pr.append("items", {
            "item_code": it.item_code, "item_name": it.item_name, "qty": pend, "received_qty": pend,
            "uom": it.uom, "stock_uom": it.stock_uom, "conversion_factor": it.conversion_factor,
            "rate": it.rate, "warehouse": wh, "delivery_note_item": it.name,
            "material_request": origen.material_request if origen else None,
            "material_request_item": origen.material_request_item if origen else None,
        })
    if not pr.items:
        frappe.throw(_("La remisión {0} ya se recibió completa.").format(remision))
    from costeo_yelke.api.costeo_api import _aplicar_impuestos_doc

    _aplicar_impuestos_doc(pr)
    pr.flags.ignore_permissions = True
    pr.flags.ignore_mandatory = True
    pr.insert()
    return {"name": pr.name}


@frappe.whitelist()
def crear_recibo_interno_de_oc(po: str) -> dict:
    """El recibo interno de la primera remisión interna validada de la OC que aún
    tenga algo por recibir (o el borrador abierto)."""
    requiere_vista("materia", "envios")
    borrador = frappe.db.get_value("Purchase Receipt", {"oc_origen": po, "docstatus": 0}, "name")
    if borrador:
        return {"name": borrador, "ya_existia": True}
    for dn in frappe.get_all("Delivery Note", filters={"oc_origen": po, "docstatus": 1}, pluck="name",
                             order_by="creation asc"):
        pend = frappe.db.sql("""select sum(qty - ifnull(received_qty, 0)) from `tabDelivery Note Item`
                                where parent = %s""", dn)[0][0]
        if flt(pend) > TOL:
            return crear_recibo_interno(dn)
    frappe.throw(_("No hay remisiones internas validadas con material por recibir."))


# ─────────────────────────────────────────────────────────────────────────────
# 5. Facturas internas (bandeja de Facturas)
# ─────────────────────────────────────────────────────────────────────────────

@frappe.whitelist()
def crear_factura_venta_interna(remision: str) -> dict:
    """Borrador de la factura de venta interna (compañía que compró → proyecto) desde
    la remisión interna validada. Sin flete; necesita su PDF para validarse."""
    requiere_vista("facturas")
    dn = frappe.get_doc("Delivery Note", remision)
    if dn.docstatus != 1 or not dn.get("oc_origen"):
        frappe.throw(_("Valida primero la remisión interna {0}.").format(remision))
    viva = frappe.db.get_value("Sales Invoice Item", {"delivery_note": remision, "docstatus": ["<", 2]}, "parent")
    if viva:
        return {"name": viva, "ya_existia": True}
    from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

    si = make_sales_invoice(remision)
    si.update_stock = 0
    for campo in ("oc_origen", "costeo_origen", "lote_origen"):
        si.set(campo, dn.get(campo))
    if si.meta.has_field("costeo"):
        si.costeo = None  # no es venta del proyecto: no mueve su facturado/cobrado
    _impuestos_venta(si)
    si.flags.ignore_permissions = True
    si.insert()
    return {"name": si.name}


@frappe.whitelist()
def crear_factura_compra_interna(recibo: str) -> dict:
    """Borrador de la factura de compra interna (proyecto) desde el recibo interno
    validado, ligada a la factura de venta interna (que debe estar validada). Sin
    actualizar inventario: el material ya entró con el recibo."""
    requiere_vista("facturas")
    pr = frappe.get_doc("Purchase Receipt", recibo)
    if pr.docstatus != 1 or not pr.get("oc_origen"):
        frappe.throw(_("Valida primero el recibo interno {0}.").format(recibo))
    viva = frappe.db.get_value("Purchase Invoice Item", {"purchase_receipt": recibo, "docstatus": ["<", 2]}, "parent")
    if viva:
        return {"name": viva, "ya_existia": True}
    venta = frappe.db.get_value("Sales Invoice Item", {"delivery_note": pr.inter_company_reference, "docstatus": 1},
                                "parent")
    if not venta:
        frappe.throw(_("Primero valida la factura de venta interna de la remisión {0}.").format(pr.inter_company_reference))
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

    pi = make_purchase_invoice(recibo)
    pi.update_stock = 0
    pi.inter_company_invoice_reference = venta
    pi.bill_no = pi.bill_no or venta
    pi.bill_date = frappe.db.get_value("Sales Invoice", venta, "posting_date")
    for campo in ("oc_origen", "costeo_origen", "lote_origen"):
        pi.set(campo, pr.get(campo))
    pi.set("taxes", [t for t in pi.get("taxes") or [] if not _es_flete(t)])
    pi.flags.ignore_permissions = True
    pi.insert()
    return {"name": pi.name}


# ─────────────────────────────────────────────────────────────────────────────
# Candados (doc_events)
# ─────────────────────────────────────────────────────────────────────────────

def _es_flete(t):
    from costeo_yelke.api.costeo_api import FLETE_DESCRIPTION
    from costeo_yelke.api.fletes import FLETE_IVA_DESCRIPTION

    return (t.get("description") or "") in (FLETE_DESCRIPTION, FLETE_IVA_DESCRIPTION)


def sin_flete_interno(doc, method=None):
    """validate de Remisión / Recibo / Factura de venta / Factura de compra: un
    documento INTERNO entre compañías no traslada flete (se queda en la compañía que
    compró)."""
    if not es_documento_interno(doc.doctype, doc):
        return
    if any(_es_flete(t) and flt(t.get("tax_amount")) for t in (doc.get("taxes") or [])):
        frappe.throw(_("El flete no se traslada entre compañías: quítalo de este documento interno."),
                     title=_("Sin flete"))
    if doc.doctype == "Purchase Receipt" and doc.meta.has_field("flete_importe_capturado"):
        doc.flete_importe_capturado = 0


def candado_cadena_interna(doc, method=None):
    """before_cancel: la cadena interna se deshace en orden inverso."""
    hijos = []
    if doc.doctype == "Purchase Order" and es_compra_otra_compania(doc):
        hijos = [d.name for d in remisiones_de_oc(doc.name) if d.docstatus == 1]
    elif doc.doctype == "Delivery Note" and doc.get("oc_origen"):
        hijos = frappe.get_all("Purchase Receipt", filters={"inter_company_reference": doc.name, "docstatus": 1},
                               pluck="name")
        hijos += list(dict.fromkeys(frappe.get_all("Sales Invoice Item", filters={"delivery_note": doc.name,
                                                                                 "docstatus": 1}, pluck="parent")))
    elif doc.doctype == "Purchase Receipt" and doc.get("oc_origen"):
        hijos = list(dict.fromkeys(frappe.get_all("Purchase Invoice Item", filters={"purchase_receipt": doc.name,
                                                                                   "docstatus": 1}, pluck="parent")))
    elif doc.doctype == "Purchase Receipt" and not doc.get("oc_origen"):
        # Recibo de la compañía que compró: no se cancela si ya se remitió.
        items = [it.name for it in doc.items]
        if items:
            hijos = list(dict.fromkeys(frappe.get_all(
                "Delivery Note Item", filters={"recibo_origen_item": ["in", items], "docstatus": 1}, pluck="parent")))
    if hijos:
        frappe.throw(_("Primero cancela {0}: la cadena entre compañías se deshace en orden inverso.")
                     .format(", ".join(hijos)))


# ─────────────────────────────────────────────────────────────────────────────
# Para el lote y el reporte final
# ─────────────────────────────────────────────────────────────────────────────

def costo_interno_de_oc(po_doc):
    """Costo para el PROYECTO de una OC comprada con otra compañía: lo que el proyecto
    le paga a la otra (facturas de compra internas validadas; si aún no hay, los
    recibos internos; si tampoco, el precio de la OC). ``(renglones, fuente)``."""
    filas = frappe.db.sql("""select pii.item_code, pii.item_name, sum(pii.qty) qty, sum(pii.base_net_amount) amount
                               from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi on pi.name = pii.parent
                               join `tabPurchase Receipt` pr on pr.name = pii.purchase_receipt
                              where pr.oc_origen = %s and pi.docstatus = 1
                           group by pii.item_code, pii.item_name""", po_doc.name, as_dict=True)
    fuente = "factura"
    if not filas:
        filas = frappe.db.sql("""select pri.item_code, pri.item_name, sum(pri.qty) qty, sum(pri.base_net_amount) amount
                                   from `tabPurchase Receipt Item` pri join `tabPurchase Receipt` pr on pr.name = pri.parent
                                  where pr.oc_origen = %s and pr.docstatus = 1
                               group by pri.item_code, pri.item_name""", po_doc.name, as_dict=True)
        fuente = "recibo"
    if not filas:
        return ([{"item_code": it.item_code, "item_name": it.item_name, "qty": flt(it.qty),
                  "rate": flt(it.rate), "amount": flt(it.base_net_amount or it.amount)} for it in po_doc.items], "orden")
    return ([{"item_code": r.item_code, "item_name": r.item_name, "qty": flt(r.qty), "amount": flt(r.amount),
              "rate": flt(r.amount) / flt(r.qty) if flt(r.qty) else 0.0} for r in filas], fuente)


def por_facturar_interno_de_oc(po_doc):
    total = flt(sum(flt(it.base_net_amount or it.amount) for it in po_doc.items))
    facturado = flt(frappe.db.sql("""select sum(pii.base_net_amount) from `tabPurchase Invoice Item` pii
        join `tabPurchase Invoice` pi on pi.name = pii.parent join `tabPurchase Receipt` pr on pr.name = pii.purchase_receipt
        where pr.oc_origen = %s and pi.docstatus = 1""", po_doc.name)[0][0])
    falta = total - facturado
    return falta if falta > 0.005 else 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Bandeja de Facturas: las internas de un costeo
# ─────────────────────────────────────────────────────────────────────────────

def facturas_internas_de_costeo(costeo):
    """Renglones de la bandeja de Facturas para las compras con otra compañía:
    ``venta_interna`` (por remisión interna validada) y ``compra_interna`` (por recibo
    interno validado), con su factura si ya existe."""
    out = []
    for dn in frappe.get_all("Delivery Note", filters={"costeo_origen": costeo, "docstatus": 1},
                             fields=["name", "company", "customer", "oc_origen", "lote_origen", "base_net_total",
                                     "posting_date"], order_by="creation asc"):
        si = frappe.db.get_value("Sales Invoice Item", {"delivery_note": dn.name, "docstatus": ["<", 2]}, "parent")
        fac = frappe.db.get_value("Sales Invoice", si, ["name", "docstatus", "grand_total", "estado_aprobacion_yelke"],
                                  as_dict=True) if si else None
        out.append({"tipo": "venta_interna", "source_doctype": "Delivery Note", "source_name": dn.name,
                    "company": dn.company, "contraparte": dn.customer, "purchase_order": dn.oc_origen,
                    "lote_ref": dn.lote_origen, "monto": dn.base_net_total, "fecha": dn.posting_date,
                    "factura": fac})
    for pr in frappe.get_all("Purchase Receipt", filters={"costeo_origen": costeo, "docstatus": 1},
                             fields=["name", "company", "supplier", "oc_origen", "lote_origen", "base_net_total",
                                     "posting_date", "inter_company_reference"], order_by="creation asc"):
        pi = frappe.db.get_value("Purchase Invoice Item", {"purchase_receipt": pr.name, "docstatus": ["<", 2]}, "parent")
        fac = frappe.db.get_value("Purchase Invoice", pi, ["name", "docstatus", "grand_total", "estado_aprobacion_yelke"],
                                  as_dict=True) if pi else None
        venta_ok = bool(frappe.db.get_value("Sales Invoice Item", {"delivery_note": pr.inter_company_reference,
                                                                    "docstatus": 1}, "parent"))
        out.append({"tipo": "compra_interna", "source_doctype": "Purchase Receipt", "source_name": pr.name,
                    "company": pr.company, "contraparte": pr.supplier, "purchase_order": pr.oc_origen,
                    "lote_ref": pr.lote_origen, "monto": pr.base_net_total, "fecha": pr.posting_date,
                    "factura": fac, "falta_venta": not venta_ok})
    return out


@frappe.whitelist()
def get_cadena_interna(po: str) -> dict:
    """Para el panel del proveedor del lote: estado y documentos de la cadena interna."""
    requiere_vista("materia", "envios", "facturas", nivel="ver")
    return estado_interno_oc(po)


# ─────────────────────────────────────────────────────────────────────────────
# Pantalla de los documentos internos (remisión, recibo, factura de venta)
# ─────────────────────────────────────────────────────────────────────────────

_INTERNOS = ("Delivery Note", "Purchase Receipt", "Sales Invoice")


def _exigir_interno(doctype, name):
    if doctype not in _INTERNOS or not es_documento_interno(doctype, name):
        frappe.throw(_("{0} no es un documento interno entre compañías.").format(name), frappe.PermissionError)


@frappe.whitelist()
def get_documento_interno(doctype: str, name: str) -> dict:
    _exigir_interno(doctype, name)
    requiere_vista("materia", "envios", "facturas", nivel="ver")
    doc = frappe.get_doc(doctype, name)
    otra = doc.get("customer_name") or doc.get("customer") or doc.get("supplier_name") or doc.get("supplier")
    de, a = (doc.company, otra) if doctype != "Purchase Receipt" else (otra, doc.company)
    return {
        "doctype": doctype, "name": doc.name, "docstatus": doc.docstatus,
        "estado_aprobacion_yelke": doc.get("estado_aprobacion_yelke"),
        "company": doc.company, "de": de, "a": a, "posting_date": str(doc.posting_date or ""),
        "currency": doc.currency, "net_total": doc.net_total, "total_taxes_and_charges": doc.total_taxes_and_charges,
        "grand_total": doc.grand_total, "oc_origen": doc.get("oc_origen"), "lote_origen": doc.get("lote_origen"),
        "costeo_origen": doc.get("costeo_origen"),
        "referencia": doc.get("inter_company_reference") or doc.get("inter_company_invoice_reference") or "",
        "factura_pdf": doc.get("factura_pdf") or "", "factura_xml": doc.get("factura_xml") or "",
        "edita_precio": doctype == "Delivery Note" and doc.docstatus == 0,
        "items": [{"name": it.name, "item_code": it.item_code, "item_name": it.item_name, "qty": flt(it.qty),
                   "uom": it.uom, "rate": flt(it.rate), "amount": flt(it.amount), "warehouse": it.get("warehouse")}
                  for it in doc.items],
    }


@frappe.whitelist()
def guardar_documento_interno(doctype: str, name: str, posting_date=None, items=None) -> dict:
    """Fecha y, en la remisión interna (borrador), el precio de cada renglón (al costo
    por defecto; se puede ajustar). Cantidades, almacenes y compañías no se tocan."""
    import json

    _exigir_interno(doctype, name)
    requiere_vista(*(("facturas",) if doctype == "Sales Invoice" else ("materia", "envios")))
    doc = frappe.get_doc(doctype, name)
    if doc.docstatus != 0:
        frappe.throw(_("El documento ya está validado."))
    if posting_date:
        doc.posting_date = posting_date
        doc.set_posting_time = 1
    if items and doctype == "Delivery Note":
        rows = json.loads(items) if isinstance(items, str) else items
        por = {r.get("name"): r for r in rows}
        for it in doc.items:
            r = por.get(it.name)
            if r and r.get("rate") is not None and flt(r.get("rate")) >= 0:
                it.rate = flt(r.get("rate"))
    doc.flags.ignore_permissions = True
    doc.save()
    return get_documento_interno(doctype, name)


@frappe.whitelist()
def validar_documento_interno(doctype: str, name: str) -> dict:
    """Validar directo (quien puede aprobar). Los demás lo envían a aprobación: el
    candado de aprobaciones lo detiene igual."""
    _exigir_interno(doctype, name)
    from costeo_yelke.api.costeo_api import validar_documento

    return validar_documento(doctype, name)
