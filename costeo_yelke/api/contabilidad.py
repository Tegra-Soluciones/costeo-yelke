"""Cierre contable del ciclo de producción subcontratada (hooks de documentos).

Nace de la auditoría de YELKE TEXTILES (2026-10-01): el inventario cuadraba al centavo
pero el ciclo no se cerraba en contabilidad. Aquí vive todo lo que corre SOLO al
validar/cancelar documentos nativos (doc_events en hooks.py), sin pasar por el SPA:

- Recibo de taller validado -> su Recepción de servicio nativa (cierra la OC de
  maquila y es la base para facturarle al maquilero) + pólizas de flete + cierre de
  producción si ya se terminó todo.
- Fletes capturados como "costos adicionales" (transferencia al taller / recibo del
  taller): ERPNext los capitaliza al inventario abonando "Gastos incluidos en la
  valoración", pero nadie registraba a QUIÉN se le debe -- aquí se genera la póliza
  contra el proveedor del flete.
- Freno a recepciones que exceden la OC y a borrar documentos cancelados (folios).
"""

import frappe
from frappe import _
from frappe.utils import flt

# Tolerancia de recepción contra la OC. La tolerancia grande del artículo (100%,
# ver item_api.ALLOWANCE_PAQUETE_COMPLETO) existe solo para que la OC pueda pedir el
# paquete completo contra la solicitud de material; recibir más que la OC no.
TOLERANCIA_RECEPCION_PCT = 5


# ─────────────────────────────────────────────────────────────────────────────
# Recibo de taller (Subcontracting Receipt)
# ─────────────────────────────────────────────────────────────────────────────

def _po_de_scr(doc):
    return next((it.purchase_order for it in doc.items if it.get("purchase_order")), None)


def _costeo_de_scr(doc):
    po = _po_de_scr(doc)
    if not po or not frappe.db.has_column("Purchase Order", "costeo"):
        return None
    return frappe.db.get_value("Purchase Order", po, "costeo")


def asegurar_recepcion_servicio(scr_name):
    """Recepción de compra nativa del SERVICIO de un recibo de taller ya validado
    (mapeo de ERPNext `make_purchase_receipt`). Es lo que marca la OC de maquila como
    recibida y lo que después se factura. Idempotente: si ya existe, la regresa."""
    existente = frappe.db.get_value(
        "Purchase Receipt", {"subcontracting_receipt": scr_name, "docstatus": ["<", 2]}, ["name", "docstatus"],
        as_dict=True,
    )
    if existente:
        if existente.docstatus == 0:
            pr = frappe.get_doc("Purchase Receipt", existente.name)
            pr.flags.ignore_permissions = True
            pr.submit()
        return existente.name

    from erpnext.subcontracting.doctype.subcontracting_receipt.subcontracting_receipt import (
        make_purchase_receipt,
    )
    # Es un paso automático del sistema, no una captura: quien valida el recibo del
    # taller (Talleres) no tiene por qué poder crear recepciones de compra, y el mapeo
    # de ERPNext revisa el permiso de "crear" sin opción de saltarlo. Se hace como
    # Administrator y se regresa al usuario. Sin esto, los recibos que validaba
    # Talleres se quedaban sin recepción de servicio y la OC de maquila no llegaba al
    # 100% (ni se podía facturar).
    usuario = frappe.session.user
    try:
        frappe.set_user("Administrator")
        pr = make_purchase_receipt(scr_name)
        if not pr.get("items"):
            return None
        pr.flags.ignore_permissions = True
        pr.insert()
        pr.submit()
        return pr.name
    finally:
        frappe.set_user(usuario)


def despues_de_validar_recibo_taller(doc, method=None):
    """doc_events: Subcontracting Receipt on_submit."""
    if doc.get("is_return"):
        return
    crear_polizas_flete(doc)
    try:
        asegurar_recepcion_servicio(doc.name)
    except Exception:
        # No se frena la recepción del trabajo terminado por esto: la facturación de la
        # maquila vuelve a intentar crearla (ver costeo_api.crear_factura_compra).
        frappe.log_error(title="costeo_yelke: no se pudo crear la recepción de servicio",
                         message=f"Recibo {doc.name}\n\n{frappe.get_traceback()}")
        frappe.msgprint(_("El recibo quedó validado, pero no se pudo crear su recepción de servicio; "
                          "se reintentará al facturar la maquila."), indicator="orange", alert=True)
    costeo = _costeo_de_scr(doc)
    if costeo:
        cerrar_produccion_si_completa(costeo)


def cuenta_servicio_recibo_taller(doc, method=None):
    """doc_events: Subcontracting Receipt validate -- cuenta a la que se abona la maquila.

    ERPNext la resuelve con ``get_item_defaults(...) or get_item_group_defaults(...)``,
    pero get_item_defaults SIEMPRE regresa un dict con datos del artículo (aunque no
    tenga cuenta para la compañía), así que el grupo de artículo nunca se consulta y
    cae a la cuenta de gastos default de la compañía (Costo de ventas). La factura del
    maquilero, en cambio, sí carga a la cuenta del grupo Servicios ("Gastos incluidos
    en la valoración"): el recibo abonaba una cuenta y la factura cargaba otra, y
    ninguna de las dos quedaba en cero (costo de ventas subestimado por toda la maquila).

    Aquí se resuelve como ERPNext pretende: artículo -> grupo -> marca, cada uno solo
    si de verdad trae cuenta para la compañía. Sin ninguna, se queda lo que puso ERPNext."""
    if doc.get("is_return") or doc.docstatus == 2:
        return
    from erpnext.setup.doctype.brand.brand import get_brand_defaults
    from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
    from erpnext.stock.doctype.item.item import get_item_defaults

    cache = {}
    for row in doc.get("items") or []:
        if not row.get("purchase_order_item"):
            continue
        servicio = frappe.db.get_value("Purchase Order Item", row.purchase_order_item, "item_code")
        if not servicio:
            continue
        if servicio not in cache:
            cache[servicio] = next((
                d.get("expense_account") for d in (
                    get_item_defaults(servicio, doc.company),
                    get_item_group_defaults(servicio, doc.company),
                    get_brand_defaults(servicio, doc.company),
                ) if d and d.get("expense_account")
            ), None)
        cuenta = cache[servicio]
        if cuenta and row.service_expense_account != cuenta:
            row.service_expense_account = cuenta


def al_cancelar_recibo_taller(doc, method=None):
    """doc_events: Subcontracting Receipt on_cancel -- deshace lo que generó al validar."""
    for pr in frappe.get_all("Purchase Receipt", filters={"subcontracting_receipt": doc.name, "docstatus": 1},
                             pluck="name"):
        d = frappe.get_doc("Purchase Receipt", pr)
        d.flags.ignore_permissions = True
        d.cancel()
    cancelar_polizas_flete(doc)


def validar_archivos_factura(doc, method=None):
    """doc_events: Purchase Invoice / Sales Invoice before_submit -- toda factura se
    valida con su PDF adjunto (el XML es opcional). Las facturas del sistema son para
    contabilidad: la real es la del proveedor o la que se timbra en el otro sistema.

    Sin el campo (sitio sin el patch v0_2_58) no bloquea: la regla aparece con él."""
    if not frappe.db.has_column(doc.doctype, "factura_pdf") or doc.get("is_return"):
        return
    # Taller sin alta en el SAT (patch v0_2_65): no emite factura. Su nota o recibo
    # se puede adjuntar, pero no se exige.
    if doc.doctype == "Purchase Invoice" and doc.get("supplier") and frappe.db.has_column("Supplier", "sin_alta_sat") \
            and frappe.db.get_value("Supplier", doc.supplier, "sin_alta_sat"):
        return
    pdf = (doc.get("factura_pdf") or "").strip()
    if not pdf:
        frappe.throw(_("Adjunta el PDF de la factura (campo 'Factura (PDF)') antes de validarla."),
                     title=_("Falta la factura en PDF"))
    if not pdf.lower().endswith(".pdf"):
        frappe.throw(_("El archivo de 'Factura (PDF)' debe ser un PDF."))
    xml = (doc.get("factura_xml") or "").strip()
    if xml and not xml.lower().endswith(".xml"):
        frappe.throw(_("El archivo de 'Factura (XML)' debe ser un XML."))


def factura_venta_sin_poliza_heredada(doc, method=None):
    """doc_events: Sales Invoice before_insert -- una factura nueva nunca trae póliza de
    overhead: la genera ella misma al validarse. Cubre las copias hechas por código
    (frappe.copy_doc copia hasta los campos "no copiar")."""
    if doc.get("overhead_journal_entry"):
        doc.overhead_journal_entry = None


def al_cancelar_factura_venta(doc, method=None):
    """doc_events: Sales Invoice on_cancel -- la póliza de overhead nace al validar la
    factura (costeo_api._contabilizar_overhead_factura) y se va con ella. Sin esto
    quedaba viva y, al rehacer la factura, el overhead se registraba dos veces.

    Se suelta además el vínculo: al corregir (amend) la factura, ERPNext copia el
    campo aunque sea "no copiar", y una liga a una póliza cancelada no deja guardar
    la corrección. La póliza sigue diciendo en su comentario de qué factura era."""
    je = doc.get("overhead_journal_entry")
    if je and frappe.db.get_value("Journal Entry", je, "docstatus") == 1:
        d = frappe.get_doc("Journal Entry", je)
        d.flags.ignore_permissions = True
        d.cancel()
    if je:
        frappe.db.set_value("Sales Invoice", doc.name, "overhead_journal_entry", None, update_modified=False)


# ─────────────────────────────────────────────────────────────────────────────
# Pólizas de flete (costos adicionales con proveedor)
# ─────────────────────────────────────────────────────────────────────────────

def _aplica_flete(doc):
    if doc.doctype == "Stock Entry":
        return doc.purpose == "Send to Subcontractor"
    return doc.doctype == "Subcontracting Receipt" and not doc.get("is_return")


def validar_proveedor_flete(doc, method=None):
    """doc_events before_submit: todo costo adicional con monto debe decir a quién se
    le paga -- si no, el flete se capitaliza al inventario y la deuda nunca se registra."""
    if not _aplica_flete(doc) or not frappe.db.has_column("Landed Cost Taxes and Charges", "proveedor_flete"):
        return
    for r in doc.get("additional_costs") or []:
        if flt(r.amount) > 0 and not r.get("proveedor_flete"):
            frappe.throw(_("Costo adicional '{0}' de {1}: indica el proveedor al que se le paga (transportista).")
                         .format(r.description or "", frappe.format(r.amount, {"fieldtype": "Currency"})))


def crear_polizas_flete(doc, method=None):
    """Desde 2026-10-12 el flete se registra con la FACTURA del transportista (con IVA y
    retención, ver api/fletes.py), no con póliza. Se conserva el nombre: es lo que
    llaman los hooks de validar envío / recibo de taller."""
    if not _aplica_flete(doc):
        return
    from costeo_yelke.api.fletes import facturas_costos_adicionales

    facturas_costos_adicionales(doc)


def _crear_polizas_flete_sin_iva(doc, method=None):
    """Una póliza por fila de costo adicional con monto y proveedor: cargo a la MISMA
    cuenta que el documento abonó al capitalizar el flete (expense_account de la fila,
    normalmente 'Gastos incluidos en la valoración') contra la cuenta por pagar del
    proveedor. Así esa cuenta puente queda en cero y la deuda queda registrada."""
    if not _aplica_flete(doc) or not frappe.db.has_column("Landed Cost Taxes and Charges", "proveedor_flete"):
        return
    from costeo_yelke.api.costeo_api import _payable_account_para_proveedor

    cost_center = frappe.get_cached_value("Company", doc.company, "cost_center")
    for r in doc.get("additional_costs") or []:
        monto = flt(r.get("base_amount") or r.amount)
        if monto <= 0 or not r.get("proveedor_flete") or r.get("poliza_flete"):
            continue
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.company = doc.company
        je.posting_date = doc.posting_date
        je.user_remark = _("Flete '{0}' — {1} {2}").format(r.description or "", _(doc.doctype), doc.name)
        je.append("accounts", {
            "account": r.expense_account,
            "debit_in_account_currency": monto,
            "cost_center": cost_center,
        })
        je.append("accounts", {
            "account": _payable_account_para_proveedor(doc.company, r.proveedor_flete),
            "credit_in_account_currency": monto,
            "party_type": "Supplier",
            "party": r.proveedor_flete,
            "cost_center": cost_center,
        })
        je.flags.ignore_permissions = True
        je.insert()
        je.submit()
        frappe.db.set_value("Landed Cost Taxes and Charges", r.name, "poliza_flete", je.name, update_modified=False)


def cancelar_polizas_flete(doc, method=None):
    if frappe.db.has_column("Landed Cost Taxes and Charges", "factura_flete"):
        from costeo_yelke.api.fletes import soltar_facturas_costos_adicionales

        soltar_facturas_costos_adicionales(doc)
    if not frappe.db.has_column("Landed Cost Taxes and Charges", "poliza_flete"):
        return
    for r in doc.get("additional_costs") or []:
        if r.get("poliza_flete") and frappe.db.get_value("Journal Entry", r.poliza_flete, "docstatus") == 1:
            je = frappe.get_doc("Journal Entry", r.poliza_flete)
            je.flags.ignore_permissions = True
            je.cancel()


def al_validar_transferencia(doc, method=None):
    """doc_events: Stock Entry on_submit (solo Send to Subcontractor)."""
    crear_polizas_flete(doc)


def al_cancelar_transferencia(doc, method=None):
    """doc_events: Stock Entry on_cancel."""
    if _aplica_flete(doc):
        cancelar_polizas_flete(doc)


# ─────────────────────────────────────────────────────────────────────────────
# Cierre de producción
# ─────────────────────────────────────────────────────────────────────────────

def cerrar_produccion_si_completa(costeo):
    """Con TODA la maquila del costeo recibida: cierra su Production Plan (libera la
    reserva de materia prima que ERPNext le sigue apartando, porque en subcontratación
    nunca se crean Work Orders que la consuman) y detiene sus Solicitudes de Material
    abiertas (libera el 'pendiente de pedir' que queda cuando un lote compra el
    paquete completo y el siguiente compra de menos). Idempotente."""
    from costeo_yelke.api.costeo_api import produccion_completa

    if not produccion_completa(costeo).get("complete"):
        return False
    cerrado = False
    if frappe.db.has_column("Production Plan", "costeo"):
        for pp in frappe.get_all("Production Plan",
                                 filters={"costeo": costeo, "docstatus": 1, "status": ["not in", ["Closed", "Completed"]]},
                                 pluck="name"):
            frappe.get_doc("Production Plan", pp).set_status(close=True)
            cerrado = True
    if frappe.db.has_column("Material Request", "costeo"):
        for mr in frappe.get_all("Material Request",
                                 filters={"costeo": costeo, "docstatus": 1,
                                          "status": ["in", ["Pending", "Partially Ordered", "Partially Received"]]},
                                 pluck="name"):
            frappe.get_doc("Material Request", mr).update_status("Stopped")
            cerrado = True
    return cerrado


# ─────────────────────────────────────────────────────────────────────────────
# Recepciones de compra
# ─────────────────────────────────────────────────────────────────────────────

def validar_recepcion_contra_oc(doc, method=None):
    """doc_events: Purchase Receipt validate. Tolerancia de ±5 % contra la OC (solo OC
    del flujo de costeo):

    - Hasta 5 % de MÁS se acepta (el candado nativo se omite en
      overrides/purchase_receipt_tolerancia.py).
    - Lo que pase de 5 % NO se rechaza el recibo entero: se acepta hasta el 5 % y el
      resto entra como RECHAZADO al almacén «Devoluciones a proveedor», y queda la
      reclamación anotada en ``reclamacion_proveedor`` para devolverlo
      (api/tolerancia_recibo.devolver_rechazado).
    - Hasta 5 % de MENOS da la orden por recibida completa (costeo_api.estado_recibos_oc).

    Las recepciones de servicio que nacen de un recibo de taller ya vienen exactas."""
    if doc.get("is_return") or doc.get("subcontracting_receipt"):
        return
    if not frappe.db.has_column("Purchase Order", "costeo"):
        return
    por_fila = {}
    for it in doc.items:
        if it.get("purchase_order_item") and it.get("purchase_order"):
            por_fila.setdefault(it.purchase_order_item, []).append(it)
    # En BORRADOR solo se avisa: la cantidad capturada se queda como la puso la persona
    # (si la corrige, no queda un rechazado viejo). El reparto aceptado / rechazado se
    # hace AL VALIDAR (el validate del submit ya trae docstatus 1).
    al_validar = doc.docstatus == 1
    if not al_validar:
        for it in doc.items:
            if flt(it.rejected_qty):
                it.rejected_qty = 0
                it.received_qty = flt(it.qty)
    reclamos = []
    for po_item, filas in por_fila.items():
        po = filas[0].purchase_order
        if not frappe.db.get_value("Purchase Order", po, "costeo"):
            continue
        pedido = flt(frappe.db.get_value("Purchase Order Item", po_item, "stock_qty"))
        otras = flt(frappe.db.sql(
            """select sum(stock_qty) from `tabPurchase Receipt Item`
               where purchase_order_item=%s and docstatus=1 and parent!=%s
                 and ifnull(return_qty_from_rejected_warehouse, 0) = 0""",
            (po_item, doc.name or ""),
        )[0][0])
        limite = pedido * (1 + TOLERANCIA_RECEPCION_PCT / 100.0)
        libre = max(limite - otras, 0.0)
        for f in filas:
            cf = flt(f.conversion_factor) or 1.0
            acepta = flt(f.qty) * cf
            if acepta <= libre + 0.0001:
                libre -= acepta
                continue
            sobra = acepta - libre
            if not al_validar:
                libre = 0.0
                reclamos.append(_("{0}: capturaste {1} {2} más del {3} % permitido (OC {4} pide {5}). Al validar se aceptan hasta el {3} % y lo demás queda como rechazado para devolver.").format(
                    f.item_name or f.item_code, round(sobra, 3), f.stock_uom, TOLERANCIA_RECEPCION_PCT, po, round(pedido, 3)))
                continue
            nueva = flt(libre / cf, f.precision("qty"))
            exceso = flt(f.qty) - nueva
            f.qty = nueva
            f.rejected_qty = flt(f.rejected_qty) + exceso
            f.received_qty = flt(f.qty) + flt(f.rejected_qty)
            f.stock_qty = flt(f.qty) * cf
            f.rejected_warehouse = f.rejected_warehouse or _almacen_devoluciones(doc.company)
            libre = 0.0
            reclamos.append(_("{0}: llegaron {1} {2} de más sobre el {3} % permitido (OC {4} pide {5}); se registran como rechazados para devolver.").format(
                f.item_name or f.item_code, round(sobra, 3), f.stock_uom, TOLERANCIA_RECEPCION_PCT, po, round(pedido, 3)))
    if doc.meta.has_field("reclamacion_proveedor"):
        # Al validar ya viene recortado (sin excedente nuevo): la nota se conserva
        # mientras el recibo tenga rechazado.
        if reclamos:
            doc.reclamacion_proveedor = "\n".join(reclamos)
        elif not any(flt(i.rejected_qty) > 0 for i in doc.items):
            doc.reclamacion_proveedor = None
    if reclamos and al_validar:
        doc.rejected_warehouse = doc.rejected_warehouse or _almacen_devoluciones(doc.company)
        doc.calculate_taxes_and_totals()


def _almacen_devoluciones(company):
    """Almacén de lo rechazado al recibir (excedente de más de 5 %), por compañía."""
    abbr = frappe.get_cached_value("Company", company, "abbr")
    nombre = f"Devoluciones a proveedor - {abbr}"
    if not frappe.db.exists("Warehouse", nombre):
        padre = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1}, "name")
        frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Devoluciones a proveedor",
                        "company": company, "parent_warehouse": padre}).insert(ignore_permissions=True)
    return nombre


# ─────────────────────────────────────────────────────────────────────────────
# Folios
# ─────────────────────────────────────────────────────────────────────────────

def bloquear_borrado_cancelado(doc, method=None):
    """doc_events on_trash: un documento contable/de inventario cancelado NO se borra.
    Si se borra el último de su serie, Frappe libera el folio y el siguiente documento
    lo reutiliza, quedando dos documentos distintos con el mismo número en el libro de
    inventario. Scripts de limpieza de pruebas pueden saltarlo con
    frappe.flags.permitir_borrar_cancelados = True."""
    if doc.docstatus == 2 and not frappe.flags.get("permitir_borrar_cancelados"):
        frappe.throw(_("{0} {1} está cancelado: no se borra para no reutilizar su folio.")
                     .format(_(doc.doctype), doc.name))


def sin_fecha_futura(doc, method=None):
    """validate de remisión, recibos y movimientos de almacén: la fecha no puede ser
    futura. Con costo promedio, una salida fechada a futuro se revalúa con cada entrada
    anterior a esa fecha -- la remisión de un proyecto ya cerrado cambiaba de costo al
    recibir las prendas del siguiente."""
    from frappe.utils import getdate, nowdate

    if doc.get("posting_date") and getdate(doc.posting_date) > getdate(nowdate()):
        frappe.throw(_("La fecha de {0} no puede ser futura ({1}): usa la fecha de hoy o una anterior.").format(
            _(doc.doctype), frappe.utils.formatdate(doc.posting_date)))
