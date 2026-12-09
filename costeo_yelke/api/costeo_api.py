import hashlib
import json
import math
import re
import unicodedata

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, formatdate, getdate, nowdate

from costeo_yelke.api import item_api, tallas_lote
from costeo_yelke.roles import (
    puede_aprobar_documentos,
    puede_revisar_documentos,
    requiere_vista,
    vistas_produccion,
)
from costeo_yelke.overrides import terminos as terminos_yelke
from costeo_yelke.utils import resolver_terminos

# UOM usada en Subcontracting BOM / Purchase Order cuando un servicio de maquila se
# cobra por lote (ej. $19 por 25 confecciones) en vez de por pieza -- creada por el
# patch v0_2_6.add_lote_uom.
LOTE_UOM = "Lote"


@frappe.whitelist()
def get_costeo_list(limit: int = 50) -> list:
    """Lista de costeos con campos para el pipeline."""
    return frappe.get_list(
        "Costeo",
        fields=["name", "titulo", "cliente", "fecha", "compañia", "costeo_status", "modified"],
        order_by="modified desc",
        limit_page_length=int(limit),
        ignore_permissions=False,
    )


@frappe.whitelist()
def get_company_defaults(company: str) -> dict:
    """Centro de costos y almacenes (materia prima / trabajo en proceso) que le
    corresponden a una compañía, para preseleccionarlos solos en el Costeo sin
    pedirle al usuario que los repita en cada registro. El centro de costos usa
    el 'Default Cost Center' ya configurado en la Compañía; los almacenes se
    detectan por su nombre (los que ERPNext crea por defecto al dar de alta una
    compañía: 'Materia Prima'/'Stores' y 'Trabajo en Proceso'/'Work In Progress')."""
    if not company:
        return {"centro_de_costos": "", "almacen_materias_primas": "", "almacen_trabajo_en_proceso": ""}

    def find_warehouse(exactos, patrones):
        # 1) Nombre exacto (los que crea ERPNext al dar de alta la compañía).
        for name in exactos:
            wh = frappe.db.get_value(
                "Warehouse",
                {"company": company, "warehouse_name": name, "is_group": 0, "disabled": 0},
                "name",
            )
            if wh:
                return wh
        # 2) Nombre que CONTENGA el término: una compañía puede llamarlos
        # "Almacén de Materias Primas", "MP Planta 2", "WIP", etc. Antes sólo se
        # buscaba el nombre exacto, así que con cualquier variante el costeo quedaba
        # sin almacenes y sin forma de guardarse.
        for pat in patrones:
            wh = frappe.db.get_value(
                "Warehouse",
                {"company": company, "warehouse_name": ["like", f"%{pat}%"], "is_group": 0, "disabled": 0},
                "name",
            )
            if wh:
                return wh
        # 3) El MISMO patrón contra el nombre del documento. El campo warehouse_name se
        # puede editar después de crear el almacén sin que el documento se renombre: en
        # producción hay un "Materia Prima - YT" cuyo warehouse_name quedó en "mp", así
        # que buscando sólo por ese campo no aparecía nunca -- y el nombre del documento,
        # que sí lo delata, estaba ahí desde el principio.
        for pat in patrones:
            wh = frappe.db.get_value(
                "Warehouse",
                {"company": company, "name": ["like", f"%{pat}%"], "is_group": 0, "disabled": 0},
                "name",
            )
            if wh:
                return wh
        # Si nada coincide se regresa vacío A PROPÓSITO (en vez de tomar el primer
        # almacén que aparezca): elegir mal el almacén mueve inventario al lugar
        # equivocado. El SPA muestra los campos para capturarlos a mano.
        return ""

    cost_center = frappe.db.get_value("Company", company, "cost_center") or ""
    if not cost_center:
        # La compañía puede no tener centro de costos por defecto configurado.
        cost_center = frappe.db.get_value(
            "Cost Center", {"company": company, "is_group": 0, "disabled": 0}, "name"
        ) or ""

    return {
        "centro_de_costos": cost_center,
        "almacen_materias_primas": find_warehouse(
            ["Materia Prima", "Materias Primas", "Stores"],
            ["Materia Prima", "Materias Primas", "Stores", "Insumo", "Almacén General", "Almacen General"],
        ),
        "almacen_trabajo_en_proceso": find_warehouse(
            ["Trabajo en Proceso", "Work In Progress"],
            ["Trabajo en Proceso", "Work In Progress", "WIP", "Proceso", "Producción", "Produccion"],
        ),
    }


@frappe.whitelist()
def set_costeo_status(costeo: str, status: str) -> dict:
    """Actualiza el estatus del pipeline."""
    allowed = {"Borrador", "Cotizado", "Orden de Venta", "En Producción", "Entregado", "Completado", "Cancelado"}
    if status not in allowed:
        frappe.throw(_(f"Estatus inválido: {status}"))
    frappe.db.set_value("Costeo", costeo, "costeo_status", status)
    return {"ok": True, "costeo": costeo, "status": status}


def _talla_label(talla_name):
    return frappe.db.get_value("Talla", talla_name, "talla") or talla_name or ""


def _tallas_label(tallas_field):
    """`tallas_field` puede traer VARIAS tallas agrupadas separadas por coma (ej.
    "2XL,3XL", ver pantalla de Costear) -- junta la etiqueta legible de cada una
    con '/' (ej. "2XL/3XL"). Una sola talla se ve exactamente igual que antes."""
    codes = [c.strip() for c in (tallas_field or "").split(",") if c.strip()]
    return "/".join(_talla_label(c) for c in codes)


def _build_variante_description(genero, tallas, talla_grupo_label, desglose=None):
    """Descripción para la línea de venta de una VARIANTE de talla -- SOLO el
    desglose de qué talla(s) representa, NUNCA la descripción del producto
    base (decisión explícita del usuario: ya la trae la línea del producto
    base, repetirla en la variante es ruido).

    ``desglose``: opcional, {talla_code: qty} con la cantidad real que el
    cliente confirmó para CADA talla individual del grupo (capturado en
    'Cantidades confirmadas por talla' de la OV) -- sin esto, se muestra
    solo la etiqueta agrupada (aún no hay nada que desglosar); con esto, se
    lista una por una con su cantidad."""
    if desglose:
        lineas = [f"- {_talla_label(t)} × {cint(qty)} pza(s)" for t, qty in desglose.items() if flt(qty) > 0]
        if lineas:
            titulo = f"Talla: {genero}" if genero else "Talla"
            return f"{titulo}\n" + "\n".join(lineas)
    etiqueta = talla_grupo_label or " ".join(filter(None, [genero, "/".join(tallas or [])]))
    return f"Talla: {etiqueta}" if etiqueta else ""


def _variante_pendiente(doc, p):
    """Variante de talla cuya cantidad aún no dice el cliente ("Pendiente por cliente").
    En la cotización no es una línea (no suma al total): sale solo como información,
    en "Tallas atípicas · sobre pedido" del formato de impresión."""
    if not p.get("variante_talla_de"):
        return False
    t = next((t for t in doc.get("tabla_tallas_costeo") or [] if t.finished_item == p.finished_item), None)
    return bool(t and t.estado_cantidad == "Pendiente por cliente")


def _venta_items_para_producto(doc, p, extra_fields=None):
    """Línea de Item (Quotation o Sales Order, misma forma en ambos) para un
    Costeo Producto. Siempre UNA línea por producto: las tallas extra se costean
    como "Variante de talla" (su propio Costeo Producto, con su propia línea).
    `extra_fields` son claves adicionales que se copian tal cual a la línea
    (ej. delivery_date en Sales Order)."""
    extra_fields = extra_fields or {}
    # Una variante de talla creada como "pendiente" (ver crear_variante_talla)
    # llega aquí con p.qty = 0 -- ERPNext no permite qty 0 en una línea de
    # Cotización/Orden de Venta/Factura. Se usa 1 de referencia; se corrige
    # cuando el cliente confirma la cantidad (sincronizar_qty_variantes_a_costeo
    # o editando la línea).
    qty = p.qty if flt(p.qty) > 0 else 1
    rate = p.unit_sales_price or 0
    # price_list_rate se fija IGUAL a rate a propósito: si se deja que Frappe lo
    # autocomplete con el precio de lista del Item, calcula un "descuento" =
    # price_list_rate - rate que se imprime en la cotización sin serlo.
    # uom explícito -- al crear la Cotización/OV con .insert() ERPNext lo
    # autocompleta desde el Item, pero al reconstruir esta línea sobre un
    # documento YA EXISTENTE (.save(), ver sales_order_api.save_sales_order/
    # save_quotation) ese autocompletado no es confiable -- sin esto la línea
    # queda sin UOM y truena al Validar.
    uom = frappe.db.get_value("Item", p.finished_item, "stock_uom") or ""
    item = {"item_code": p.finished_item, "qty": qty, "rate": rate, "price_list_rate": rate, "uom": uom, **extra_fields}
    if p.get("variante_talla_de"):
        talla_row = next((t for t in doc.tabla_tallas_costeo if t.finished_item == p.finished_item), None)
        tallas = [c.strip() for c in (talla_row.talla if talla_row else "").split(",") if c.strip()]
        description = _build_variante_description(
            talla_row.genero if talla_row else "", tallas, p.get("talla_grupo_label"),
        )
    else:
        description = p.description
    if description:
        item["description"] = description
    return [item]


def _variantes_de_costeo(costeo_name):
    """`finished_item -> {variante_talla_de, talla_grupo_label, genero, tallas}`
    de las variantes de talla de este Costeo (ver crear_variante_talla) -- una
    variante es siempre 1:1 con su línea de venta, así que
    emparejar por finished_item/item_code es inequívoco. `tallas` es la lista
    de tallas individuales que engloba, cada una como
    {"code": <name real del doctype Talla>, "label": <_talla_label(code)>} --
    el code (ej. "XXL - CAB-LETRA") es el que hay que mandar de vuelta como
    llave en `desglose`; el label (ej. "XXL") es el que de verdad aparece en
    la descripción ya armada (_build_variante_description usa _talla_label),
    así que el SPA necesita AMBOS: el label para mostrar/parsear la
    descripción guardada, el code para que el desglose que mande de vuelta
    siga siendo válido."""
    filas = frappe.get_all(
        "Costeo Producto",
        filters={"parent": costeo_name, "variante_talla_de": ["is", "set"]},
        fields=["finished_item", "variante_talla_de", "talla_grupo_label"],
        order_by="idx",
    )
    if not filas:
        return {}
    # Nombre del producto base de cada variante: en la OV, "Caballero XXL" a secas no
    # dice si es la talla del pantalón o de la camisola.
    nombres_base = {
        b: frappe.db.get_value("Item", b, "item_name") or b
        for b in {f.variante_talla_de for f in filas}
    }
    tallas_por_item = {
        t.finished_item: t for t in frappe.get_all(
            "Costeo Producto Talla",
            filters={"parent": costeo_name, "finished_item": ["in", [f.finished_item for f in filas]]},
            fields=["finished_item", "genero", "talla"],
        )
    }
    out = {}
    for f in filas:
        t = tallas_por_item.get(f.finished_item)
        f["genero"] = t.genero if t else ""
        codes = [c.strip() for c in (t.talla if t else "").split(",") if c.strip()]
        f["tallas"] = [{"code": c, "label": _talla_label(c)} for c in codes]
        f["producto_base_nombre"] = nombres_base.get(f.variante_talla_de) or f.variante_talla_de
        out[f.finished_item] = f
    return out


def adjuntar_info_variante(costeo_name, items):
    """Le agrega a cada dict de `items` (ya trae `item_code`) las claves
    `variante_talla_de`/`talla_grupo_label`/`genero`/`tallas` cuando ese
    item_code es una variante de talla de `costeo_name` -- dato de solo
    lectura para que el SPA muestre de dónde viene esa línea (Cotización/
    Orden de Venta) y pueda desglosar cantidad por talla individual, nunca se
    guarda de vuelta con esto."""
    if not costeo_name:
        return items
    variantes = _variantes_de_costeo(costeo_name)
    for it in items:
        v = variantes.get(it.get("item_code"))
        if v:
            it["variante_talla_de"] = v.variante_talla_de
            it["talla_grupo_label"] = v.talla_grupo_label
            it["genero"] = v.genero
            it["tallas"] = v.tallas
    return items


@frappe.whitelist()
def listar_variantes_de_costeo(costeo: str) -> list:
    """Todas las variantes de talla de este Costeo (estén o no presentes en
    alguna línea de venta) -- para 'Cantidades confirmadas por talla' en la
    OV, que necesita mostrarlas TODAS (incluida la que el cliente todavía no
    ha confirmado, con cantidad en 0) y no solo las que ya tiene esa orden en
    particular."""
    return list(_variantes_de_costeo(costeo).values())


@frappe.whitelist()
def lineas_venta_variantes(costeo: str, finished_items, desglose=None, cantidades=None) -> dict:
    """Arma la línea de venta (item_code/description con la talla/rate/
    price_list_rate/uom) para cada variante indicada de `finished_items`,
    reutilizando _venta_items_para_producto -- la misma función que ya arma
    estas líneas al crear la Cotización/OV. Pensado para el editor de
    'Cantidades confirmadas por talla' (panel de OV embebido en el Costeo):
    al agregar una variante que no estaba antes en las líneas, esto evita
    reconstruir a mano en el frontend campos que ya se les olvidó una vez
    (UOM, descripción con la talla) -- se arma siempre igual de completa,
    aquí o al crear el documento desde cero.

    ``desglose``: opcional, {finished_item: {talla_code: qty}} -- la
    cantidad real que el cliente confirmó por CADA talla individual del
    grupo (capturada en el mismo editor); si se manda, la descripción lista
    talla por talla con su cantidad en vez de solo la etiqueta agrupada.

    ``cantidades``: opcional, {finished_item: qty} -- con ella el precio de la
    línea sale de la tabla por volumen de la variante para esa cantidad (si la
    tiene); si no, su precio de venta del costeo. Una talla que el cliente agrega
    en la OV (ej. 5XL) entra en la línea de su variante y toma ese mismo precio.

    Devuelve {finished_item: dict}."""
    if isinstance(finished_items, str):
        finished_items = frappe.parse_json(finished_items)
    if isinstance(desglose, str):
        desglose = frappe.parse_json(desglose)
    if isinstance(cantidades, str):
        cantidades = frappe.parse_json(cantidades)
    desglose = desglose or {}
    cantidades = cantidades or {}
    doc = frappe.get_doc("Costeo", costeo)
    pedidos = set(finished_items or [])
    out = {}
    for p in doc.costeo_producto:
        if p.finished_item not in pedidos or not p.get("variante_talla_de"):
            continue
        items = _venta_items_para_producto(doc, p)
        if not items:
            continue
        item = items[0]
        desglose_prod = desglose.get(p.finished_item)
        if desglose_prod:
            talla_row = next((t for t in doc.tabla_tallas_costeo if t.finished_item == p.finished_item), None)
            item["description"] = _build_variante_description(
                talla_row.genero if talla_row else "", None, p.get("talla_grupo_label"), desglose=desglose_prod,
            )
        qty = flt(cantidades.get(p.finished_item))
        if qty > 0:
            item["rate"] = item["price_list_rate"] = _precio_por_volumen(p.finished_item, qty, doc.cliente) or item["rate"]
        out[p.finished_item] = item
    return out


def _precio_por_volumen(item_code, qty, customer=None):
    """Precio de la tabla por volumen del artículo (Pricing Rule de venta, tipo Rate)
    para `qty` piezas, o None si ninguna aplica. Una regla del cliente gana sobre una
    general; a igualdad, la de mayor prioridad."""
    hoy = nowdate()
    reglas = frappe.db.sql("""
        select pr.rate, pr.customer, ifnull(pr.priority, 0) as priority
        from `tabPricing Rule` pr
        join `tabPricing Rule Item Code` pri on pri.parent = pr.name
        where pri.item_code = %(item)s and pr.disable = 0 and pr.selling = 1 and pr.rate_or_discount = 'Rate'
          and ifnull(pr.min_qty, 0) <= %(qty)s and (ifnull(pr.max_qty, 0) = 0 or pr.max_qty >= %(qty)s)
          and (ifnull(pr.customer, '') = '' or pr.customer = %(customer)s)
          and (pr.valid_from is null or pr.valid_from <= %(hoy)s)
          and (pr.valid_upto is null or pr.valid_upto >= %(hoy)s)
    """, {"item": item_code, "qty": flt(qty), "customer": customer or "", "hoy": hoy}, as_dict=True)
    if not reglas:
        return None
    reglas.sort(key=lambda r: (1 if r.customer else 0, cint(r.priority)), reverse=True)
    return flt(reglas[0].rate)


def sincronizar_qty_variantes_a_costeo(venta_doc) -> list:
    """`venta_doc` = Sales Order o Quotation YA VALIDADO (docstatus=1), con
    `.costeo` seteado -- se llama justo después de `doc.submit()`
    (submit_sales_order/submit_quotation/validar_documento). Recorre TODAS
    las variantes de talla del Costeo (no solo las que aparecen en las
    líneas): si el item_code de una variante SÍ está en alguna línea, su
    cantidad (sumada si hay más de una) se vuelve la oficial; si el cliente
    la quitó por completo de la Cotización/OV (no aparece en ninguna línea),
    se sincroniza como oficialmente qty=0 -- "el cliente no la quiere" es
    una respuesta real, no se deja sin tocar. En ambos casos se actualiza
    Costeo Producto.qty/total_sales_price y Costeo Producto Talla
    (qty + estado_cantidad='Definida'), para que los análisis finales del
    Costeo usen la cantidad real acordada, no el 1 de referencia con el que
    se creó la variante. Productos NORMALES (sin variante_talla_de) nunca
    se tocan aquí -- su cantidad quedó fija desde antes. Antes de Validar
    (documento en borrador) no se toca el Costeo -- todavía puede cambiar o
    descartarse."""
    costeo_name = venta_doc.get("costeo")
    if not costeo_name:
        return []

    variantes = _variantes_de_costeo(costeo_name)
    if not variantes:
        return []

    # Suma por item_code -- una variante nunca debería tener más de una línea,
    # pero sumar en vez de tomar la primera es más robusto si alguien duplicó
    # el renglón a mano. Una variante que el cliente ya NO quiere simplemente
    # no tiene ninguna línea -- no se ignora, se sincroniza como qty=0 más
    # abajo (usar variantes.keys() en vez de solo qty_por_item.keys() es lo
    # que permite detectar ese caso: "ausente" también es una respuesta real).
    qty_por_item = {}
    for row in venta_doc.get("items") or []:
        if row.item_code in variantes:
            qty_por_item[row.item_code] = qty_por_item.get(row.item_code, 0) + flt(row.qty)

    # En la COTIZACIÓN una variante sin línea es una talla atípica "sobre pedido" (ver
    # _variante_pendiente): el cliente todavía no responde, así que se queda como está.
    # Solo la Orden de Venta toma la ausencia como "no la quiere" (qty 0).
    if venta_doc.doctype == "Quotation":
        variantes = {k: v for k, v in variantes.items() if k in qty_por_item}
        if not variantes:
            return []

    doc = frappe.get_doc("Costeo", costeo_name)
    tocado = False

    for prod in doc.costeo_producto:
        if prod.finished_item not in variantes:
            continue
        nueva_qty = qty_por_item.get(prod.finished_item, 0)
        if flt(prod.qty) == nueva_qty:
            continue
        prod.qty = nueva_qty
        prod.total_sales_price = flt(prod.unit_sales_price) * nueva_qty
        tocado = True

    # El reporte de "qué cambió" se arma aquí, no en el loop de arriba -- una
    # variante puede llegar a la OV con la MISMA cantidad de referencia (1) con
    # la que se creó, y aun así debe dejar de estar "Pendiente por cliente" al
    # validarse (ver docstring); eso también cuenta como un cambio real aunque
    # el número no se haya movido.
    cambios = []
    for talla in doc.tabla_tallas_costeo:
        if talla.finished_item not in variantes:
            continue
        nueva_qty = qty_por_item.get(talla.finished_item, 0)
        if talla.qty != nueva_qty or talla.estado_cantidad != "Definida":
            cambios.append({
                "finished_item": talla.finished_item,
                "talla_grupo_label": variantes[talla.finished_item].talla_grupo_label,
                "qty_anterior": flt(talla.qty),
                "qty_nueva": nueva_qty,
            })
            tocado = True
        talla.qty = nueva_qty
        talla.estado_cantidad = "Definida"
        talla.costo_total = flt(talla.costo_unitario) * nueva_qty

    if not tocado:
        return []

    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    doc.flags.ignore_validate_update_after_submit = True
    doc.save()
    frappe.db.commit()
    return cambios


_CHILD_ROW_SYSTEM_FIELDS = ("name", "parent", "parentfield", "parenttype", "idx",
                            "creation", "modified", "modified_by", "owner", "docstatus")


def _slug_item_code(base_item_code, texto):
    slug = "".join(c if (c.isalnum() or c in "-_") else "-" for c in (texto or "")).strip("-").upper()
    return f"{base_item_code}-{slug}" if slug else f"{base_item_code}-VAR"


def _nombre_talla_extra(doc, base, item_code=None):
    """«TALLA EXTRA» para el primer grupo de tallas extra de un producto, «TALLA EXTRA 2»
    para el segundo, etc. Se salta los números ya usados (en este costeo o por un
    artículo que ya existe con ese código, de otro costeo del mismo producto)."""
    usados = {p.finished_item for p in doc.costeo_producto}
    n = 1 + sum(1 for p in doc.costeo_producto if p.get("variante_talla_de") == base.finished_item)
    while True:
        nombre = "TALLA EXTRA" if n == 1 else f"TALLA EXTRA {n}"
        codigo = _slug_item_code(base.finished_item, nombre)
        texto = f"{base.finished_item} - {nombre}".upper()
        if item_code or (not frappe.db.exists("Item", codigo) and codigo not in usados and texto not in usados):
            return nombre
        n += 1


@frappe.whitelist()
def crear_variante_talla(costeo: str, producto_base: str, genero: str = None, talla: str = None,
                          qty: float = 0, pendiente: bool = False, item_code: str = None,
                          talla_grupo_label: str = None, materiales=None) -> dict:
    """Crea una 'Variante de talla' de un producto ya cargado en el Costeo: un
    renglón de Costeo Producto NUEVO E INDEPENDIENTE (su propio artículo, sus
    propios materiales, sus propias etapas, su propio precio/margen) -- para
    tallas que necesitan más/otro material, no solo un ajuste de precio. Se
    clonan los materiales y etapas del producto base como punto de partida; el
    enlace `variante_talla_de` es solo para mostrarla agrupada en pantalla,
    nunca se fusiona de vuelta en Cotización/Orden de Venta/Factura -- ahí
    genera su propia línea, con su propio precio y descripción, como cualquier
    otro producto del costeo.

    ``producto_base``: el `name` (o `finished_item`) del renglón de Costeo
    Producto que se va a clonar.
    ``genero``/``talla``: igual que en Costeo Producto Talla -- una o varias
    tallas (separadas por coma) que cubre esta variante. Se guarda como un
    renglón de talla informativo en la propia variante (el precio de la
    variante es el suyo propio).
    ``qty``: cantidad a producir de esta variante; si ``pendiente`` es True,
    qty se ignora y queda en 0 con estado 'Pendiente por cliente'.
    ``item_code``: opcional -- si no se manda, se genera solo a partir del
    artículo base + la(s) talla(s).

    El producto base puede seguir en TEXTO LIBRE (todavía sin artículo, que se
    da de alta al pasar a cotización): en ese caso la variante también nace en
    texto libre ("<producto base> - <talla>") y se da de alta en el mismo paso,
    con el mismo modal, después de su producto base. Las tallas extra se
    deciden al costear, antes de que exista ningún artículo.

    ``materiales``: opcional, los consumos que CAMBIAN en esta talla, en una sola
    llamada con la creación -- ``[{material_id, internal_qty}]`` con el material_id
    del renglón del producto BASE y el consumo por prenda en la UDM de ese renglón.
    Lo que no venga se clona igual que el base."""
    if isinstance(materiales, str):
        materiales = json.loads(materiales) if materiales else []
    consumos = {m.get("material_id"): flt(m.get("internal_qty")) for m in (materiales or []) if m.get("material_id")}
    doc = frappe.get_doc("Costeo", costeo)
    base = next((p for p in doc.costeo_producto if p.name == producto_base or p.finished_item == producto_base), None)
    if not base or not base.finished_item:
        frappe.throw(_("No se encontró ese producto en este costeo."))
    # Una talla extra siempre cuelga del producto base, nunca de otra talla extra: si se
    # pide desde una variante, se sube a su base (antes salía «…-CABALLERO-XXL-3XL-DAMA-…»
    # y la variante quedaba colgada de la otra).
    vistos = set()
    while base.get("variante_talla_de") and base.finished_item not in vistos:
        vistos.add(base.finished_item)
        padre = next((p for p in doc.costeo_producto if p.finished_item == base.variante_talla_de), None)
        if not padre:
            break
        base = padre

    pendiente = frappe.parse_json(pendiente) if isinstance(pendiente, str) else bool(pendiente)
    qty_final = 0 if pendiente else flt(qty)
    if not pendiente and qty_final <= 0:
        frappe.throw(_("Indica la cantidad de esta variante, o márcala como pendiente."))

    label = talla_grupo_label or " ".join(filter(None, [genero, _tallas_label(talla)])) or "Variante"
    # El artículo se llama como el producto + «TALLA EXTRA» (o «TALLA EXTRA 2», 3… si ya
    # hay otro grupo): las tallas que cubre van en su etiqueta (talla_grupo_label) y en la
    # descripción de cada documento. Antes el nombre traía las tallas con las que nació
    # (…-CABALLERO-44-46) y dejaba de ser cierto al agregarle otra talla en la OV.
    nombre_extra = _nombre_talla_extra(doc, base, item_code)
    if frappe.db.exists("Item", base.finished_item):
        item_code = item_code or _slug_item_code(base.finished_item, nombre_extra)
        if frappe.db.exists("Item", item_code):
            frappe.throw(_("Ya existe un artículo con ese código ({0}).").format(item_code))

        base_item = frappe.get_doc("Item", base.finished_item)
        nuevo_item = frappe.copy_doc(base_item)
        nuevo_item.item_code = item_code
        nuevo_item.item_name = f"{base_item.item_name} - {nombre_extra}"
        # La imagen SÍ se hereda a propósito (frappe.copy_doc ya la trae) -- es la
        # misma prenda, solo cambia talla/consumo; el frontend la vuelve a jalar del
        # Artículo en cada carga (fetchItemImage), así que basta con no borrarla aquí.
        # item_defaults (almacén/cuentas por compañía) TAMBIÉN se hereda a
        # propósito -- es la misma prenda en el mismo almacén, solo cambia la
        # talla; sin esto la variante quedaba sin almacén de entrega configurado
        # para ninguna compañía y tronaba al pasarla a Cotización/Orden de Venta
        # ("Almacén de entrega requerido para el inventario del producto...").
        nuevo_item.default_bom = None
        nuevo_item.flags.ignore_permissions = True
        nuevo_item.flags.ignore_mandatory = True
        # La copia trae el precio estándar del base: ver insertar_item_con_precio_estandar
        # (sin esto, un empleado sin permiso de crear precios no podía crear la variante).
        item_api.insertar_item_con_precio_estandar(nuevo_item)
        nuevo_codigo = nuevo_item.name
    else:
        # Base en texto libre: la variante también, sin artículo todavía (ver docstring).
        nuevo_codigo = (item_code or f"{base.finished_item} - {nombre_extra}").strip().upper()
        if any(p.finished_item == nuevo_codigo for p in doc.costeo_producto):
            frappe.throw(_("Este costeo ya tiene un producto llamado «{0}».").format(nuevo_codigo))

    # La variante sale del total del base, no se suma (Costeo.repartir_total_con_tallas_extra):
    # se fija el total ANTES de agregarla, o un costeo de antes (sin cantidad total)
    # la contaría como parte de un total más grande y el base no bajaría.
    if not cint(base.get("qty_total")):
        base.qty_total = cint(base.qty) + sum(cint(v.qty) if cint(v.qty) > 0 else 1 for v in doc.costeo_producto
                                              if v.get("variante_talla_de") == base.finished_item)

    nueva = doc.append("costeo_producto", {})
    for f in ("shipping_cost", "labeling_cost", "packaging_cost", "overhead_pct", "margin_pct"):
        nueva.set(f, base.get(f))
    nueva.finished_item = nuevo_codigo
    # Sin esto la imagen de una variante en texto libre se perdía: no hay artículo
    # del cual jalarla (en la rama de arriba la trae el artículo clonado).
    nueva.image = base.get("image")
    nueva.qty = qty_final
    nueva.description = base.description
    nueva.variante_talla_de = base.finished_item
    nueva.talla_grupo_label = label
    # La variante va justo debajo de su producto base (después de las variantes que ya
    # tenga), no al final: así se ve en Costear y así salen las líneas de Cotización,
    # Orden de Venta y Factura, que recorren los productos en este orden.
    filas = [p for p in doc.costeo_producto if p is not nueva]
    pos = max(i for i, p in enumerate(filas) if p is base or p.get("variante_talla_de") == base.finished_item) + 1
    filas.insert(pos, nueva)
    doc.set("costeo_producto", filas)
    for i, p in enumerate(doc.costeo_producto, 1):
        p.idx = i  # set() conserva el idx de las filas que ya existían

    # stage_id (Etapas Costeo) y material_id (Costeo Producto Detalle) son
    # identificadores GLOBALES del costeo, no por producto -- varias pantallas
    # los usan para cruzar datos sin filtrar por producto a la vez (ej.
    # materialesDelPunto en el frontend, o Costeo Material Etapa/
    # tabla_materiales_etapa aquí abajo). Copiarlos tal cual entre el producto
    # base y su variante los deja COMPARTIDOS -- un material o etapa de la
    # variante se confunde con el del base (se edita uno pensando que es el
    # otro). Por eso se regenera un id nuevo para cada fila clonada, y se
    # reescriben las referencias que apuntan a esos ids (recibe_de, etapa).
    stage_id_map = {}
    for e in doc.tabla_etapas_costeo:
        if e.producto_terminado == base.finished_item and e.stage_id:
            stage_id_map[e.stage_id] = frappe.generate_hash(length=10)

    for e in list(doc.tabla_etapas_costeo):
        if e.producto_terminado != base.finished_item:
            continue
        data = e.as_dict()
        for k in _CHILD_ROW_SYSTEM_FIELDS:
            data.pop(k, None)
        data["producto_terminado"] = nuevo_codigo
        # clonado_de_stage_id: el stage_id ORIGINAL de la base (antes de
        # remapear) -- es lo que le permite a guardar_flujo_operaciones
        # encontrar esta fila cuando alguien edita la operación equivalente
        # en el producto base y propagarle el mismo cambio.
        data["clonado_de_stage_id"] = e.stage_id
        data["stage_id"] = stage_id_map.get(e.stage_id) or frappe.generate_hash(length=10)
        recibe_de_viejos = [s.strip() for s in (e.recibe_de or "").split(",") if s.strip()]
        data["recibe_de"] = ",".join(stage_id_map.get(s, s) for s in recibe_de_viejos)
        doc.append("tabla_etapas_costeo", data)

    material_id_map = {}
    for d in doc.costeo_producto_detalle:
        if d.finished_item == base.finished_item and d.material_id:
            material_id_map[d.material_id] = frappe.generate_hash(length=10)

    for d in list(doc.costeo_producto_detalle):
        if d.finished_item != base.finished_item:
            continue
        data = d.as_dict()
        for k in _CHILD_ROW_SYSTEM_FIELDS:
            data.pop(k, None)
        data["finished_item"] = nuevo_codigo
        # clonado_de_material_id: mismo criterio que clonado_de_stage_id arriba.
        data["clonado_de_material_id"] = d.material_id
        data["material_id"] = material_id_map.get(d.material_id) or frappe.generate_hash(length=10)
        if d.etapa:
            data["etapa"] = stage_id_map.get(d.etapa, d.etapa)
        # Consumo propio de esta talla (ver ``materiales``): misma fórmula que
        # ajustar_material_variante_talla y que la pantalla de Costear.
        if d.material_id in consumos:
            data["internal_qty"] = consumos[d.material_id]
            data["rendimiento"] = round(1 / data["internal_qty"], 4) if data["internal_qty"] > 0 else 0
            data["total"] = round(data["internal_qty"] * flt(d.unit_price or 0), 2)
        # Total a comprar de la VARIANTE (consumo x SUS piezas) -- copiarlo tal cual
        # dejaba el total del producto base en la variante.
        data["supplier_qty"] = flt(data.get("internal_qty")) * flt(qty_final)
        doc.append("costeo_producto_detalle", data)

    # Costeo Material Etapa (tabla_materiales_etapa): reparte un material entre
    # varias etapas del MISMO producto -- se clonan solo las filas de los
    # materiales que sí se acaban de clonar arriba, con sus ids ya remapeados.
    # Si la talla cambia el consumo de un material, su reparto por etapa se escala en la
    # misma proporción -- copiarlo tal cual dejaba el de la base (1.45 m en etapas con
    # 1.65 m de consumo), y lo que cada etapa recibe ya no sumaba lo que lleva la prenda.
    consumo_base = {d.material_id: flt(d.internal_qty) for d in doc.costeo_producto_detalle
                    if d.finished_item == base.finished_item and d.material_id}
    for r in list(doc.get("tabla_materiales_etapa") or []):
        # Solo si su etapa también se clonó: conservar el stage_id original la dejaba
        # apuntando a una etapa del producto base (fila huérfana para la variante).
        if r.material_id in material_id_map and r.stage_id in stage_id_map:
            qty = flt(r.qty)
            if r.material_id in consumos and consumo_base.get(r.material_id):
                qty = round(qty * consumos[r.material_id] / consumo_base[r.material_id], 6)
            doc.append("tabla_materiales_etapa", {
                "material_id": material_id_map[r.material_id],
                "stage_id": stage_id_map[r.stage_id],
                "qty": qty,
            })

    # Piezas declaradas (Costeo Sub Ensamblaje): la variante comparte el flujo de su
    # base, piezas incluidas. guardar_subensamblajes ya las propaga a las variantes,
    # pero solo cuando alguien vuelve a guardar el paso Flujo de Producción: una
    # variante creada DESPUÉS de declarar las piezas nacía sin ellas y se producía
    # por operación en vez de por pieza, sin ningún aviso. Mismo criterio que allá:
    # stage_ids traducidos a los de la variante; sin ninguno, la fila no se copia.
    for s in list(doc.get("tabla_subensamblajes_costeo") or []):
        if s.producto_terminado != base.finished_item:
            continue
        sids = [stage_id_map[x.strip()] for x in (s.stage_ids or "").split(",") if x.strip() in stage_id_map]
        if not sids:
            continue
        doc.append("tabla_subensamblajes_costeo", {
            "producto_terminado": nuevo_codigo, "nombre": s.nombre,
            "stage_ids": ",".join(dict.fromkeys(sids)), "multiplicador": s.multiplicador,
        })

    doc.append("tabla_tallas_costeo", {
        "finished_item": nuevo_codigo,
        "genero": genero or "",
        "talla": talla or "",
        "qty": qty_final,
        "estado_cantidad": "Pendiente por cliente" if pendiente else "Definida",
    })

    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    # Un Costeo validado (docstatus=1) normalmente queda bloqueado para editarse --
    # agregar una variante de talla es una excepción deliberada (mismo espíritu que
    # costo_unitario/precio_venta con allow_on_submit en Costeo Producto Talla):
    # solo AGREGA un producto nuevo e independiente, no toca ningún dato ya
    # validado de los productos existentes.
    doc.flags.ignore_validate_update_after_submit = True
    doc.save()
    frappe.db.commit()
    return {"item_code": nuevo_codigo, "producto_row": nueva.name}


@frappe.whitelist()
def ajustar_material_variante_talla(costeo: str, finished_item: str, item_code: str, internal_qty: float) -> dict:
    """Ajusta el consumo por pieza (Costeo Producto Detalle.internal_qty) de UN
    material ya clonado en una variante de talla (ver crear_variante_talla) --
    para capturar 'esta talla usa más/menos de tal material'. Recalcula
    rendimiento (su inverso) y supplier_qty/total con la misma fórmula que la
    pantalla de Costear (ver recalcDetalle en el frontend); los totales
    agregados del producto (costo/precio) se recalculan solos al recargar el
    costeo en pantalla, igual que con cualquier edición de materiales.
    Guarda aunque el Costeo ya esté validado (mismo criterio que
    crear_variante_talla)."""
    doc = frappe.get_doc("Costeo", costeo)
    row = next((d for d in doc.costeo_producto_detalle
                if d.finished_item == finished_item and d.item == item_code), None)
    if not row:
        frappe.throw(_("No se encontró ese material en esa variante."))
    prod = next((p for p in doc.costeo_producto if p.finished_item == finished_item), None)

    row.internal_qty = flt(internal_qty)
    row.rendimiento = round(1 / row.internal_qty, 4) if row.internal_qty > 0 else 0
    row.supplier_qty = round(row.internal_qty * flt(prod.qty if prod else 0), 2)
    row.total = round(row.internal_qty * flt(row.unit_price or 0), 2)

    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    doc.flags.ignore_validate_update_after_submit = True
    doc.save()
    frappe.db.commit()
    return {"ok": True, "internal_qty": row.internal_qty, "rendimiento": row.rendimiento, "total": row.total}


@frappe.whitelist()
def crear_cotizacion(
    costeo: str, valid_till=None, payment_terms_template=None, tc_name=None, custom_tipo_formato=None,
    currency=None, selling_price_list=None, taxes_and_charges=None, contact_email=None, contact_mobile=None,
) -> dict:
    """Crea una Quotation en BORRADOR desde el Costeo con los datos manuales."""
    requiere_vista("cotizar")  # accesos por vista
    doc = frappe.get_doc("Costeo", costeo)

    quot = frappe.new_doc("Quotation")
    quot.quotation_to = "Customer"
    quot.party_name = doc.cliente
    quot.company = doc.compañia
    quot.transaction_date = nowdate()

    if valid_till:
        quot.valid_till = valid_till
    if payment_terms_template:
        quot.payment_terms_template = payment_terms_template
    if tc_name:
        quot.tc_name = tc_name
        quot.terms = resolver_terminos(tc_name)
    if currency:
        quot.currency = currency
    if selling_price_list:
        quot.selling_price_list = selling_price_list
    if contact_email:
        quot.contact_email = contact_email
    if contact_mobile:
        quot.contact_mobile = contact_mobile
    if frappe.db.has_column("Quotation", "custom_tipo_formato"):
        quot.custom_tipo_formato = custom_tipo_formato or "Normal"

    if frappe.db.has_column("Quotation", "costeo"):
        quot.costeo = costeo

    _aplicar_impuestos_venta(quot, taxes_and_charges or _get_sales_tax_template(doc.compañia))

    for p in doc.costeo_producto:
        if _variante_pendiente(doc, p):
            continue
        for item in _venta_items_para_producto(doc, p):
            quot.append("items", item)

    quot.flags.ignore_permissions = True
    quot.insert()  # queda en borrador (docstatus 0)

    frappe.db.set_value("Costeo", costeo, "costeo_status", "Cotizado")

    return {"name": quot.name, "docstatus": quot.docstatus}


@frappe.whitelist()
def materializar_producto_terminado(
    costeo: str,
    old_finished_item: str,
    item_code: str,
    item_name: str,
    stock_uom: str,
    precio_venta=None,
    item_group: str = None,
    pricing_rules=None,
    uom_conversions=None,
    description: str = None,
    image: str = None,
    precios_variantes=None,
) -> dict:
    """Materializa el Producto Terminado de un renglón de Costeo: crea el Item (si
    item_code todavía no existe) reutilizando item_api.create_item, con su precio
    de venta y reglas de precio opcionales, y reescribe el texto libre por el
    item_code final en las 3 tablas hijas que lo correlacionan por igualdad de
    texto (costeo_producto, costeo_producto_detalle, tabla_etapas_costeo) — deben
    quedar sincronizadas o Costeo.cleanup_orphan_children() borraría en el
    siguiente guardado las filas de materiales/etapas de ese producto."""
    requiere_vista("costear", "alta")  # accesos por vista
    if isinstance(pricing_rules, str):
        pricing_rules = json.loads(pricing_rules) if pricing_rules else None
    if isinstance(uom_conversions, str):
        uom_conversions = json.loads(uom_conversions) if uom_conversions else None
    # {texto de la variante: [reglas de precio por volumen]} -- ver _materializar_variantes.
    if isinstance(precios_variantes, str):
        precios_variantes = json.loads(precios_variantes) if precios_variantes else None

    # La tabla por volumen nunca baja del precio de venta del costeo (ni en el producto
    # base ni en una talla extra): ese precio ya es el piso con el que se costeó.
    piso = flt(precio_venta, 2)
    for r in pricing_rules or []:
        if piso and flt(r.get("rate")) and flt(r.get("rate"), 2) < piso:
            frappe.throw(_("{0}: el precio por volumen ({1}) no puede ser menor al precio de venta del costeo ({2}).").format(
                item_name or item_code, frappe.format_value(flt(r.get("rate")), "Currency"), frappe.format_value(piso, "Currency")))

    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _guess_finished_goods_warehouse

    company = frappe.db.get_value("Costeo", costeo, "compañia")
    price_list = frappe.db.get_default("selling_price_list") or "Venta estándar"
    # Almacén de PRODUCTO TERMINADO. Sin esto el Item nacía sin almacén por defecto y
    # el recibo de la última etapa de maquila lo metía donde cayera -- en la práctica,
    # al almacén de materia prima. Materiales y sub-ensamblajes ya lo resolvían así
    # (ver materializar_articulo, con almacen_materias_primas / almacen_trabajo_en_proceso);
    # el terminado no tiene campo propio en el Costeo, así que se deduce por nombre,
    # igual que hace _build_stage_subcontracting_rows al fijar el almacén destino.
    fg_warehouse = _guess_finished_goods_warehouse(company)

    if not frappe.db.exists("Item", item_code):
        item_default = {"company": company, "default_price_list": price_list}
        if fg_warehouse:
            item_default["default_warehouse"] = fg_warehouse
        payload = {
            "item_code": item_code,
            "item_name": item_name,
            "item_group": item_group or "Productos Terminados",
            "stock_uom": stock_uom,
            "is_stock_item": 1,
            "is_sales_item": 1,
            "is_purchase_item": 0,
            "include_item_in_manufacturing": 1,
            "is_sub_contracted_item": 1,
            "item_defaults": [item_default],
        }
        if description:
            payload["description"] = description
        if image:
            payload["image"] = image
        if uom_conversions:
            payload["uom_conversions"] = uom_conversions
        if precio_venta:
            payload["item_prices"] = [{"price_list": price_list, "price_list_rate": precio_venta}]
            payload["standard_rate"] = precio_venta
        if pricing_rules:
            payload["pricing_rules"] = [
                {**r, "selling": 1, "company": company, "for_price_list": price_list}
                for r in pricing_rules
            ]
        item_api.create_item(json.dumps(payload), ignore_mandatory=True)
    elif precio_venta:
        existing = frappe.db.get_value("Item Price", {"item_code": item_code, "price_list": price_list}, "name")
        if existing:
            frappe.db.set_value("Item Price", existing, "price_list_rate", precio_venta)
        else:
            price_doc = frappe.new_doc("Item Price")
            price_doc.item_code = item_code
            price_doc.item_name = item_name
            price_doc.price_list = price_list
            price_doc.uom = stock_uom
            price_doc.price_list_rate = precio_venta
            price_doc.currency = frappe.db.get_value("Price List", price_list, "currency") or "MXN"
            price_doc.flags.ignore_permissions = True
            price_doc.insert()

    # Item que ya existía (creado desde el catálogo, importado, o de un costeo previo):
    # se le completa el almacén de producto terminado SOLO si viene vacío -- si alguien
    # ya eligió uno a propósito, no se le pisa.
    if fg_warehouse and frappe.db.exists("Item", item_code):
        fila_default = frappe.db.get_value(
            "Item Default", {"parent": item_code, "company": company}, ["name", "default_warehouse"], as_dict=True
        )
        if fila_default and not fila_default.default_warehouse:
            frappe.db.set_value("Item Default", fila_default.name, "default_warehouse", fg_warehouse)
        elif not fila_default:
            item_doc = frappe.get_doc("Item", item_code)
            item_doc.append("item_defaults", {"company": company, "default_warehouse": fg_warehouse})
            item_doc.flags.ignore_permissions = True
            item_doc.flags.ignore_mandatory = True
            item_doc.save()

    if old_finished_item and old_finished_item != item_code:
        frappe.db.set_value(
            "Costeo Producto", {"parent": costeo, "finished_item": old_finished_item}, "finished_item", item_code
        )
        # Variantes de talla que apuntan al producto base renombrado.
        if frappe.db.has_column("Costeo Producto", "variante_talla_de"):
            frappe.db.set_value(
                "Costeo Producto", {"parent": costeo, "variante_talla_de": old_finished_item},
                "variante_talla_de", item_code,
            )
        frappe.db.set_value(
            "Costeo Producto Detalle",
            {"parent": costeo, "finished_item": old_finished_item},
            "finished_item",
            item_code,
        )
        frappe.db.set_value(
            "Etapas Costeo",
            {"parent": costeo, "producto_terminado": old_finished_item},
            "producto_terminado",
            item_code,
        )
        frappe.db.set_value(
            "Costeo Producto Talla",
            {"parent": costeo, "finished_item": old_finished_item},
            "finished_item",
            item_code,
        )
        # Piezas declaradas (sub-ensamblajes) y lotes también van por nombre de
        # producto: sin renombrarlas, al dar de alta un producto de texto libre sus
        # piezas quedaban apuntando al nombre viejo y la producción por pieza se
        # desactivaba en silencio (BOM por operación en vez de por pieza).
        for child_dt in ("Costeo Sub Ensamblaje", "Costeo Lote"):
            if frappe.db.table_exists(child_dt):
                frappe.db.set_value(
                    child_dt, {"parent": costeo, "producto_terminado": old_finished_item},
                    "producto_terminado", item_code,
                )

    if image:
        _imagen_del_producto(costeo, item_code, image)

    frappe.db.commit()
    # Al dar de alta el producto base, sus variantes de talla (aún en texto libre) se
    # dan de alta solas: no tiene caso pedir un modal por cada talla extra.
    return {"item_code": item_code, "variantes": _materializar_variantes(costeo, item_code, precios_variantes)}


def _imagen_del_producto(costeo, item_code, url):
    """La imagen elegida al dar de alta el producto (o al cambiarla en uno que ya
    existía) queda en el artículo (Item.image) y en su renglón del costeo, ligada a los
    dos: un archivo privado solo lo ve quien puede ver el documento al que está ligado."""
    if not url or not frappe.db.exists("Item", item_code):
        return
    if frappe.db.get_value("Item", item_code, "image") != url:
        frappe.db.set_value("Item", item_code, "image", url)
    frappe.db.set_value("Costeo Producto", {"parent": costeo, "finished_item": item_code}, "image", url)
    if url.startswith(("/private/files/", "/files/")) and not frappe.db.exists(
            "File", {"file_url": url, "attached_to_doctype": "Item", "attached_to_name": item_code}):
        origen = frappe.get_all("File", filters={"file_url": url}, fields=["file_name"], limit=1)
        if origen:
            try:
                frappe.get_doc({"doctype": "File", "file_url": url, "file_name": origen[0].file_name,
                                "is_private": int(url.startswith("/private/")), "attached_to_doctype": "Item",
                                "attached_to_name": item_code, "attached_to_field": "image"}).insert(ignore_permissions=True)
            except Exception:
                frappe.log_error(title=f"Imagen de {item_code} sin ligar al artículo: {url}")
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import ligar_imagenes_al_costeo

    ligar_imagenes_al_costeo(frappe.get_doc("Costeo", costeo))


def _materializar_variantes(costeo, producto_base, precios_variantes=None):
    """Da de alta el artículo de cada variante de talla de `producto_base` que siga en
    texto libre: código "<artículo base>-<talla>" (mismo que crear_variante_talla cuando
    el base ya era artículo), nombre "<nombre base> - <talla>", la UDM y el grupo del
    base, y el precio de venta de la PROPIA variante en el costeo. Si el base todavía
    no es artículo no hace nada. Devuelve [{old, item_code}] para que la pantalla
    renombre su copia local.

    ``precios_variantes``: {texto de la variante: [{min_qty, max_qty, rate}, ...]} --
    la escala de precios por volumen de CADA talla, capturada a mano en el mismo modal
    del producto base (no se deriva de la del base: la decide el usuario). Igual que
    las del base, son Pricing Rule por código de artículo: el rango lo decide la
    cantidad de su propia línea en la cotización/OV."""
    precios_variantes = precios_variantes or {}
    if not producto_base or not frappe.db.exists("Item", producto_base):
        return []
    base = frappe.db.get_value("Item", producto_base, ["item_name", "stock_uom", "item_group", "image"], as_dict=True)
    filas = frappe.get_all(
        "Costeo Producto",
        filters={"parent": costeo, "parenttype": "Costeo", "variante_talla_de": producto_base},
        fields=["finished_item", "talla_grupo_label", "unit_sales_price", "description", "image"],
        order_by="idx",
    )
    hechas = []
    for v in filas:
        if not v.finished_item or frappe.db.exists("Item", v.finished_item):
            continue
        etiqueta = v.talla_grupo_label or v.finished_item.rsplit(" - ", 1)[-1]
        codigo = _slug_item_code(producto_base, etiqueta)
        n = 2
        while frappe.db.exists("Item", codigo):  # un código ocupado no detiene la cotización
            codigo = f"{_slug_item_code(producto_base, etiqueta)}-{n}"
            n += 1
        materializar_producto_terminado(
            costeo=costeo, old_finished_item=v.finished_item, item_code=codigo,
            item_name=f"{base.item_name} - {etiqueta}", stock_uom=base.stock_uom,
            precio_venta=v.unit_sales_price, item_group=base.item_group,
            description=v.description, image=v.image or base.image,
            pricing_rules=[r for r in (precios_variantes.get(v.finished_item) or []) if flt(r.get("rate")) > 0] or None,
        )
        hechas.append({"old": v.finished_item, "item_code": codigo})
    return hechas


@frappe.whitelist()
def materializar_variantes_talla(costeo: str, producto_base: str, precios_variantes=None) -> dict:
    """Para un producto base que YA es artículo (se dio de alta antes, o se vinculó a uno
    existente): da de alta sus variantes de talla pendientes, con la escala de precios
    por volumen que se haya capturado para cada una."""
    requiere_vista("costear", "alta")  # accesos por vista
    if isinstance(precios_variantes, str):
        precios_variantes = json.loads(precios_variantes) if precios_variantes else None
    return {"variantes": _materializar_variantes(costeo, producto_base, precios_variantes)}


@frappe.whitelist()
def actualizar_cotizacion(
    name: str, valid_till=None, payment_terms_template=None, tc_name=None, custom_tipo_formato=None,
    currency=None, selling_price_list=None, taxes_and_charges=None, contact_email=None, contact_mobile=None,
    items=None,
) -> dict:
    """Actualiza los datos manuales de una cotización en borrador.

    ``items``, si se manda, reemplaza por completo la tabla de artículos (cantidad,
    precio, o artículos nuevos que no vienen del Costeo) -- si se omite, la tabla de
    artículos no se toca (compatibilidad con llamadas que solo editan encabezado)."""
    requiere_vista("cotizar")  # accesos por vista
    doc = frappe.get_doc("Quotation", name)
    if doc.docstatus != 0:
        frappe.throw(_("La cotización ya está validada; no se puede editar."))
    doc.valid_till = valid_till or None
    _poner_plantilla_pago(doc, payment_terms_template)
    doc.tc_name = tc_name or None
    doc.terms = resolver_terminos(tc_name)
    doc.currency = currency or doc.currency
    doc.selling_price_list = selling_price_list or doc.selling_price_list
    _aplicar_impuestos_venta(doc, taxes_and_charges or None)
    doc.contact_email = contact_email or None
    doc.contact_mobile = contact_mobile or None
    if frappe.db.has_column("Quotation", "custom_tipo_formato"):
        doc.custom_tipo_formato = custom_tipo_formato or "Normal"

    if items is not None:
        if isinstance(items, str):
            items = json.loads(items)
        # Se ACTUALIZAN los renglones que ya existen (por su `name`) en vez de borrar
        # la tabla y volverla a armar: la pantalla solo edita artículo, cantidad y
        # precio, y reconstruir desde cero tiraba todo lo demás que trae cada línea --
        # la descripción armada desde el costeo (con el detalle de la talla extra), la
        # UDM, el almacén, la plantilla de impuestos, el enlace al origen...
        existentes = {r.name: r for r in doc.items}
        filas = []
        for r in items:
            if not r.get("item_code"):
                continue
            row = existentes.get(r.get("name"))
            if row is None:
                row = frappe.new_doc("Quotation Item", parent_doc=doc, parentfield="items")
            elif row.item_code != r["item_code"]:
                row.description = None  # otro artículo: su descripción la pone ERPNext
            row.item_code = r["item_code"]
            row.item_name = r.get("item_name") or row.item_name or r["item_code"]
            if "description" in r:
                row.description = r.get("description") or row.description
            row.qty = flt(r.get("qty")) or 1
            row.rate = flt(r.get("rate"))
            # price_list_rate = rate a propósito: ver _venta_items_para_producto.
            row.price_list_rate = row.rate
            filas.append(row)
        doc.set("items", filas)
        for i, row in enumerate(doc.items, 1):
            row.idx = i
        doc.flags.ignore_permissions = True
        doc.flags.ignore_mandatory = True
        doc.run_method("set_missing_values")
        doc.run_method("calculate_taxes_and_totals")

    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


def _piece_states_de(doc, producto, ops=None):
    """Estados de pieza de un producto del costeo -- ver _resolve_piece_states.

    Punto único de entrada al modelo por pieza desde la capa de API, para que todos
    los consumidores (artículos pendientes, BOMs, paradas, re-empaque) resuelvan la
    misma estructura y no se desincronicen entre sí. ``ops`` evita recalcular las
    operaciones cuando el llamador ya las tiene."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _piezas_de_producto,
        _resolve_piece_states,
        _resolve_production_operations,
    )

    source = doc if isinstance(doc, dict) else doc.as_dict()
    if ops is None:
        etapas = [
            e for e in (source.get("tabla_etapas_costeo") or [])
            if e.get("producto_terminado") == producto
        ]
        ops = _resolve_production_operations(etapas, producto)
    return _resolve_piece_states(ops, _piezas_de_producto(source, producto), producto)


def _items_intermedios(ps):
    """Artículos internos que hay que crear para un producto: los estados de pieza y
    los kit. SIN piezas declaradas son exactamente los ``op.output_item`` de siempre,
    en el mismo orden -- por eso los costeos que no usan piezas no ven ningún cambio."""
    if not ps:
        return []
    items = [e.item for e in ps.estados]
    return list(dict.fromkeys(items))


@frappe.whitelist()
def get_articulos_pendientes(costeo: str) -> dict:
    """Checklist previo a preparar_produccion: agrupa por texto libre único los
    materiales/servicios/subensamblajes de etapas que todavía no resuelven a un
    Item real. Cada grupo se resuelve una sola vez (materializar_articulo) y
    aplica a todos los renglones que comparten ese mismo texto. Incluye pistas
    (precio, UOM del proveedor, factor de conversión) ya capturadas en el
    costeo, para pre-llenar el modal de creación sin pedirle al usuario que
    las vuelva a escribir."""
    doc = frappe.get_doc("Costeo", costeo)

    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    # Operaciones por producto -- fusiona los servicios del mismo proveedor en el
    # mismo punto del flujo (ver _resolve_production_operations). El resultado que
    # hay que materializar es op.output_item (sintético cuando fusiona varias), no
    # el subensamblaje de cada fila.
    ops_por_producto = {}
    piezas_por_producto = {}
    for producto in doc.costeo_producto:
        fi = producto.finished_item
        if not fi:
            continue
        etapas_prod = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == fi]
        ops_por_producto[fi] = _resolve_production_operations(etapas_prod, fi)
        piezas_por_producto[fi] = _piece_states_de(doc, fi, ops_por_producto[fi])

    candidatos = set()
    for d in doc.costeo_producto_detalle:
        if d.concept_type == "Materia Prima" and d.item:
            candidatos.add(d.item)
    for e in doc.tabla_etapas_costeo:
        if e.servicio:
            candidatos.add(e.servicio)
    for fi, ps in piezas_por_producto.items():
        candidatos |= set(_items_intermedios(ps))

    existentes = set()
    if candidatos:
        existentes = set(frappe.get_all("Item", filters={"name": ["in", list(candidatos)]}, pluck="name"))

    grupos = {}

    def add(row_type, texto, item_group_sugerido, supplier, producto_terminado,
            unit_price=None, supplier_uom=None, internal_uom=None, conversion_factor=None,
            precio_compra=None):
        if not texto or texto in existentes:
            return
        g = grupos.setdefault((row_type, texto), {
            "row_type": row_type, "texto": texto, "item_group_sugerido": item_group_sugerido,
            "supplier": None, "productos": [], "unit_price": None,
            "supplier_uom": None, "internal_uom": None, "conversion_factor": None,
            "precio_compra": None,
        })
        if supplier and not g["supplier"]:
            g["supplier"] = supplier
        if producto_terminado and producto_terminado not in g["productos"]:
            g["productos"].append(producto_terminado)
        if unit_price and not g["unit_price"]:
            g["unit_price"] = flt(unit_price)
        if supplier_uom and not g["supplier_uom"]:
            g["supplier_uom"] = supplier_uom
        if internal_uom and not g["internal_uom"]:
            g["internal_uom"] = internal_uom
        if conversion_factor and not g["conversion_factor"]:
            g["conversion_factor"] = flt(conversion_factor)
        # Precio en la UDM del proveedor (el del mazo, no el de la pieza).
        if precio_compra and not g["precio_compra"]:
            g["precio_compra"] = flt(precio_compra)

    for d in doc.costeo_producto_detalle:
        if d.concept_type == "Materia Prima":
            add("material", d.item, "Materia prima", d.supplier, d.finished_item,
                unit_price=d.unit_price, supplier_uom=d.supplier_uom,
                internal_uom=d.internal_uom, conversion_factor=d.conversion_factor,
                precio_compra=d.get("precio_compra"))

    # Servicios: cada fila de etapa aporta un servicio que debe existir como Item,
    # sin importar cómo se agrupen después las etapas en operaciones.
    advertencias = []
    for e in doc.tabla_etapas_costeo:
        lote_qty = flt(e.lote_qty) or 1
        add(
            "servicio_etapa", e.servicio, "Servicios", e.proveedor, e.producto_terminado,
            unit_price=e.precio_servicio,
            internal_uom=e.lote_uom,
            supplier_uom=LOTE_UOM if lote_qty > 1 else None,
            conversion_factor=lote_qty if lote_qty > 1 else None,
        )

    # Sub-ensamblajes: los artículos intermedios que produce el flujo. Sin piezas
    # declaradas es el resultado de cada operación NO terminal (op.output_item, igual
    # que siempre); con piezas declaradas son los ESTADOS DE PIEZA y los KIT (ver
    # _resolve_piece_states). auto_materializar_subensamblajes los crea sin intervención.
    for fi, ops in ops_por_producto.items():
        ps = piezas_por_producto.get(fi)
        for op in ops:
            if op.is_terminal:
                continue
            # Etapa única sin subensamblaje capturado -> output_item cae al producto
            # terminado, lo cual es incorrecto para una etapa intermedia.
            if len(op.member_stage_keys) == 1 and len(op.servicios) == 1 and op.output_item == fi:
                advertencias.append(
                    f'La operación "{(op.servicios[0].get("service_item") if op.servicios else "?")}" de "{fi}" '
                    "todavía no tiene sub-ensamblaje que produce -- complétalo o los BOMs no se podrán crear."
                )
        for item_code in _items_intermedios(ps):
            add("subensamblaje_etapa", item_code, "Sub-Ensamblajes", None, fi)
        advertencias += (ps.avisos if ps else [])

    return {
        "grupos": list(grupos.values()),
        "advertencias": advertencias,
        "company": doc.compañia,
        "almacen_materias_primas": doc.almacen_materias_primas or "",
        "almacen_trabajo_en_proceso": doc.almacen_trabajo_en_proceso or "",
    }


@frappe.whitelist()
def materializar_articulo(costeo: str, row_type: str, texto: str, item_code: str, prefill=None, supplier: str = None, precio: float = None, solo_vincular: bool = False) -> dict:
    """Resuelve un grupo de renglones de material/servicio/subensamblaje en texto
    libre: si item_code ya existe, solo vincula (reescribe el texto libre por el
    item_code en todos los renglones que comparten ese mismo texto); si es nuevo,
    lo crea reutilizando item_api.create_item con el 'prefill' armado en el
    frontend (mismo patrón de ProductoNuevoPage.vue), inyectando el proveedor ya
    conocido del renglón en supplier_items antes de crear. Si el prefill no trae
    item_defaults/item_prices, se completan automáticamente con la compañía,
    almacén y precio de compra ya conocidos del costeo -- para no obligar al
    usuario a repetir configuración que ya existe en el renglón.

    ``solo_vincular=True`` -- usado por "Vincular existente" del checklist de Alta
    de Productos, que NUNCA debe crear un artículo nuevo (eso es lo que hace el
    botón separado "+ Crear", con su propio modal y datos completos). Si
    ``item_code`` no existe todavía, truena en vez de crear un Item a medias con
    lo que sea que el usuario llevaba escrito -- antes, buscar "vincular existente"
    podía crear (y de una vez vincular) un artículo real con un código truncado
    apenas tecleado, con solo un par de letras."""
    requiere_vista("costear", "alta", "flujo_produccion", "preparacion")  # también la llama preparar_produccion  # accesos por vista
    if isinstance(prefill, str):
        prefill = json.loads(prefill) if prefill else {}
    prefill = dict(prefill or {})
    if isinstance(solo_vincular, str):
        solo_vincular = solo_vincular.lower() in ("1", "true", "yes")

    if solo_vincular and not frappe.db.exists("Item", item_code):
        frappe.throw(_(
            'El artículo "{0}" todavía no existe -- créalo primero con el botón "+ Crear".'
        ).format(item_code))

    field_map = {
        "material": ("Costeo Producto Detalle", "item", {"concept_type": "Materia Prima"}),
        "servicio_etapa": ("Etapas Costeo", "servicio", {}),
        "subensamblaje_etapa": ("Etapas Costeo", "subensamblaje", {}),
    }
    if row_type not in field_map:
        frappe.throw(_("Tipo de renglón desconocido: {0}").format(row_type))
    child_doctype, fieldname, extra_filters = field_map[row_type]

    if not frappe.db.exists("Item", item_code):
        prefill["item_code"] = item_code
        if supplier and not prefill.get("supplier_items"):
            prefill["supplier_items"] = [{"supplier": supplier}]

        if not prefill.get("item_defaults"):
            doc = frappe.get_doc("Costeo", costeo)
            warehouse = ""
            if row_type == "material":
                warehouse = doc.almacen_materias_primas or ""
            elif row_type == "subensamblaje_etapa":
                warehouse = doc.almacen_trabajo_en_proceso or ""
            price_list = "Compra estandar" if row_type in ("material", "servicio_etapa") else ""
            prefill["item_defaults"] = [{
                "company": doc.compañia,
                "default_warehouse": warehouse,
                "default_price_list": price_list,
            }]

        if precio and not prefill.get("item_prices"):
            price_row = {"price_list": "Compra estandar", "price_list_rate": precio}
            if supplier:
                price_row["supplier"] = supplier
            prefill["item_prices"] = [price_row]
        if precio and not prefill.get("standard_rate"):
            prefill["standard_rate"] = precio
        # Precio de cada múltiplo de compra (mazo, rollo...) en SU UDM, ligado al
        # proveedor: _precio_para_oc lo toma tal cual al hacer la orden en esa UDM.
        for conv in prefill.get("uom_conversions") or []:
            if conv.get("uom") and flt(conv.get("precio")) > 0:
                fila = {"price_list": "Compra estandar", "price_list_rate": flt(conv["precio"]), "uom": conv["uom"]}
                if supplier:
                    fila["supplier"] = supplier
                prefill.setdefault("item_prices", []).append(fila)

        # Si el artículo se compra en una unidad distinta a la interna (rollos, cajas, etc.),
        # casi nunca la cantidad exacta necesaria cae en un múltiplo entero de esa unidad --
        # se compra de más. Sin tolerancia, ERPNext bloquea la OC/recibo con OverAllowanceError
        # en cuanto se redondea hacia arriba. Se deja un margen razonable por defecto.
        if prefill.get("uom_conversions") and prefill.get("over_delivery_receipt_allowance") is None:
            prefill["over_delivery_receipt_allowance"] = 20
            prefill["over_billing_allowance"] = 20

        item_api.create_item(json.dumps(prefill), ignore_mandatory=True)

    filters = {"parent": costeo, fieldname: texto}
    filters.update(extra_filters)
    frappe.db.set_value(child_doctype, filters, fieldname, item_code)

    frappe.db.commit()
    return {"item_code": item_code}


@frappe.whitelist()
def auto_materializar_subensamblajes(costeo: str) -> dict:
    """Crea automáticamente (sin checklist ni modal) un Item para cada sub-ensamblaje
    de etapa que todavía es solo texto libre. A diferencia de materiales/servicios
    (que sí requieren revisión manual -- proveedor, precio, UDM del proveedor), un
    sub-ensamblaje es un artículo interno de proceso que siempre se maneja igual: se
    produce por subcontratación y se cuenta en piezas -- no vale la pena pedir
    confirmación uno por uno. El texto libre se usa tal cual como item_code."""
    requiere_vista("alta", "flujo_produccion", "preparacion")  # también la llama preparar_produccion  # accesos por vista
    pendientes = get_articulos_pendientes(costeo)["grupos"]
    # Con PIEZAS declaradas cada artículo intermedio lo consume exactamente una
    # operación (la ruta de esa pieza es una cadena), así que el saldo nunca tiene por
    # qué ir negativo y permitirlo solo escondería errores reales de inventario. Sin
    # piezas sigue haciendo falta: ahí un mismo sub-ensamblaje alimenta varias
    # Subcontracting Orders (una por cada etapa que lo consume) contra un solo lote
    # real recibido, y el saldo en libro baja de cero sin que sea un error.
    hay_piezas = bool(
        frappe.db.exists("Costeo Sub Ensamblaje", {"parent": costeo})
    )
    creados = []
    for g in pendientes:
        if g["row_type"] != "subensamblaje_etapa":
            continue
        item_code = g["texto"]
        materializar_articulo(
            costeo=costeo,
            row_type="subensamblaje_etapa",
            texto=item_code,
            item_code=item_code,
            prefill=json.dumps({
                "item_group": g.get("item_group_sugerido") or "Sub-Ensamblajes",
                "stock_uom": "Pieza",
                "is_stock_item": 1,
                "is_sub_contracted_item": 1,
                "allow_negative_stock": 0 if hay_piezas else 1,
            }),
        )
        creados.append(item_code)
    return {"creados": creados}


@frappe.whitelist()
def get_flujo_operaciones(costeo: str) -> dict:
    """Vista del paso "Flujo de Producción": las operaciones ya resueltas y
    agrupadas (ver _resolve_production_operations) por producto, en orden. Es una
    vista de CONFIRMACIÓN -- el orden y el agrupado salen solos de las etapas del
    costeo; lo único editable es el nombre de la pieza que produce cada operación
    intermedia y, si de plano quedó mal, de qué operación recibe.

    Cada operación:
        op_key        id estable
        titulo        nombre corto (servicio, o "N servicios")
        supplier
        servicios     [{item, precio, stage_id, no_agrupar}]  -- cada uno se factura
                      por separado; stage_id/no_agrupar son para el control de
                      "separar este servicio" (ver toggle_no_agrupar)
        recibe_de     [op_key, ...]     -- operaciones upstream, TAL CUAL se
                      capturó (sin reducción transitiva -- ver
                      _resolve_production_operations: un paso puede recibir la
                      pieza completa de varios caminos en paralelo que además se
                      alimentan entre sí, ej. un corte que reparte piezas a bordado
                      y a colocación de cinta, y el paso final recibe de AMBOS más
                      una pieza directa del corte).
        recibe_texto  resumen legible ("Materia prima" / "Corte + Tejido")
        recibe_redundantes  subconjunto de recibe_de que también es alcanzable vía
                      otro de los mismos recibe_de -- informativo, para que la UI
                      pueda avisar ("ya te llega indirecto vía X") sin borrar nada
        produce       item que produce (editable si NO es terminal)
        es_terminal   produce el producto terminado
        editable_nombre / stage_ids   -- para persistir un rename
        candidatos_recibe  [{op_key, titulo}]  -- opciones válidas de upstream

    También regresa, por producto, "materiales": la materia prima de ese producto
    con el op_key de la operación a la que está asignada ("" = automática, se
    atribuye sola al/los paso(s) sin 'recibe de' -- ver crear_boms_spa). Asignar un
    material a una operación es lo único que le da a un paso, además de lo que
    reciba de un paso anterior, su propio insumo directo (ej. botones que le
    llegan al taller de confección aparte de la pieza ya bordada que recibe).

    Y "sub_ensamblajes": [{name, nombre, op_keys, multiplicador}] -- declaración
    opcional de sub-ensamblajes físicos (ver Costeo Sub Ensamblaje) que un mismo
    lote puede entregar en varias tandas SIN registrarlas como Artículo (ver
    parada_registrar_entrega); `op_keys` son las operaciones NO terminales que ese
    sub-ensamblaje toca (la terminal se agrega sola al calcular, ver
    _multiplicador_por_operacion). Se persiste con `guardar_subensamblajes`."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    doc = frappe.get_doc("Costeo", costeo)
    stage_a_op = {}          # stage_id -> op_key (para escribir recibe_de)
    productos_out = []

    # material_id -> stage_id asignado explícitamente (ver tabla_materiales_etapa).
    # Sin fila aquí = "automática": se atribuye sola al/los paso(s) que arrancan de
    # materia prima directa (ver _split_materials_by_stage/crear_boms_spa) -- no
    # hace falta elegir nada a propósito en el caso normal de un solo arranque.
    stage_por_material = {
        r.get("material_id"): r.get("stage_id")
        for r in (doc.get("tabla_materiales_etapa") or []) if r.get("material_id") and r.get("stage_id")
    }

    for producto in doc.costeo_producto:
        # Una variante de talla nace como un CLON exacto del flujo de su
        # producto base (mismos proveedores/servicios/grafo, ver
        # crear_variante_talla) -- llenarlo aparte sería repetir el mismo
        # trabajo. No se le muestra su propia tarjeta; guardar_flujo_operaciones
        # le propaga los cambios que se hagan en la tarjeta de la base (ver
        # clonado_de_stage_id/clonado_de_material_id).
        if producto.get("variante_talla_de"):
            continue
        fi = producto.finished_item
        if not fi:
            continue
        etapas_prod = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == fi]
        if not etapas_prod:
            continue
        from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _op_slug

        ops = _resolve_production_operations(etapas_prod, fi)
        titulo_por_key = {}
        for op in ops:
            svcs = [s["service_item"] for s in op.servicios if s.get("service_item")]
            if not svcs:
                titulo = op.supplier or "Operación"
            elif len(svcs) == 1:
                # nombre bonito del Item si existe, si no el código
                titulo = frappe.db.get_value("Item", svcs[0], "item_name") or svcs[0]
            else:
                # varios servicios: la palabra que comparten ("Bordado", "Confección")
                titulo = _op_slug(op.servicios, op.supplier).capitalize()
            titulo_por_key[op.op_key] = titulo
            for sk in op.member_stage_keys:
                stage_a_op[sk] = op.op_key

        # Con piezas declaradas una operación ya no produce un solo artículo sino un
        # estado por pieza (más un kit si produce varias) -- ver _resolve_piece_states.
        ps_flujo = _piece_states_de(doc, fi, ops)

        ops_out = []
        for op in ops:
            recibe = sorted(op.upstream_keys)
            recibe_texto = "Materia prima" if not recibe else " + ".join(titulo_por_key.get(k, "?") for k in recibe)
            # op_key de los upstream elegidos que TAMBIÉN son alcanzables vía otro
            # de los mismos upstream (ver _resolve_production_operations) -- ya no
            # se quitan solos, solo se señalan para que la tarjeta pueda avisar y la
            # persona decida si de verdad quiere las dos entradas completas (un
            # camino que se une aparte) o si fue una selección de más.
            redundantes = sorted(getattr(op, "upstream_redundantes", None) or [])
            # candidatos: cualquier otra operación que NO sea descendiente de ésta
            def _es_descendiente(cand_key, de_key, visto=None):
                visto = visto or set()
                for o in ops:
                    if o.op_key == cand_key and de_key in o.upstream_keys:
                        return True
                    if o.op_key == cand_key:
                        for u in o.upstream_keys:
                            if u not in visto:
                                visto.add(u)
                                if _es_descendiente(u, de_key, visto):
                                    return True
                return False
            candidatos = [
                {"op_key": o.op_key, "titulo": titulo_por_key[o.op_key]}
                for o in ops
                if o.op_key != op.op_key and not _es_descendiente(o.op_key, op.op_key)
            ]
            ops_out.append({
                "op_key": op.op_key,
                "titulo": titulo_por_key[op.op_key],
                "n_servicios": len([s for s in op.servicios if s.get("service_item")]),
                "supplier": op.supplier,
                "servicios": [
                    {"item": s["service_item"], "precio": flt(s["price"]),
                     "stage_id": s.get("stage_id"), "no_agrupar": bool(s.get("no_agrupar"))}
                    for s in op.servicios if s.get("service_item")
                ],
                "recibe_de": recibe,
                "recibe_texto": recibe_texto,
                "recibe_redundantes": redundantes,
                "produce": op.output_item,
                # Estados de pieza que produce este paso (vacío si el producto no
                # declara piezas: ahí "produce" ya lo dice todo) y su kit, si lleva.
                "produce_piezas": [
                    {"pieza": e.pieza, "item": e.item, "cantidad": flt(e.cantidad)}
                    for e in (ps_flujo.salidas_por_op.get(op.op_key) or [])
                ] if ps_flujo.hay_piezas else [],
                "es_terminal": bool(op.is_terminal),
                # Dónde se unen las piezas en una sola prenda (ver
                # costeo._ops_prenda_armada): el primer paso de la prenda armada o,
                # si no hay ensamble intermedio, el final. Los siguientes la reciben
                # ya armada.
                "arma_prenda": bool(ps_flujo.hay_piezas) and (
                    op.op_key == ps_flujo.ops_armada[0] if ps_flujo.ops_armada else bool(op.is_terminal)),
                "prenda_armada": op.op_key in ps_flujo.ops_armada[1:] or (
                    bool(op.is_terminal) and bool(ps_flujo.ops_armada)),
                "stage_ids": sorted(op.member_stage_keys),
                # Elegido a mano como el paso donde se unen las piezas (ver une_piezas).
                "une_piezas": bool(op.get("une_piezas")),
                "candidatos_recibe": candidatos,
            })
        # Materiales directos: qué materia prima se le manda a cada paso, además de
        # lo que reciba de un paso anterior (ver crear_boms_spa -- una operación
        # puede tener las dos cosas en el mismo BOM). "op_key": "" = automática
        # (arranca sola en el/los paso(s) sin 'recibe de').
        materiales_out = []
        for d in doc.costeo_producto_detalle:
            if d.finished_item != fi or d.concept_type != "Materia Prima" or not d.item:
                continue
            sid = stage_por_material.get(d.material_id)
            materiales_out.append({
                "material_id": d.material_id,
                "item": d.item,
                "op_key": stage_a_op.get(sid, "") if sid else "",
            })

        # Sub-ensamblajes declarados (ver Costeo Sub Ensamblaje /
        # _multiplicador_por_operacion): cada fila trae `stage_ids` (CSV) tal
        # cual se guardó -- se traduce a `op_keys` de la vista ACTUAL (puede
        # haber cambiado el agrupado desde que se declaró) para que la UI
        # marque las casillas correctas; un stage_id que ya no exista se cae
        # solo (no aparece en ningún op_key).
        # stage_ids TAL CUAL: cada stage_id es un SERVICIO, y la matriz se marca por
        # servicio (no por tarjeta). Así, un taller con varios servicios distintos
        # queda dicho sin ambigüedad -- "bordado manga der" es de la manga derecha--
        # y el precio de cada uno va íntegro a su pieza. Agrupar la columna por
        # tarjeta era lo que perdía ese detalle y corrompía las rutas.
        stages_vivos = {e.stage_id for e in doc.tabla_etapas_costeo
                        if e.producto_terminado == fi and e.stage_id}
        sub_ensamblajes_out = []
        for s in doc.tabla_subensamblajes_costeo or []:
            if s.producto_terminado != fi:
                continue
            sids = [x.strip() for x in (s.stage_ids or "").split(",") if x.strip()]
            sub_ensamblajes_out.append({
                "name": s.name,
                "nombre": s.nombre,
                "stage_ids": sorted(sid for sid in sids if sid in stages_vivos),
                "multiplicador": flt(s.multiplicador) or 1,
            })

        productos_out.append({
            "finished_item": fi,
            "qty": flt(producto.qty),
            "image": producto.get("image") or "",
            "operaciones": ops_out,
            "materiales": materiales_out,
            "sub_ensamblajes": sub_ensamblajes_out,
            "avisos": list(ps_flujo.avisos or []),
        })

    return {"productos": productos_out}


@frappe.whitelist()
def guardar_flujo_operaciones(costeo: str, cambios, materiales=None) -> dict:
    """Persiste los (pocos) cambios que permite el paso "Flujo de Producción":
    el ORDEN de los pasos, de qué operación(es) recibe cada uno, y a qué operación
    se le manda cada materia prima. El nombre de la pieza intermedia ya NO se
    edita -- se genera solo. ``cambios`` es una lista de:
        {op_key: "...", orden: 1..N, recibe_op_keys: [op_key,...] | None}

    - orden -> nueva posición (1..N) de la operación; se renumera 'etapa' en sus
                 etapas para que el orden del frontend sea el orden real. Opcional.
    - recibe_op_keys -> se EXPANDE a todas las etapas de esas operaciones upstream y
                 se escribe como 'recibe_de' (CSV) en cada etapa de esta operación
                 -- así las operaciones fusionadas siguen siendo consumidas por
                 completo. None = no tocar; [] = pasa a arrancar de materia prima.

    ``materiales`` (opcional) es una lista de {material_id: "...", op_key: "..."} --
    a qué operación se le manda cada materia prima además de lo que reciba de un
    paso anterior. op_key = "" quita la asignación (vuelve a automática: se
    atribuye sola al/los paso(s) que arrancan de materia prima directa)."""
    requiere_vista("flujo_produccion")  # accesos por vista
    _exigir_flujo_editable(costeo)
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    if isinstance(cambios, str):
        cambios = json.loads(cambios)
    if isinstance(materiales, str):
        materiales = json.loads(materiales) if materiales else None
    doc = frappe.get_doc("Costeo", costeo)
    por_stage = {e.get("stage_id"): e for e in doc.tabla_etapas_costeo if e.get("stage_id")}

    # Una variante de talla no tiene su propia tarjeta en Flujo de Producción
    # (ver get_flujo_operaciones) -- los cambios que aquí se guardan sobre el
    # producto BASE se propagan solos a cada variante, vía la correspondencia
    # que se guardó al clonar (clonado_de_stage_id/clonado_de_material_id,
    # patch v0_2_33). `variante_stage_map[finished_item_variante]` traduce un
    # stage_id de la BASE al stage_id correspondiente de ESA variante (mismo
    # criterio para materiales).
    variantes_por_base = {}
    for p in doc.costeo_producto:
        if p.get("variante_talla_de"):
            variantes_por_base.setdefault(p.variante_talla_de, []).append(p.finished_item)

    variante_stage_map = {}
    for e in doc.tabla_etapas_costeo:
        if e.get("clonado_de_stage_id"):
            variante_stage_map.setdefault(e.producto_terminado, {})[e.clonado_de_stage_id] = e.stage_id

    variante_material_map = {}
    for d in doc.costeo_producto_detalle:
        if d.get("clonado_de_material_id"):
            variante_material_map.setdefault(d.finished_item, {})[d.clonado_de_material_id] = d.material_id

    def _fila_variante_por_stage(finished_item_variante, base_stage_id):
        sid_var = (variante_stage_map.get(finished_item_variante) or {}).get(base_stage_id)
        if not sid_var:
            return None
        return por_stage.get(sid_var)

    def _propagar_a_variantes(e_base, aplicar):
        """`aplicar(fila_variante)` hace el mismo cambio que se le acaba de
        hacer a `e_base`, ya traducido a los ids propios de esa variante."""
        for fi_variante in variantes_por_base.get(e_base.producto_terminado, []):
            fila_var = _fila_variante_por_stage(fi_variante, e_base.stage_id)
            if fila_var:
                aplicar(fila_var, variante_stage_map.get(fi_variante) or {})

    # op_key -> [stage_ids] de esa operación (para expandir 'recibe' y ubicar dónde escribir)
    op_stages = {}
    for producto in doc.costeo_producto:
        if not producto.finished_item:
            continue
        etapas_prod = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == producto.finished_item]
        for op in _resolve_production_operations(etapas_prod, producto.finished_item):
            op_stages[op.op_key] = sorted(op.member_stage_keys)

    tocado = False
    # 'etapa' se renumera: todas las etapas de la operación en posición N toman "N".
    # (El orden REAL lo manda 'recibe_de' vía el orden topológico; esto solo mantiene
    # el número coherente con la vista y sirve de respaldo en modo lineal.)
    ordenados = sorted((c for c in (cambios or []) if c.get("orden")), key=lambda c: c["orden"])
    for pos, c in enumerate(ordenados, start=1):
        for sid in op_stages.get(c.get("op_key"), []):
            e = por_stage.get(sid)
            if e is not None and (e.etapa or "") != str(pos):
                e.etapa = str(pos)
                tocado = True
                _propagar_a_variantes(e, lambda fila_var, _mapa, pos=pos: setattr(fila_var, "etapa", str(pos)))

    for c in cambios or []:
        sids = op_stages.get(c.get("op_key"), [])
        recibe = c.get("recibe_op_keys")
        recibe_expandido = None
        if recibe is not None:
            expand = []
            for k in recibe:
                expand += op_stages.get(k, [k])
            recibe_expandido = ",".join(dict.fromkeys(expand))
        for sid in sids:
            e = por_stage.get(sid)
            if not e:
                continue
            if recibe_expandido is not None and (e.recibe_de or "") != recibe_expandido:
                e.recibe_de = recibe_expandido
                tocado = True
                tokens_base = [t for t in recibe_expandido.split(",") if t]

                def _aplicar_recibe(fila_var, mapa, tokens_base=tokens_base):
                    fila_var.recibe_de = ",".join(mapa.get(t, t) for t in tokens_base)

                _propagar_a_variantes(e, _aplicar_recibe)

    if materiales is not None:
        mat_qty = {d.material_id: flt(d.internal_qty) for d in doc.costeo_producto_detalle if d.material_id}
        existentes = {r.material_id: r for r in doc.tabla_materiales_etapa if r.material_id}
        for m in materiales:
            mid = m.get("material_id")
            if not mid:
                continue
            op_key = m.get("op_key") or None
            # Cualquier etapa miembro de la operación sirve -- _split_materials_by_stage
            # solo necesita que el stage_id caiga dentro de member_stage_keys de esa
            # operación para que crear_boms_spa la incluya en su BOM.
            sids = op_stages.get(op_key, []) if op_key else []
            target_sid = sids[0] if sids else None
            row = existentes.get(mid)
            if not target_sid:
                if row:
                    doc.tabla_materiales_etapa.remove(row)
                    tocado = True
            elif row:
                if row.stage_id != target_sid or flt(row.qty) != mat_qty.get(mid, 0):
                    row.stage_id = target_sid
                    row.qty = mat_qty.get(mid, 0)
                    tocado = True
            else:
                doc.append("tabla_materiales_etapa", {"material_id": mid, "stage_id": target_sid, "qty": mat_qty.get(mid, 0)})
                tocado = True

            # Mismo cambio para el material_id/stage_id equivalente de cada
            # variante del producto dueño de este material.
            finished_item_material = next(
                (d.finished_item for d in doc.costeo_producto_detalle if d.material_id == mid), None,
            )
            for fi_variante in variantes_por_base.get(finished_item_material, []):
                mid_var = (variante_material_map.get(fi_variante) or {}).get(mid)
                if not mid_var:
                    continue
                target_sid_var = None
                if target_sid:
                    target_sid_var = (variante_stage_map.get(fi_variante) or {}).get(target_sid)
                row_var = next((r for r in doc.tabla_materiales_etapa if r.material_id == mid_var), None)
                qty_var = next((flt(d.internal_qty) for d in doc.costeo_producto_detalle if d.material_id == mid_var), 0)
                if not target_sid_var:
                    if row_var:
                        doc.tabla_materiales_etapa.remove(row_var)
                elif row_var:
                    row_var.stage_id = target_sid_var
                    row_var.qty = qty_var
                else:
                    doc.append("tabla_materiales_etapa", {"material_id": mid_var, "stage_id": target_sid_var, "qty": qty_var})

    if tocado:
        doc.flags.ignore_permissions = True
        doc.save()
        frappe.db.commit()
    return {"ok": True, "guardado": tocado}


@frappe.whitelist()
def guardar_subensamblajes(costeo: str, producto: str, filas, union_stage_id=None) -> dict:
    """Persiste la declaración de sub-ensamblajes de UN producto BASE (ver
    Costeo Sub Ensamblaje / get_flujo_operaciones -- "sub_ensamblajes"):
    reemplaza TODAS sus filas por las que manda ``filas``:
        [{nombre: "...", stage_ids: [stage_id, ...], multiplicador: 1}, ...]

    Una fila sin `nombre` se descarta (fila vacía del formulario). `stage_ids`
    son los SERVICIOS que esa pieza toca -- uno por casilla de la matriz. Se
    guardan tal cual: es el mismo grano con el que se decide después qué
    servicio cobra sobre qué pieza (ver _resolve_piece_states). La operación
    terminal no hace falta declararla: una prenda no se termina sin todas sus
    piezas.

    Igual que el resto de "Flujo de Producción": una variante de talla no
    captura esto aparte -- comparte el flujo de su producto BASE, así que
    esta función propaga la misma declaración a cada variante, traduciendo
    los stage_id de la base a los correspondientes de cada variante (vía
    clonado_de_stage_id, ver crear_variante_talla).

    ``union_stage_id``: el servicio del paso donde la persona dijo "Aquí se unen las
    piezas" (Etapas Costeo.une_piezas; vacío = que lo deduzca el sistema, ver
    _ops_prenda_armada). Se marca solo esa etapa del producto -- y la equivalente
    de cada variante --, las demás se desmarcan."""
    _exigir_flujo_editable(costeo)
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    if isinstance(filas, str):
        filas = json.loads(filas) if filas else []
    doc = frappe.get_doc("Costeo", costeo)

    stages_validos = {e.stage_id for e in doc.tabla_etapas_costeo
                      if e.producto_terminado == producto and e.stage_id}

    variantes = [p.finished_item for p in doc.costeo_producto if p.get("variante_talla_de") == producto]
    variante_stage_map = {}
    for e in doc.tabla_etapas_costeo:
        if e.producto_terminado in variantes and e.get("clonado_de_stage_id"):
            variante_stage_map.setdefault(e.producto_terminado, {})[e.clonado_de_stage_id] = e.stage_id

    productos_a_limpiar = {producto, *variantes}
    for row in list(doc.tabla_subensamblajes_costeo or []):
        if row.producto_terminado in productos_a_limpiar:
            doc.tabla_subensamblajes_costeo.remove(row)

    for f in (filas or []):
        nombre = (f.get("nombre") or "").strip()
        if not nombre:
            continue
        sids = [x for x in (f.get("stage_ids") or []) if x in stages_validos]
        sids = list(dict.fromkeys(sids))
        mult = flt(f.get("multiplicador")) or 1
        doc.append("tabla_subensamblajes_costeo", {
            "producto_terminado": producto, "nombre": nombre,
            "stage_ids": ",".join(sids), "multiplicador": mult,
        })
        for fi_variante in variantes:
            mapa = variante_stage_map.get(fi_variante) or {}
            sids_var = list(dict.fromkeys(mapa[s] for s in sids if s in mapa))
            if not sids_var:
                continue
            doc.append("tabla_subensamblajes_costeo", {
                "producto_terminado": fi_variante, "nombre": nombre,
                "stage_ids": ",".join(sids_var), "multiplicador": mult,
            })

    if frappe.get_meta("Etapas Costeo").has_field("une_piezas"):
        union = union_stage_id if union_stage_id in stages_validos else None
        unions = {union} if union else set()
        for fi_variante in variantes:
            mapa = variante_stage_map.get(fi_variante) or {}
            if union and union in mapa:
                unions.add(mapa[union])
        for e in doc.tabla_etapas_costeo:
            if e.producto_terminado in productos_a_limpiar:
                e.une_piezas = 1 if e.stage_id in unions else 0

    doc.flags.ignore_permissions = True
    doc.save()
    frappe.db.commit()
    return {"ok": True}


@frappe.whitelist()
def toggle_no_agrupar(costeo: str, stage_id: str, no_agrupar) -> dict:
    """Marca/desmarca 'no_agrupar' (ver doctype Etapas Costeo) en UNA etapa
    específica, identificada por su stage_id -- y regresa el flujo ya recalculado
    para que el SPA solo tenga que reemplazar lo que tenía en pantalla.

    Por default, dos servicios del mismo proveedor que reciben exactamente del
    mismo origen se fusionan solos en un único bloque (ver
    _resolve_production_operations, "paralelas: mismo proveedor + mismo origen").
    Esto le da a la persona una salida directa desde Flujo de Producción para
    decidir, caso por caso, que UN servicio en particular no se fusione con sus
    hermanos -- por ejemplo, si al planear el costeo no se sabía todavía que ese
    servicio en la práctica se entrega por separado. Los demás servicios del
    mismo proveedor, si siguen sin marcar, se acomodan solos entre ellos como
    siempre -- esto no apaga la fusión automática en general, solo saca a este
    servicio de ella."""
    _exigir_flujo_editable(costeo)
    if not frappe.db.exists("Etapas Costeo", {"parent": costeo, "stage_id": stage_id}):
        frappe.throw(_("No se encontró esa etapa en el costeo."))
    valor = 1 if cint(no_agrupar) else 0
    stage_ids = [stage_id]
    # Propaga el mismo cambio a la etapa equivalente de cada variante de
    # talla clonada de esa misma etapa (ver clonado_de_stage_id) -- una
    # variante no tiene tarjeta propia en Flujo de Producción, así que este
    # stage_id siempre viene de un producto base.
    stage_ids += frappe.get_all(
        "Etapas Costeo", filters={"parent": costeo, "clonado_de_stage_id": stage_id}, pluck="stage_id",
    )
    frappe.db.set_value(
        "Etapas Costeo", {"parent": costeo, "stage_id": ["in", stage_ids]},
        "no_agrupar", valor, update_modified=False,
    )
    frappe.db.commit()
    return get_flujo_operaciones(costeo)


@frappe.whitelist()
def set_tipo_formato_cotizacion(name: str, custom_tipo_formato: str) -> dict:
    """Cambia solo la vista de impresión (Normal/Volumen) de una cotización en
    borrador, sin tocar el resto de sus campos -- para refrescar la vista previa
    al instante sin exigir guardar primero el resto de los cambios pendientes."""
    requiere_vista("cotizar")  # accesos por vista
    if frappe.db.get_value("Quotation", name, "docstatus") != 0:
        frappe.throw(_("La cotización ya está validada; no se puede editar."))
    if frappe.db.has_column("Quotation", "custom_tipo_formato"):
        frappe.db.set_value("Quotation", name, "custom_tipo_formato", custom_tipo_formato or "Normal")
        frappe.db.commit()
    return {"name": name}


def _vistas_de_documento(doctype, name=None):
    """Vistas que autorizan a escribir/validar ESE documento -- basta con tener una en
    "editar" (ver roles.requiere_vista). Tupla vacía = no se restringe por vista.

    Esto se SUMA a la doble validación Revisor/Aprobador, no la reemplaza."""
    if doctype == "Purchase Order":
        # La OC de maquila se crea y valida al preparar producción, pero también la
        # toca quien lleva los talleres; la de materia prima es de quien compra.
        sub = frappe.db.get_value("Purchase Order", name, "is_subcontracted") if name else None
        return ("preparacion", "talleres") if sub else ("materia",)
    if doctype in ("Delivery Note", "Sales Invoice") and name:
        # Remisión / factura de venta INTERNA entre compañías (compra con otra razón
        # social): es de quien compra / recibe y de Facturas, no de Entrega/Facturar.
        from costeo_yelke.api.compra_intercompania import es_documento_interno

        if es_documento_interno(doctype, name):
            return ("materia", "envios") if doctype == "Delivery Note" else ("facturas",)
    if doctype == "Stock Entry":
        # Solo el envío de material a un taller es de Producción. Cualquier otro
        # movimiento de almacén sigue sin gating por vista, como hasta ahora.
        propo = frappe.db.get_value("Stock Entry", name, "purpose") if name else None
        return ("talleres", "envios") if propo == "Send to Subcontractor" else ()
    return {
        # Etapas fuera de Producción (accesos por vista, fase 4 del plan).
        "Costeo": ("costear",),
        "Quotation": ("cotizar",),
        "Sales Order": ("vender",),
        "Delivery Note": ("entrega",),
        "Sales Invoice": ("facturar",),
        "Production Plan": ("preparacion",),
        "Material Request": ("preparacion",),
        "Request for Quotation": ("materia",),
        "Supplier Quotation": ("materia",),
        "Purchase Receipt": ("materia", "envios"),
        "Subcontracting Order": ("talleres",),
        "Subcontracting Receipt": ("talleres", "envios"),
        "Purchase Invoice": ("facturas",),
    }.get(doctype, ())


# Únicos tipos de documento que validar_documento/cancelar_documento aceptan: los
# del flujo del costeo que la app valida o cancela por esas dos puertas. Sin esta
# lista, como ambas omiten los permisos del documento, cualquier usuario podía
# validar o cancelar cualquier cosa por la API (una póliza, un pago, un usuario...).
DOCTYPES_FLUJO_COSTEO = frozenset({
    "Costeo", "Quotation", "Sales Order", "Delivery Note", "Sales Invoice",
    "Production Plan", "Material Request", "Request for Quotation", "Supplier Quotation",
    "Purchase Order", "Purchase Receipt", "Purchase Invoice",
    "Subcontracting Order", "Subcontracting Receipt", "Stock Entry",
})


def _exigir_doctype_del_flujo(doctype):
    if doctype not in DOCTYPES_FLUJO_COSTEO:
        frappe.throw(
            _("{0} no es un documento del flujo del costeo; valídalo o cancélalo desde ERPNext.").format(_(doctype)),
            frappe.PermissionError,
        )


@frappe.whitelist()
def validar_documento(doctype: str, name: str) -> dict:
    """Valida (submit) un documento en borrador.

    - Costeo (esquema Simple: Enviar -> Aprobador): exige el rol 'Aprobador de
      Documentos Yelke' (o System Manager).
    - Purchase Order (esquema Doble: Enviar -> Revisor -> Aprobador -- aplica
      igual a materia prima y a subcontratada, ambas son este mismo doctype):
      exige el mismo rol de Aprobador Y que ya se haya marcado la revisión
      intermedia (ver marcar_revisado_documento).
    - Los demás doctypes que también pasan por aquí (Production Plan, Sales
      Invoice, Purchase Receipt, etc.) siguen con la validación normal, sin
      gating por rol."""
    _exigir_doctype_del_flujo(doctype)
    requiere_vista(*_vistas_de_documento(doctype, name))
    if doctype == "Costeo" and not puede_aprobar_documentos():
        frappe.throw(
            _("No tienes permiso para validar este Costeo -- se requiere el rol 'Aprobador de Documentos Yelke'."),
            frappe.PermissionError,
        )
    if doctype == "Purchase Order":
        if not puede_aprobar_documentos():
            frappe.throw(
                _("No tienes permiso para validar esta Orden de Compra -- se requiere el rol 'Aprobador de Documentos Yelke'."),
                frappe.PermissionError,
            )
        if not frappe.db.get_value("Purchase Order", name, "revisado_yelke"):
            frappe.throw(
                _("Esta Orden de Compra necesita revisión antes de poder validarse -- pide a alguien con el rol 'Revisor de Documentos Yelke' que la revise primero.")
            )
    doc = frappe.get_doc(doctype, name)
    doc.flags.ignore_permissions = True
    doc.submit()
    if doctype == "Sales Order" and frappe.db.has_column("Sales Order", "oc_cliente_archivo"):
        # La orden de compra del CLIENTE es el respaldo del pedido: sin ella no se
        # valida la OV. El candado va aquí y no como `reqd` del campo porque la OV
        # nace en BORRADOR y un archivo solo se puede adjuntar a un documento que ya
        # existe -- con `reqd` no se podría ni crear el borrador.
        if not (frappe.db.get_value("Sales Order", name, "oc_cliente_archivo") or "").strip():
            frappe.throw(_(
                "Falta adjuntar la orden de compra del cliente. Súbela en el campo "
                "'OC del Cliente' de la orden de venta antes de validarla."
            ))

    if doctype == "Sales Invoice" and frappe.db.has_column("Sales Invoice", "overhead_journal_entry"):
        _contabilizar_overhead_factura(doc)

    variantes_sincronizadas = []
    if doctype in ("Quotation", "Sales Order") and doc.get("costeo"):
        # Al Validar es cuando la cantidad de cada variante de talla deja de
        # ser un borrador y se refleja en el Costeo -- ver
        # sincronizar_qty_variantes_a_costeo. Cubre este endpoint compartido
        # (usado por el panel de Cotización/OV embebido en CosteoDetailPage)
        # además de submit_quotation/submit_sales_order (las pantallas
        # independientes de Cotización/Orden de Venta).
        variantes_sincronizadas = sincronizar_qty_variantes_a_costeo(doc)

    return {"name": doc.name, "docstatus": doc.docstatus, "variantes_sincronizadas": variantes_sincronizadas}


@frappe.whitelist()
def marcar_revisado_documento(doctype: str, name: str) -> dict:
    """Marca la verificación intermedia del esquema Doble (hoy solo Purchase
    Order -- materia prima y subcontratada) -- paso previo obligatorio a
    validar_documento para los doctypes que lo requieren."""
    requiere_vista(*_vistas_de_documento(doctype, name))
    return _marcar_revisado(doctype, name)


def _marcar_revisado(doctype, name):
    """La revisión en sí, sin pedir la vista de Producción: el motor de aprobaciones
    (api/aprobaciones.marcar_revisado) la llama así porque revisar es facultad del rol
    de revisor, no de quien opera la vista."""
    if not frappe.get_meta(doctype).has_field("revisado_yelke"):
        frappe.throw(_("Este tipo de documento no usa doble validación."))
    if not puede_revisar_documentos():
        frappe.throw(
            _("No tienes permiso para revisar este documento -- se requiere el rol 'Revisor de Documentos Yelke'."),
            frappe.PermissionError,
        )
    docstatus = frappe.db.get_value(doctype, name, "docstatus")
    if docstatus != 0:
        frappe.throw(_("El documento ya está validado o cancelado; no se puede revisar."))
    frappe.db.set_value(doctype, name, {
        "revisado_yelke": 1,
        "revisado_por_yelke": frappe.session.user,
        "revisado_en_yelke": frappe.utils.now(),
    }, update_modified=False)
    from costeo_yelke.api.aprobaciones import al_revisar

    al_revisar(doctype, name)
    return {"ok": True, "revisado_por_yelke": frappe.session.user}


@frappe.whitelist()
def puede_validar_costeo():
    """Si el usuario actual puede validar un Costeo (rol 'Aprobador de Documentos
    Yelke' o System Manager) -- el SPA lo usa para deshabilitar el botón 'Validar'
    con una explicación en vez de dejar que truene al hacer clic."""
    return {"puede": puede_aprobar_documentos()}


@frappe.whitelist()
def get_permisos_validacion_yelke():
    """Roles del usuario actual frente al motor de validación (Simple y Doble) --
    para que el SPA deshabilite/explique los botones de Revisar/Validar antes de
    que el backend los rechace.

    ``vistas``: claves de las vistas de Producción que puede abrir (ver
    roles.vistas_produccion). El menú de Producción solo muestra esas; el backend
    sigue siendo la autoridad."""
    from costeo_yelke.roles import accesos, mapa_vistas

    return {
        "puede_revisar": puede_revisar_documentos(),
        "puede_aprobar": puede_aprobar_documentos(),
        "vistas": vistas_produccion(),
        # Accesos por vista ({clave: "editar" | "ver"}) y el catálogo que la pantalla
        # necesita (paso y rutas de cada vista), ver roles.VISTAS.
        "accesos": accesos(),
        "mapa_vistas": mapa_vistas(),
    }


def _contabilizar_overhead_factura(si_doc):
    """Al validar la factura de venta, registra el overhead absorbido como póliza
    contable (ver _crear_poliza_overhead_venta) -- una sola vez por factura. Una factura
    corregida (amend) trae copiada la póliza de la cancelada, que ya se canceló con
    ella (contabilidad.al_cancelar_factura_venta): esa no cuenta."""
    previa = si_doc.get("overhead_journal_entry")
    if previa and frappe.db.get_value("Journal Entry", previa, "docstatus") == 1:
        return
    so_name = next((it.sales_order for it in si_doc.items if it.get("sales_order")), None)
    costeo = frappe.db.get_value("Sales Order", so_name, "costeo") if so_name else None
    if not costeo:
        return
    je_name = _crear_poliza_overhead_venta(si_doc, costeo)
    if je_name:
        frappe.db.set_value("Sales Invoice", si_doc.name, "overhead_journal_entry", je_name)


@frappe.whitelist()
def get_default_print_format(doctype: str, name: str = None) -> dict:
    """Formato de impresión que le toca a ESE documento.

    Para casi todo es el predeterminado del doctype. La excepción es la Orden de
    Compra, donde el formato depende del documento y no del tipo: una OC de
    SUBCONTRATACIÓN lleva dentro un renglón por pieza (frente, espalda, puños...)
    y casi todos en $0, porque el precio del servicio viaja completo en una sola
    pieza. Impresa tal cual es ilegible para el taller, así que usa "Orden de
    Maquila", que reagrupa por servicio y cobra por prenda. Una OC normal usa
    "Orden de Compra Yelke".

    `name` es opcional: sin él no se puede distinguir y se devuelve el formato de
    compra normal, que es el caso mayoritario.
    """
    if doctype == "Purchase Order":
        sub = frappe.db.get_value("Purchase Order", name, "is_subcontracted") if name else 0
        deseado = "Orden de Maquila" if sub else "Orden de Compra Yelke"
        # Si el formato no está instalado (sitio viejo, app a medio migrar) se cae
        # al predeterminado del doctype en vez de romper la vista previa.
        if frappe.db.exists("Print Format", deseado):
            return {"format": deseado}

    fmt = frappe.get_meta(doctype).default_print_format
    return {"format": fmt or "Standard"}


def _marcar_costeo_cancelado_si_aplica(quotation_doc):
    """Al cancelar de verdad una cotización (docstatus 1 -> 2), el proyecto se da por
    terminado -- refleja esto en costeo_status sin tocar el docstatus del Costeo (sigue
    validado; "Editar Costeo" es lo que después lo revive vía crear_revision_costeo, que
    ya deja costeo_status='Borrador'). No aplica si el Costeo ya no está vivo (docstatus
    != 1) -- por ejemplo si ya se reemplazó por una revisión."""
    costeo = quotation_doc.get("costeo")
    if not costeo:
        return
    if frappe.db.get_value("Costeo", costeo, "docstatus") == 1:
        frappe.db.set_value("Costeo", costeo, "costeo_status", "Cancelado", update_modified=False)


@frappe.whitelist()
def cancelar_documento(doctype: str, name: str) -> dict:
    """Cancela un documento validado (docstatus 1 -> 2). Paso previo para poder eliminarlo.
    Mismas reglas de entrada que validar_documento: solo documentos del flujo y, si son
    de Producción, la vista correspondiente."""
    _exigir_doctype_del_flujo(doctype)
    requiere_vista(*_vistas_de_documento(doctype, name))
    doc = frappe.get_doc(doctype, name)
    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        doc.cancel()
        if doctype == "Quotation":
            _marcar_costeo_cancelado_si_aplica(doc)
    return {"name": doc.name, "docstatus": doc.docstatus}


def _quien_rehace_ov(doc):
    """La última persona que hizo o editó la OV sin ser quien la cancela: a ella le
    toca rehacerla. Si solo la tocó quien cancela, nadie (no hay a quién avisar)."""
    yo = frappe.session.user
    for v in frappe.get_all("Version", filters={"ref_doctype": "Sales Order", "docname": doc.name},
                            fields=["owner"], order_by="creation desc"):
        if v.owner not in (yo, "Administrator", "Guest"):
            return v.owner
    for u in (doc.get("enviado_aprobacion_por"), doc.modified_by, doc.owner):
        if u and u not in (yo, "Administrator", "Guest"):
            return u
    return None


# Lo que ya salió de una OV y la amarra: mientras exista vivo, la OV no se cancela.
_DEPENDIENTES_OV = (
    ("Delivery Note", "Delivery Note Item", "against_sales_order", _("Remisiones")),
    ("Sales Invoice", "Sales Invoice Item", "sales_order", _("Facturas")),
    ("Material Request", "Material Request Item", "sales_order", _("Solicitudes de material")),
    ("Purchase Order", "Purchase Order Item", "sales_order", _("Órdenes de compra")),
    ("Production Plan", "Production Plan Sales Order", "sales_order", _("Planes de producción")),
)


@frappe.whitelist()
def cancelar_orden_venta(name: str, motivo: str) -> dict:
    """Cancela una Orden de Venta validada con su motivo. Solo quien valida documentos
    (puede_aprobar_documentos). La OV no se borra: se queda en el costeo como historial,
    con el motivo (campo motivo_cancelacion) y un comentario de quién y por qué.

    No procede mientras algo que salió de ella siga vivo (remisión, factura, compras,
    producción): eso se cancela primero. Si era la única OV viva del costeo, el costeo
    regresa a "Cotizado" para poder generar otra."""
    requiere_vista("vender")  # accesos por vista
    if not puede_aprobar_documentos():
        frappe.throw(_("Solo quien valida documentos puede cancelar una orden de venta."), frappe.PermissionError)
    motivo = (motivo or "").strip()
    if len(motivo) < 5:
        frappe.throw(_("Escribe el motivo de la cancelación."))
    doc = frappe.get_doc("Sales Order", name)
    if doc.docstatus != 1:
        frappe.throw(_("Solo se puede cancelar una orden de venta validada."))

    vivos = []
    for padre, hijo, campo, etiqueta in _DEPENDIENTES_OV:
        if not frappe.db.has_column(hijo, campo):
            continue
        nombres = frappe.db.sql_list(f"""
            select distinct p.name from `tab{hijo}` h join `tab{padre}` p on p.name = h.parent
            where h.`{campo}` = %s and p.docstatus = 1""", name)
        if nombres:
            vivos.append(f"{etiqueta}: {', '.join(nombres)}")
    if vivos:
        frappe.throw(_("Antes de cancelar la orden de venta hay que cancelar lo que salió de ella:") + "<br>" + "<br>".join(vivos),
                     title=_("La orden de venta tiene documentos vivos"))

    # Quién la retoma: se calcula ANTES de cancelar (la cancelación también queda en el historial).
    rehacer_por = _quien_rehace_ov(doc)
    doc.flags.ignore_permissions = True
    doc.cancel()
    if frappe.db.has_column("Sales Order", "motivo_cancelacion"):
        doc.db_set("motivo_cancelacion", motivo, update_modified=False)
    if rehacer_por and frappe.db.has_column("Sales Order", "rehacer_por"):
        doc.db_set("rehacer_por", rehacer_por, update_modified=False)
    doc.add_comment("Comment", _("Orden de venta cancelada. Motivo: {0}").format(frappe.utils.escape_html(motivo)))
    if rehacer_por:
        from costeo_yelke.api.aprobaciones import _avisar, ruta_ov_cancelada

        quien = frappe.utils.get_fullname(frappe.session.user)
        _avisar([rehacer_por], _("{0} canceló la orden de venta {1}: rehazla con la corrección").format(quien, doc.name),
                "Sales Order", doc.name, mensaje=motivo, ruta=ruta_ov_cancelada(doc.name),
                boton=_("Abrir el costeo"))

    costeo = doc.get("costeo")
    if costeo and not frappe.db.exists("Sales Order", {"costeo": costeo, "docstatus": ["<", 2]}):
        if frappe.db.get_value("Costeo", costeo, "costeo_status") == "Orden de Venta":
            frappe.db.set_value("Costeo", costeo, "costeo_status", "Cotizado", update_modified=False)
    frappe.db.commit()
    return {"name": doc.name, "docstatus": doc.docstatus, "motivo_cancelacion": motivo}


@frappe.whitelist()
def crear_revision_costeo(costeo: str, motivo: str = None) -> dict:
    """Crea una nueva revisión (borrador) de un Costeo ya validado o cancelado, enlazada
    a través de amended_from -- el original queda intacto como historial, igual que el
    amend nativo de Frappe. Necesario porque un Costeo validado (docstatus=1) queda
    bloqueado para edición directa; esta es la vía para ajustarlo tras un rechazo."""
    requiere_vista("costear")  # accesos por vista
    doc = frappe.get_doc("Costeo", costeo)
    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        # Quotation/Sales Order que ya se generaron desde este costeo deben SEGUIR
        # apuntando a él aunque quede cancelado -- así el historial de trazabilidad
        # (quién generó qué) no se pierde. Sin esto, Frappe bloquea el cancel con
        # LinkExistsError en cuanto existe una cotización u orden de venta enlazada.
        doc.ignore_linked_doctypes = ["Quotation", "Sales Order"]
        doc.cancel()
    elif doc.docstatus != 2:
        frappe.throw(_("Solo se puede crear una revisión de un costeo validado o cancelado."))

    nuevo = frappe.copy_doc(doc)
    nuevo.amended_from = doc.name
    nuevo.docstatus = 0
    nuevo.costeo_status = "Borrador"
    nuevo.motivo_revision = motivo or None
    nuevo.flags.ignore_permissions = True
    nuevo.insert()
    frappe.db.commit()
    return {"name": nuevo.name}


@frappe.whitelist()
def reabrir_costeo(costeo: str, motivo: str = None) -> dict:
    """Regresa a borrador el MISMO costeo para corregirlo tras un rechazo de la
    cotización -- en lugar de crear_revision_costeo, que dejaba el costeo original
    cancelado ("reemplazado por una revisión") como basura en la lista. Las
    cotizaciones rechazadas siguen ligadas a este costeo y quedan como su historial.

    Solo procede mientras el costeo no haya pasado a venta: sin órdenes de venta
    vivas ni cotizaciones vigentes (validadas y no rechazadas, o en borrador)."""
    requiere_vista("costear")  # accesos por vista
    doc = frappe.get_doc("Costeo", costeo)
    if not doc.has_permission("write"):
        frappe.throw(_("No tienes permiso para editar este costeo."), frappe.PermissionError)
    if doc.docstatus == 0:
        return {"name": doc.name, "docstatus": 0}
    if doc.docstatus == 2 and frappe.db.exists("Costeo", {"amended_from": costeo}):
        frappe.throw(_("Este costeo ya fue reemplazado por una revisión; edita la revisión."))

    if frappe.db.has_column("Sales Order", "costeo") and frappe.db.exists(
        "Sales Order", {"costeo": costeo, "docstatus": ["<", 2]}
    ):
        frappe.throw(_("El costeo ya tiene una orden de venta; ya no se puede reabrir."))
    for q in frappe.get_all("Quotation", filters={"costeo": costeo, "docstatus": ["<", 2]},
                            fields=["name", "docstatus", "status"]):
        if q.docstatus == 0:
            frappe.throw(_("La cotización {0} sigue en borrador: elimínala antes de editar el costeo.").format(q.name))
        if q.status != "Lost":
            frappe.throw(_("La cotización {0} sigue vigente: márcala como rechazada antes de editar el costeo.").format(q.name))

    meta = frappe.get_meta("Costeo")
    # Mismo efecto que un "deshacer validación": el documento y todas sus tablas hijas
    # vuelven a docstatus 0. Al validarlo otra vez pasa de nuevo por aprobación.
    for df in meta.get_table_fields():
        frappe.db.sql(f"update `tab{df.options}` set docstatus = 0 where parent = %s and parenttype = 'Costeo'", costeo)
    from costeo_yelke.api.aprobaciones import _CAMPOS_APROBACION, BORRADOR

    valores = {"docstatus": 0, "costeo_status": "Borrador"}
    for campo in _CAMPOS_APROBACION:
        df = meta.get_field(campo)
        if df:
            valores[campo] = BORRADOR if campo == "estado_aprobacion_yelke" else (0 if df.fieldtype == "Check" else None)
    frappe.db.set_value("Costeo", costeo, valores)
    doc.add_comment("Comment", _("Costeo reabierto para editar tras el rechazo de la cotización.")
                    + (f" {_('Motivo')}: {frappe.utils.escape_html(motivo.strip())}" if (motivo or "").strip() else ""))
    frappe.db.commit()
    return {"name": doc.name, "docstatus": 0}


@frappe.whitelist()
def get_revisiones_costeo(costeo: str) -> dict:
    """Devuelve la cadena de revisiones de un Costeo: la anterior (si esto es una
    revisión) y la siguiente (si ya se creó una revisión posterior de este)."""
    doc = frappe.db.get_value("Costeo", costeo, ["amended_from", "motivo_revision"], as_dict=True)
    siguiente = frappe.db.get_value("Costeo", {"amended_from": costeo}, "name")
    return {
        "anterior": doc.amended_from if doc else None,
        "motivo_revision": doc.motivo_revision if doc else None,
        "siguiente": siguiente,
    }


@frappe.whitelist()
def asignar_documento(doctype: str, name: str, assign_to: str, description: str = None) -> dict:
    """Asigna un documento a uno o más usuarios (ToDo), como en ERPNext."""
    from frappe.desk.form.assign_to import add

    users = [u.strip() for u in (assign_to or "").replace(";", ",").split(",") if u.strip()]
    if not users:
        frappe.throw(_("Indica al menos un usuario."))

    # El aviso de ERPNext ("assigned a new task", en inglés y con su correo genérico) se
    # omite mientras se asigna: el aviso sale abajo, en la campana y con el diseño de Yelke.
    from frappe.desk.form import assign_to

    nativo = assign_to.notify_assignment
    assign_to.notify_assignment = lambda *a, **k: None
    try:
        add({
            "assign_to": users,
            "doctype": doctype,
            "name": name,
            "description": description or f"{doctype} {name}",
        })
    finally:
        assign_to.notify_assignment = nativo
    from costeo_yelke.api.aprobaciones import _avisar, _describir, _ruta_doc

    _avisar(users, _("{0} te asignó {1}").format(frappe.utils.get_fullname(), _describir(frappe.get_doc(doctype, name))),
            doctype, name, mensaje=description or "", ruta=_ruta_doc(doctype, name))
    return {"ok": True, "assigned_to": users}


def validar_oc_cliente_adjunta(doc, method=None):
    """before_submit de Sales Order: sin la orden de compra del CLIENTE adjunta no se
    valida la orden de venta.

    Va como hook del DOCTYPE y no solo en validar_documento para que tampoco se pueda
    saltar desde el escritorio de ERPNext: validar_documento es la puerta de la app y
    ahí el aviso sale antes y mejor redactado, pero el candado de verdad es éste.

    Si el Custom Field todavía no existe (sitio sin el patch v0_2_56) no bloquea nada
    -- la regla aparece cuando el campo aparece, sin romper sitios a medio migrar.
    """
    if not frappe.db.has_column("Sales Order", "oc_cliente_archivo"):
        return
    if not (doc.get("oc_cliente_archivo") or "").strip():
        frappe.throw(_(
            "Falta adjuntar la orden de compra del cliente en la orden de venta "
            "(campo 'OC del Cliente'). Sin ella no se puede validar."
        ), title=_("Falta la OC del cliente"))


@frappe.whitelist()
def get_cotizacion_defaults(company: str = None) -> dict:
    """Opciones para los campos manuales de la cotización/orden de venta.

    Incluye `oc_cliente_archivo_disponible`: si el sitio todavía no corrió el patch
    v0_2_56 el campo no existe, y la pantalla debe seguir mostrando el número de OC
    de siempre en vez de un adjunto que no se podría guardar."""
    payment_terms = frappe.get_all("Payment Terms Template", fields=["name"], order_by="name asc")
    # De venta y de compra (el costeo arma ambos), con de quién es exclusivo cada uno.
    terms = terminos_yelke.opciones()
    users = frappe.get_all(
        "User",
        filters={"enabled": 1, "user_type": "System User"},
        fields=["name", "full_name"],
        order_by="full_name asc",
        limit=50,
    )
    price_lists = frappe.get_all(
        "Price List", fields=["name", "currency"], filters={"selling": 1, "enabled": 1}, order_by="name asc"
    )
    currencies = frappe.get_all("Currency", fields=["name"], filters={"enabled": 1}, order_by="name asc", limit=50)
    tax_filters = {}
    if company:
        tax_filters["company"] = company
    tax_templates = frappe.get_all(
        "Sales Taxes and Charges Template", fields=["name"], filters=tax_filters, order_by="name asc"
    )
    return {
        "payment_terms_templates": payment_terms, "terms": terms, "users": users,
        "price_lists": price_lists, "currencies": currencies, "tax_templates": tax_templates,
        "oc_cliente_archivo_disponible": bool(
            frappe.db.has_column("Sales Order", "oc_cliente_archivo")),
    }


@frappe.whitelist()
def crear_orden_venta(
    costeo: str, delivery_date=None, payment_terms_template=None, tc_name=None,
    po_no=None, currency=None, selling_price_list=None, taxes_and_charges=None,
    contact_email=None, contact_mobile=None, oc_cliente_archivo=None,
) -> dict:
    """Crea una Sales Order en BORRADOR desde el Costeo con los datos manuales."""
    requiere_vista("vender")  # accesos por vista
    doc = frappe.get_doc("Costeo", costeo)

    deliv = delivery_date or nowdate()

    so = frappe.new_doc("Sales Order")
    so.customer = doc.cliente
    so.company = doc.compañia
    so.delivery_date = deliv
    if payment_terms_template:
        so.payment_terms_template = payment_terms_template
    if tc_name:
        so.tc_name = tc_name
        so.terms = resolver_terminos(tc_name)
    if po_no:
        so.po_no = po_no
    # El archivo de la OC del cliente: se sube antes (adjunto al Costeo, que ya
    # existe) y aquí solo se copia la ruta a la OV.
    if oc_cliente_archivo and frappe.db.has_column("Sales Order", "oc_cliente_archivo"):
        so.oc_cliente_archivo = oc_cliente_archivo
    if currency:
        so.currency = currency
    if selling_price_list:
        so.selling_price_list = selling_price_list
    if contact_email:
        so.contact_email = contact_email
    if contact_mobile:
        so.contact_mobile = contact_mobile

    if frappe.db.has_column("Sales Order", "costeo"):
        so.costeo = costeo

    _aplicar_impuestos_venta(so, taxes_and_charges or _get_sales_tax_template(doc.compañia))

    for p in doc.costeo_producto:
        for item in _venta_items_para_producto(doc, p, extra_fields={"delivery_date": deliv}):
            so.append("items", item)

    _ligar_orden_venta_a_cotizacion(so, costeo)

    so.flags.ignore_permissions = True
    so.insert()  # queda en borrador (docstatus 0)

    frappe.db.set_value("Costeo", costeo, "costeo_status", "Orden de Venta")

    return {"name": so.name, "docstatus": so.docstatus}


def _ligar_orden_venta_a_cotizacion(so, costeo):
    """Liga cada renglón de la OV con el de la cotización validada del costeo
    (prevdoc_docname / quotation_item, los mismos campos que llena el mapeo nativo
    Cotización -> OV). Sin esto la cotización se quedaba "Abierta" para siempre aunque
    ya se hubiera vendido. Empareja por (artículo, precio, descripción) y, si no hay
    coincidencia exacta, por orden dentro del mismo artículo -- ambas salen de
    _venta_items_para_producto, así que normalmente coinciden 1 a 1."""
    if not frappe.db.has_column("Quotation", "costeo"):
        return
    # La rechazada (Lost) se queda en el historial del costeo: nunca es la que se vende.
    quot = frappe.db.get_value("Quotation", {"costeo": costeo, "docstatus": 1, "status": ["!=", "Lost"]}, "name", order_by="creation desc")
    if not quot:
        return
    libres = frappe.get_all(
        "Quotation Item", filters={"parent": quot},
        fields=["name", "item_code", "rate", "description"], order_by="idx asc",
    )
    for it in so.items:
        match = next((q for q in libres if q.item_code == it.item_code
                      and abs(flt(q.rate) - flt(it.rate)) < 0.005
                      and (q.description or "") == (it.get("description") or "")), None)
        if not match:
            match = next((q for q in libres if q.item_code == it.item_code), None)
        if match:
            it.prevdoc_docname = quot
            it.quotation_item = match.name
            libres.remove(match)


@frappe.whitelist()
def actualizar_orden_venta(
    name: str, delivery_date=None, payment_terms_template=None, tc_name=None,
    po_no=None, currency=None, selling_price_list=None, taxes_and_charges=None,
    contact_email=None, contact_mobile=None,
) -> dict:
    """Actualiza los datos manuales de una orden de venta en borrador."""
    requiere_vista("vender")  # accesos por vista
    doc = frappe.get_doc("Sales Order", name)
    if doc.docstatus != 0:
        frappe.throw(_("La orden de venta ya está validada; no se puede editar."))
    if delivery_date:
        doc.delivery_date = delivery_date
        for it in doc.items:
            it.delivery_date = delivery_date
    _poner_plantilla_pago(doc, payment_terms_template)
    doc.tc_name = tc_name or None
    doc.terms = resolver_terminos(tc_name)
    doc.po_no = po_no or None
    doc.currency = currency or doc.currency
    doc.selling_price_list = selling_price_list or doc.selling_price_list
    _aplicar_impuestos_venta(doc, taxes_and_charges or None)
    doc.contact_email = contact_email or None
    doc.contact_mobile = contact_mobile or None
    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


@frappe.whitelist()
def produccion_completa(costeo: str, sales_order: str = None) -> dict:
    """True si TODAS las OC de subcontratación del costeo (o de la OV activa, si se
    manda ``sales_order``) están 100% cubiertas por Subcontracting Order(es) validadas
    -- puede haber VARIAS por OC (una por lote, producción escalonada) -- y CADA una de
    esas SCO ya tiene su Subcontracting Receipt validado (producto terminado recibido).
    Desbloquea la facturación solo al terminar TODOS los lotes, no solo el primero.

    ``sales_order``, si se manda, filtra a solo las OC de maquila etiquetadas con esa
    OV (ver plan_crear_subcontratacion) -- así "Ir a facturar" para una OV específica no
    espera a que termine la producción de OTRA OV del mismo costeo.

    Además de `total`/`recibidas` (a nivel de OC, para compatibilidad), devuelve
    `lotes_total`/`lotes_recibidos` (a nivel de SCO/lote individual, para mostrar
    avance parcial en el frontend, ej. "2 de 3 lotes recibidos") y `pct_recibido`:
    el % de avance real de la maquila, ponderado por el IMPORTE de cada etapa
    (`grand_total` de su OC) y por la CANTIDAD efectivamente recibida en cada una
    (no por "OCs completas" ni por "lotes creados") -- así una etapa cara pesa más
    que una barata, un producto con 2+ etapas subcontratadas no marca 100% en
    cuanto la ÚLTIMA etapa recibe si las anteriores representan la mayor parte del
    costo, y el avance sube suave lote a lote conforme se reciben (escalonado),
    igual que `materiaPrimaPct` en el frontend."""
    out = {"complete": False, "total": 0, "recibidas": 0, "lotes_total": 0, "lotes_recibidos": 0, "pct_recibido": 0,
           "lotes_terminados": 0}
    if not frappe.db.has_column("Purchase Order", "costeo"):
        return out
    po_filters = {"costeo": costeo, "is_subcontracted": 1, "docstatus": ["<", 2]}
    if sales_order:
        so_po_names = list(dict.fromkeys(frappe.get_all(
            "Purchase Order Item", filters={"sales_order": sales_order}, pluck="parent"
        )))
        po_filters["name"] = ["in", so_po_names or [""]]
    sub_pos = frappe.get_all(
        "Purchase Order",
        filters=po_filters,
        fields=["name", "docstatus", "grand_total"],
    )
    out["total"] = len(sub_pos)
    if not sub_pos:
        return out
    recibidas = 0
    valor_total = sum(flt(po.grand_total) for po in sub_pos)
    valor_recibido = 0.0
    for po in sub_pos:
        if po.docstatus != 1:
            continue  # OC de subcontratación sin validar → esa etapa no está lista

        # Una OC agrupa varias etapas del mismo proveedor en líneas separadas (ver
        # _create_subcontracting_pos_from_stages). Se agrupan por fg_item: líneas con
        # el MISMO fg_item son la misma pieza repartida entre varios servicios (sus
        # cantidades se SUMAN); fg_item DISTINTO son piezas distintas (se toma el
        # MÍNIMO entre ellas -- un lote combinado no puede pasar de la más corta).
        po_items = frappe.get_all(
            "Purchase Order Item", filters={"parent": po.name},
            fields=["name", "fg_item", "fg_item_qty", "qty", "prendas", "producto_terminado"]
        )
        if not po_items:
            continue
        # fg_item -> {po_item_names, qty_total}
        fg_grupos = {}
        poi_a_fg = {}
        # Todo el avance se mide en PRENDAS. Cada renglón sabe cuántas piezas lleva
        # una prenda (fg_item_qty / prendas, patch v0_2_41): los puños van 2. Sin
        # convertir, una OC de corte sumaba las 7 piezas de cada prenda y el avance
        # salía siete veces mayor; y el total de la OC tomaba el mínimo entre piezas
        # de PRODUCTOS distintos, que daba las 100 prendas de la sobretalla en vez de
        # las 7,594 reales.
        por_prenda_poi = {}
        producto_de_fg_po = {}
        for r in po_items:
            fg = r.fg_item or r.name
            poi_a_fg[r.name] = fg
            g = fg_grupos.setdefault(fg, {"pois": set(), "qty": 0.0})
            g["pois"].add(r.name)
            g["qty"] += flt(r.fg_item_qty) or flt(r.qty)
            ratio = 1.0
            if flt(r.prendas) > 0 and flt(r.fg_item_qty) > 0:
                ratio = flt(r.fg_item_qty) / flt(r.prendas)
            por_prenda_poi[fg] = max(por_prenda_poi.get(fg, 0.0), ratio) or 1.0
            if r.producto_terminado:
                producto_de_fg_po[fg] = r.producto_terminado

        # Prendas pedidas por producto: todas sus piezas hablan de las mismas
        # prendas, así que se toma el máximo, y los productos se suman.
        pedido_por_prod = {}
        for fg, g in fg_grupos.items():
            prod = producto_de_fg_po.get(fg, "_")
            pedido_por_prod[prod] = max(pedido_por_prod.get(prod, 0.0),
                                        g["qty"] / (por_prenda_poi.get(fg) or 1.0))
        po_qty = sum(pedido_por_prod.values())

        scos = frappe.get_all(
            "Subcontracting Order", filters={"purchase_order": po.name, "docstatus": 1}, fields=["name"]
        )
        if not scos:
            continue
        out["lotes_total"] += len(scos)
        sco_names = [s.name for s in scos]

        sco_qty_por_fg = {fg: 0.0 for fg in fg_grupos}
        # Qué piezas lleva CADA SCO: con el modelo por pieza un encargo puede cubrir
        # una sola (el taller entrega las mangas antes que el resto), así que para
        # saber si ese encargo ya llegó completo hay que mirar SUS piezas, no todas
        # las de la orden de compra.
        fgs_por_sco = {}
        for r in frappe.get_all(
            "Subcontracting Order Item", filters={"parent": ["in", sco_names]},
            fields=["parent", "purchase_order_item", "qty"]
        ):
            fg = poi_a_fg.get(r.purchase_order_item)
            if fg in sco_qty_por_fg:
                sco_qty_por_fg[fg] += flt(r.qty)
                fgs_por_sco.setdefault(r.parent, set()).add(fg)
        # También en prendas, para poder compararlo con po_qty más abajo.
        encargado_por_prod = {}
        for fg, q in sco_qty_por_fg.items():
            prod = producto_de_fg_po.get(fg, "_")
            en_prendas = q / (por_prenda_poi.get(fg) or 1.0)
            encargado_por_prod[prod] = (en_prendas if prod not in encargado_por_prod
                                        else min(encargado_por_prod[prod], en_prendas))
        sco_qty_total = sum(encargado_por_prod.values())

        scr_rows = frappe.db.sql(
            """select sri.subcontracting_order as sco, sri.purchase_order_item as poi, sum(sri.qty) as qty
               from `tabSubcontracting Receipt Item` sri
               inner join `tabSubcontracting Receipt` sr on sr.name = sri.parent
               where sri.subcontracting_order in %(scos)s and sr.docstatus = 1
               group by sri.subcontracting_order, sri.purchase_order_item""",
            {"scos": sco_names},
            as_dict=True,
        )
        recibido_por_sco = {}
        for r in scr_rows:
            fg = poi_a_fg.get(r.poi)
            if fg is None:
                continue
            recibido_por_sco.setdefault(r.sco, {}).setdefault(fg, 0.0)
            recibido_por_sco[r.sco][fg] += flt(r.qty)

        # Un LOTE (SCO) cuenta como "recibido" solo si TODAS sus piezas ya tienen
        # recibo -- un recibo parcial no debe marcar ese lote como completo.
        todas_recibidas = True
        for sco in scos:
            por_fg = recibido_por_sco.get(sco.name, {})
            suyas = fgs_por_sco.get(sco.name) or set(fg_grupos)
            recibido_de_este_sco = min(
                (por_fg.get(fg, 0.0) / (por_prenda_poi.get(fg) or 1.0) for fg in suyas),
                default=0.0)
            if recibido_de_este_sco > 0:
                out["lotes_recibidos"] += 1
                # De la ÚLTIMA etapa (entrega el producto terminado, no una pieza ni un
                # sub-ensamblaje): solo esto deja prendas para entregar al cliente.
                if any(fg == producto_de_fg_po.get(fg) for fg in suyas):
                    out["lotes_terminados"] += 1
            else:
                todas_recibidas = False

        # Prendas ya recibidas: por pieza se acumula lo recibido en TODOS los
        # encargos, y una prenda solo está lista cuando su pieza más atrasada llegó
        # -- de ahí el mínimo por producto. Sumar encargo por encargo contaba la
        # misma prenda una vez por cada pieza que se entregó por separado.
        recibido_por_fg = {}
        for r in scr_rows:
            fg = poi_a_fg.get(r.poi)
            if fg is not None:
                recibido_por_fg[fg] = recibido_por_fg.get(fg, 0.0) + flt(r.qty)
        recibido_por_prod = {}
        for fg in fg_grupos:
            prod = producto_de_fg_po.get(fg, "_")
            en_prendas = recibido_por_fg.get(fg, 0.0) / (por_prenda_poi.get(fg) or 1.0)
            recibido_por_prod[prod] = (en_prendas if prod not in recibido_por_prod
                                       else min(recibido_por_prod[prod], en_prendas))
        qty_recibida = sum(recibido_por_prod.values())

        if po_qty:
            valor_recibido += flt(po.grand_total) * min(qty_recibida / po_qty, 1.0)

        # Solo cuenta como OC "recibida" si YA se crearon todos los lotes que cubren el
        # 100% de la cantidad Y todos tienen su recibo -- si aún falta crear un lote no
        # debe reportarse como completa aunque los que existen ya estén recibidos.
        if todas_recibidas and sco_qty_total + 0.001 >= po_qty:
            recibidas += 1
    out["recibidas"] = recibidas
    out["complete"] = out["total"] > 0 and recibidas == out["total"]
    out["pct_recibido"] = round((valor_recibido / valor_total) * 100) if valor_total else 0
    return out


@frappe.whitelist()
def crear_factura_venta(costeo: str, posting_date=None, payment_terms_template=None, tc_name=None, due_date=None, sales_order=None) -> dict:
    """Crea una Factura de Venta (Sales Invoice) en BORRADOR desde la Orden de Venta del costeo.

    ``sales_order``, si se manda, es la OV activa elegida en el SPA -- si un Costeo
    tiene varias OV validadas (réplicas de un pedido recurrente), sin esto se elegía
    una de forma ambigua (sin orden definido)."""
    requiere_vista("facturar")  # accesos por vista
    so_name = None
    if sales_order and frappe.db.get_value("Sales Order", sales_order, "docstatus") == 1 and frappe.db.get_value("Sales Order", sales_order, "costeo") == costeo:
        so_name = sales_order
    elif frappe.db.has_column("Sales Order", "costeo"):
        so_name = frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name")
    if not so_name:
        frappe.throw(_("No hay una orden de venta validada para facturar."))

    existing = frappe.db.get_value(
        "Sales Invoice Item", {"sales_order": so_name, "docstatus": ["<", 2]}, "parent"
    )
    if existing:
        return {"name": existing}

    from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
    si = make_sales_invoice(so_name)
    if posting_date:
        si.set_posting_time = 1
        si.posting_date = posting_date
    # Con condiciones de pago el vencimiento lo pone ERPNext desde el calendario (el
    # último plazo); la fecha a mano solo cuenta sin plantilla. El calendario que
    # viene copiado de la OV se rearma si la condición cambió.
    if payment_terms_template is not None:
        _poner_plantilla_pago(si, payment_terms_template)
    if si.payment_terms_template:
        si.due_date = vencimiento_por_condicion(si.payment_terms_template, si.posting_date) or si.due_date
    elif due_date:
        si.due_date = due_date
    if tc_name:
        si.tc_name = tc_name
        si.terms = resolver_terminos(tc_name)
    if frappe.db.has_column("Sales Invoice", "costeo"):
        si.costeo = costeo
    si.flags.ignore_permissions = True
    si.flags.ignore_mandatory = True
    si.insert()
    # «Completado» llega al cobrarse todo (api/cierre_proyecto.py), no al facturar.
    return {"name": si.name, "docstatus": si.docstatus}


@frappe.whitelist()
def actualizar_factura_venta(name: str, posting_date=None, payment_terms_template=None, tc_name=None, due_date=None) -> dict:
    """Actualiza los datos manuales de una factura de venta en borrador."""
    requiere_vista("facturar")  # accesos por vista
    doc = frappe.get_doc("Sales Invoice", name)
    if doc.docstatus != 0:
        frappe.throw(_("La factura ya está validada; no se puede editar."))
    if posting_date:
        doc.set_posting_time = 1
        doc.posting_date = posting_date
    _poner_plantilla_pago(doc, payment_terms_template)
    if doc.payment_terms_template:
        _vencimiento_desde_condicion(doc)
    elif due_date:
        doc.due_date = due_date
    doc.tc_name = tc_name or None
    doc.terms = resolver_terminos(tc_name)
    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


def _vencimiento_desde_condicion(doc):
    """Vencimiento = condición de pago + fecha de factura. El calendario se rearma solo
    si ya no corresponde (cambió la fecha o la plantilla): si solo cambió la fecha de
    factura, el viejo seguía mandando sobre el vencimiento; y rearmarlo siempre dejaba
    en la actividad "cambió después de enviarse a aprobación" sin ningún cambio real."""
    nuevo = vencimiento_por_condicion(doc.payment_terms_template, doc.posting_date)
    actual = max((getdate(r.due_date) for r in doc.get("payment_schedule") or [] if r.due_date), default=None)
    if not nuevo or actual != getdate(nuevo):
        doc.payment_schedule = []
    doc.due_date = nuevo or doc.due_date


@frappe.whitelist()
def vencimiento_por_condicion(plantilla: str, fecha: str = None) -> str | None:
    """Vencimiento que tendrá una factura con esa condición de pago y esa fecha: el
    último plazo del calendario, igual que lo calcula ERPNext al guardar."""
    if not plantilla or not frappe.db.exists("Payment Terms Template", plantilla):
        return None
    from erpnext.controllers.accounts_controller import get_payment_terms
    plazos = get_payment_terms(plantilla, fecha or frappe.utils.nowdate(), 1, 1) or []
    fechas = [getdate(p.due_date) for p in plazos if p.get("due_date")]
    return str(max(fechas)) if fechas else None


# =============================================================================
# NOTA DE REMISIÓN (Delivery Note): entrega física al cliente. Obligatoria antes de
# facturar: libera el inventario y genera el Costo de Ventas real de la venta.
# =============================================================================

def _stock_warehouse_for(item_code, company):
    """Almacén con más existencia disponible para un ítem (para pre-llenar la remisión
    con el almacén donde realmente está el producto terminado)."""
    row = frappe.db.get_value(
        "Bin", {"item_code": item_code, "actual_qty": [">", 0]},
        ["warehouse", "actual_qty"], order_by="actual_qty desc", as_dict=True,
    )
    return row.warehouse if row else None


def _entrega_de_lote(costeo, lote_ref):
    """Lo que un lote de producción ya puede entregar, por producto terminado.

    ``producido``: prendas que el taller final entregó de ESE lote (recibos de taller
    validados de encargos con ese lote_ref); ``entregado``: lo que ya va en
    remisiones de ese lote (borrador o validadas); ``pendiente`` = la diferencia;
    ``almacen``: donde quedaron las prendas (el del último recibo).
    Regresa ``{"productos": {item: {...}}, "remisiones": [{name, docstatus}]}``."""
    productos = _productos_terminados_de_costeo(costeo)
    out = {}
    if productos and lote_ref:
        filas = frappe.db.sql(
            """select sri.item_code, sri.qty, sri.warehouse
               from `tabSubcontracting Receipt Item` sri
               join `tabSubcontracting Order` so on so.name = sri.subcontracting_order
               join `tabPurchase Order` po on po.name = so.purchase_order
               where sri.docstatus = 1 and so.lote_ref = %(lote)s and po.costeo = %(costeo)s
                 and sri.item_code in %(productos)s
               order by sri.creation""",
            {"lote": lote_ref, "costeo": costeo, "productos": productos}, as_dict=True)
        for f in filas:
            d = out.setdefault(f.item_code, {"producido": 0.0, "entregado": 0.0, "almacen": None})
            d["producido"] += flt(f.qty)
            d["almacen"] = f.warehouse or d["almacen"]
    remisiones = []
    if frappe.db.has_column("Delivery Note", "lote_ref") and lote_ref:
        remisiones = frappe.get_all(
            "Delivery Note", filters={"costeo": costeo, "lote_ref": lote_ref, "docstatus": ["<", 2]},
            fields=["name", "docstatus", "shipping_address_name"], order_by="creation asc")
        if remisiones:
            por_dn = {}
            for r in frappe.get_all("Delivery Note Item",
                                    filters={"parent": ["in", [x.name for x in remisiones]]},
                                    fields=["parent", "item_code", "qty"]):
                d = out.setdefault(r.item_code, {"producido": 0.0, "entregado": 0.0, "almacen": None})
                d["entregado"] += flt(r.qty)
                por_dn[r.parent] = por_dn.get(r.parent, 0.0) + flt(r.qty)
            # A dónde va cada una y cuántas prendas lleva: un lote se puede repartir
            # entre varias direcciones del cliente (crear_remisiones_lote).
            for x in remisiones:
                x["prendas"] = round(por_dn.get(x.name, 0.0), 6)
                x["direccion"] = (frappe.db.get_value("Address", x.shipping_address_name, "address_title")
                                  if x.shipping_address_name else "") or ""
    for d in out.values():
        d["pendiente"] = max(round(d["producido"] - d["entregado"], 6), 0.0)
    return {"productos": out, "remisiones": remisiones}


@frappe.whitelist()
def crear_remision(costeo: str, posting_date=None, shipping_address_name=None, items=None, sales_order=None,
                   lote_ref: str = None) -> dict:
    """Crea una Nota de Remisión (Delivery Note) en BORRADOR desde la Orden de Venta
    validada del costeo, por el SALDO PENDIENTE de entrega (o una porción de él si se
    pasa `items`). Se puede llamar varias veces mientras quede saldo -- para dividir el
    envío entre varias ubicaciones del cliente, cada remisión con su propia dirección.

    `items` (opcional): lista de {"item_code", "qty"} con la cantidad a incluir en ESTA
    remisión por producto (<= saldo pendiente de esa línea); si se omite, se remisiona
    todo el saldo pendiente (comportamiento nativo de ERPNext).

    ``sales_order``, si se manda, es la OV activa elegida en el SPA -- ver misma nota
    en crear_factura_venta.

    ``lote_ref``: remisión de UN lote de producción -- sin ``items``, la cantidad de
    cada producto es lo que ese lote ya produjo y todavía no se ha remisionado
    (_entrega_de_lote), y sale del almacén donde quedaron esas prendas."""
    # Solo la remisión de un LOTE es de la vista Entrega de Producción; sin lote_ref
    # esto es el paso 6 del costeo, que no se restringe por vista.
    if lote_ref:
        requiere_vista("entrega")
    almacen_lote = {}
    if lote_ref:
        entrega = _entrega_de_lote(costeo, lote_ref)
        if not items:
            items = [{"item_code": it, "qty": d["pendiente"]}
                     for it, d in entrega["productos"].items() if d["pendiente"] > 0]
            if not items:
                frappe.throw(_("{0} no tiene prendas terminadas pendientes de remisionar.").format(lote_ref))
        else:
            # Una porción del lote (una de varias direcciones): nunca más de lo que el
            # lote produjo y todavía no está en otra remisión.
            filas = json.loads(items) if isinstance(items, str) else items
            for r in filas:
                pend = flt((entrega["productos"].get(r.get("item_code")) or {}).get("pendiente"))
                if flt(r.get("qty")) > pend + 0.001:
                    frappe.throw(_("{0}: {1} piezas superan lo que {2} tiene por entregar ({3}).").format(
                        r.get("item_code"), flt(r.get("qty")), lote_ref, pend))
        almacen_lote = {it: d["almacen"] for it, d in entrega["productos"].items() if d.get("almacen")}
    so_name = None
    if sales_order and frappe.db.get_value("Sales Order", sales_order, "docstatus") == 1 and frappe.db.get_value("Sales Order", sales_order, "costeo") == costeo:
        so_name = sales_order
    elif frappe.db.has_column("Sales Order", "costeo"):
        so_name = frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name")
    if not so_name:
        frappe.throw(_("No hay una orden de venta validada para remisionar."))

    from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
    dn = make_delivery_note(so_name)
    if not dn.get("items"):
        frappe.throw(_("La orden de venta ya está completamente remisionada."))

    if items:
        rows = json.loads(items) if isinstance(items, str) else items
        qty_by_item = {r.get("item_code"): flt(r.get("qty")) for r in rows if r.get("item_code")}
        kept = []
        for it in dn.items:
            if it.item_code not in qty_by_item:
                continue
            solicitado = qty_by_item[it.item_code]
            if solicitado <= 0:
                continue
            if solicitado > flt(it.qty) + 0.001:
                frappe.throw(_(
                    "La cantidad para {0} ({1}) excede el saldo pendiente de entrega ({2})."
                ).format(it.item_code, solicitado, it.qty))
            it.qty = solicitado
            kept.append(it)
        if not kept:
            frappe.throw(_("Indica al menos una cantidad a remisionar."))
        dn.set("items", kept)

    if posting_date:
        dn.set_posting_time = 1
        dn.posting_date = posting_date
    if shipping_address_name:
        dn.shipping_address_name = shipping_address_name
    for it in dn.items:
        if almacen_lote.get(it.item_code):
            # Remisión de un lote: sale de donde el taller dejó ESAS prendas.
            it.warehouse = almacen_lote[it.item_code]
            continue
        if not it.warehouse or flt(frappe.db.get_value("Bin", {"item_code": it.item_code, "warehouse": it.warehouse}, "actual_qty")) < flt(it.qty):
            wh = _stock_warehouse_for(it.item_code, dn.company)
            if wh:
                it.warehouse = wh
    # Respaldo: si la plantilla de impuestos copiada no trae 'mexico_tax_type' (obligatorio
    # para CFDI), lo infiere del nombre de la cuenta/tipo (IVA/ISR/IEPS).
    # La columna puede sobrevivir a la desinstalación de la app de CFDI (dueña del
    # DocType "Tax Type") -- sin la tabla, consultarla tronaba la remisión.
    if frappe.db.has_column("Sales Taxes and Charges", "mexico_tax_type") and frappe.db.table_exists("Tax Type"):
        tax_types = set(frappe.get_all("Tax Type", pluck="name"))
        for t in dn.get("taxes") or []:
            if not t.get("mexico_tax_type") and tax_types:
                text = f"{t.account_head or ''} {t.description or ''}".upper()
                match = next((tt for tt in tax_types if tt.upper() in text), None)
                if match:
                    t.mexico_tax_type = match
    if frappe.db.has_column("Delivery Note", "costeo"):
        dn.costeo = costeo
    if lote_ref and frappe.db.has_column("Delivery Note", "lote_ref"):
        dn.lote_ref = lote_ref
    dn.flags.ignore_permissions = True
    dn.flags.ignore_mandatory = True
    dn.insert()
    return {"name": dn.name, "docstatus": dn.docstatus}


def _so_del_costeo(costeo, sales_order=None):
    if sales_order and frappe.db.get_value("Sales Order", sales_order, "costeo") == costeo:
        return sales_order
    return frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name")


def _direcciones_de_cliente(customer):
    out = []
    for a in _party_links("Address", customer, link_doctype="Customer"):
        d = frappe.db.get_value("Address", a["value"], ["address_title", "address_type", "address_line1",
                                                         "city", "state", "pincode", "disabled"], as_dict=True)
        if not d or d.disabled:
            continue
        lugar = ", ".join(x for x in (d.city, d.state) if x)
        out.append({"value": a["value"], "titulo": d.address_title or a["value"], "tipo": d.address_type or "",
                    "detalle": " · ".join(x for x in (d.address_line1, lugar, f"C.P. {d.pincode}" if d.pincode else "") if x)})
    # Primero las de envío, luego el resto.
    out.sort(key=lambda x: (x["tipo"] != "Shipping", x["titulo"]))
    return out


@frappe.whitelist()
def get_direcciones_entrega(costeo: str, sales_order: str = None) -> dict:
    """Direcciones del cliente para repartir la entrega de un lote, y la de envío que
    trae la orden de venta (la que se propone por default)."""
    so = _so_del_costeo(costeo, sales_order)
    if not so:
        return {"customer": None, "direcciones": [], "default": None}
    customer, envio = frappe.db.get_value("Sales Order", so, ["customer", "shipping_address_name"])
    return {"customer": customer, "direcciones": _direcciones_de_cliente(customer), "default": envio or None}


# Campos de Address que se capturan desde la app (todo lo que pide ERPNext, menos la
# liga, que se pone sola con el cliente del pedido).
_CAMPOS_DIRECCION = ("address_title", "address_type", "address_line1", "address_line2", "city", "state",
                     "pincode", "country", "email_id", "phone", "fax", "tax_category",
                     "is_primary_address", "is_shipping_address")


@frappe.whitelist()
def crear_direccion_cliente(costeo: str, datos, sales_order: str = None) -> dict:
    """Da de alta una dirección del cliente del pedido, completa, sin salir de la
    entrega. ``datos`` = campos de Address (ver _CAMPOS_DIRECCION); la liga
    (Dynamic Link al Customer) la pone el sistema. Si se marca como preferida de
    envío o de facturación, ERPNext desmarca sola la anterior del cliente."""
    requiere_vista("entrega")
    so = _so_del_costeo(costeo, sales_order)
    if not so:
        frappe.throw(_("No hay orden de venta para saber de qué cliente es la dirección."))
    customer = frappe.db.get_value("Sales Order", so, "customer")
    datos = json.loads(datos) if isinstance(datos, str) else (datos or {})
    valores = {k: (datos.get(k).strip() if isinstance(datos.get(k), str) else datos.get(k))
               for k in _CAMPOS_DIRECCION if datos.get(k) not in (None, "")}
    valores.setdefault("address_type", "Shipping")
    valores.setdefault("country", "Mexico")
    for campo, etiqueta in (("address_line1", _("Calle y número")), ("city", _("Ciudad")),
                            ("country", _("País")), ("address_type", _("Tipo de dirección"))):
        if not valores.get(campo):
            frappe.throw(_("Falta: {0}.").format(etiqueta))
    valores.setdefault("address_title", valores["city"])
    for k in ("is_primary_address", "is_shipping_address"):
        valores[k] = 1 if cint(valores.get(k)) else 0
    a = frappe.get_doc({"doctype": "Address", **valores,
                        "links": [{"link_doctype": "Customer", "link_name": customer}]})
    a.flags.ignore_permissions = True
    a.insert()
    return {"name": a.name, "direcciones": _direcciones_de_cliente(customer)}


@frappe.whitelist()
def crear_remisiones_lote(costeo: str, lote_ref: str, repartos, sales_order: str = None) -> dict:
    """Reparte lo que un lote tiene por entregar entre VARIAS direcciones del cliente:
    una remisión en borrador por dirección, con las cantidades de cada producto.

    ``repartos`` = ``[{"shipping_address_name": ..., "items": [{"item_code", "qty"}]}]``.
    Todas o ninguna: si una falla (dirección inválida, cantidad de más), no se crea
    ninguna. Lo asignado no puede pasar de lo pendiente del lote, sumando todos los
    destinos."""
    requiere_vista("entrega")
    repartos = json.loads(repartos) if isinstance(repartos, str) else (repartos or [])
    repartos = [r for r in repartos if any(flt(i.get("qty")) > 0 for i in (r.get("items") or []))]
    if not repartos:
        frappe.throw(_("Indica al menos una dirección con cantidades."))
    entrega = _entrega_de_lote(costeo, lote_ref)
    total = {}
    for r in repartos:
        if not r.get("shipping_address_name"):
            frappe.throw(_("Falta elegir la dirección de uno de los envíos."))
        for i in r.get("items") or []:
            total[i.get("item_code")] = total.get(i.get("item_code"), 0.0) + flt(i.get("qty"))
    for item, qty in total.items():
        pend = flt((entrega["productos"].get(item) or {}).get("pendiente"))
        if qty > pend + 0.001:
            frappe.throw(_("{0}: repartiste {1} y el lote solo tiene {2} por entregar.").format(item, qty, pend))
    # Desglose por talla (api/tallas_entrega.py): candado por talla contra la OV del lote.
    from costeo_yelke.api.tallas_entrega import catalogo_tallas, guardar_desglose_remision, validar_tallas_repartos

    con_tallas = any(i.get("tallas") for r in repartos for i in r.get("items") or [])
    if con_tallas:
        validar_tallas_repartos(costeo, lote_ref, sales_order, repartos)
        catalogo = catalogo_tallas(costeo, lote_ref, sales_order
                                   or frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name"))
    creadas = []
    try:
        for r in repartos:
            items = [{"item_code": i["item_code"], "qty": flt(i["qty"])} for i in r["items"] if flt(i.get("qty")) > 0]
            res = crear_remision(costeo, shipping_address_name=r["shipping_address_name"], items=items,
                                 sales_order=sales_order, lote_ref=lote_ref)
            if con_tallas:
                guardar_desglose_remision(res["name"], r["items"], catalogo)
            creadas.append(res["name"])
    except Exception:
        frappe.db.rollback()
        raise
    return {"remisiones": creadas}


@frappe.whitelist()
def get_remision(name: str) -> dict:
    """Detalle de la remisión para la vista editable (almacén y cantidad por línea,
    dirección de envío/facturación)."""
    doc = frappe.get_doc("Delivery Note", name)
    return {
        "name": doc.name,
        "docstatus": doc.docstatus,
        "status": doc.status,
        "customer": doc.customer,
        "customer_name": frappe.db.get_value("Customer", doc.customer, "nombre_comercial") or doc.customer_name,
        "posting_date": str(doc.posting_date) if doc.posting_date else "",
        "entrega_estimada": str(doc.get("entrega_estimada") or ""),
        "grand_total": doc.grand_total,
        "customer_address": doc.customer_address or "",
        "shipping_address_name": doc.shipping_address_name or "",
        "shipping_address": doc.shipping_address or "",
        "contact_email": doc.get("contact_email") or "",
        "contact_mobile": doc.get("contact_mobile") or "",
        "flete_proveedor": doc.get("flete_proveedor") or "",
        # lo que se capturó (con o sin IVA); flete_costo guarda la base sin IVA
        "flete_costo": flt(doc.get("flete_importe_capturado")) or doc.get("flete_costo") or 0,
        "flete_incluye_iva": cint(doc.get("flete_incluye_iva")),
        "flete_factura": doc.get("flete_factura") or "",
        "flete_journal_entry": doc.get("flete_journal_entry") or "",
        "lote_ref": doc.get("lote_ref") or "",
        "address_options": _party_links("Address", doc.customer, link_doctype="Customer"),
        "items": [
            {
                "name": r.name, "item_code": r.item_code, "item_name": r.item_name,
                "qty": r.qty, "uom": r.uom, "warehouse": r.warehouse,
                "available": flt(frappe.db.get_value("Bin", {"item_code": r.item_code, "warehouse": r.warehouse}, "actual_qty")),
            }
            for r in (doc.items or [])
        ],
        "warehouses": frappe.get_all(
            "Warehouse", filters={"company": doc.company, "is_group": 0, "disabled": 0},
            fields=["name", "warehouse_name"], order_by="name asc",
        ),
    }


@frappe.whitelist()
def actualizar_remision(name: str, posting_date=None, items=None, shipping_address_name=None, customer_address=None,
                         flete_proveedor=None, flete_costo=None, flete_incluye_iva=None,
                         entrega_estimada=None) -> dict:
    """Actualiza fecha, almacén y cantidad de las líneas, y direcciones de envío/facturación
    de una remisión en borrador -- el cliente a veces recibe en una dirección distinta a la
    de facturación."""
    doc = frappe.get_doc("Delivery Note", name)
    if doc.docstatus != 0:
        frappe.throw(_("La remisión ya está validada; no se puede editar."))
    if posting_date:
        doc.set_posting_time = 1
        doc.posting_date = posting_date
    # Cuándo llega al cliente: puede ser futura (la de arriba es la salida del almacén).
    if entrega_estimada is not None and doc.meta.has_field("entrega_estimada"):
        if entrega_estimada and doc.posting_date and getdate(entrega_estimada) < getdate(doc.posting_date):
            frappe.throw(_("La entrega estimada no puede ser antes de la salida del almacén."))
        doc.entrega_estimada = entrega_estimada or None
    if shipping_address_name is not None:
        doc.shipping_address_name = shipping_address_name or None
    if customer_address is not None:
        doc.customer_address = customer_address or None
    if flete_proveedor is not None:
        doc.flete_proveedor = flete_proveedor or None
    if flete_incluye_iva is not None and doc.meta.get_field("flete_incluye_iva"):
        doc.flete_incluye_iva = 1 if cint(flete_incluye_iva) else 0
    if flete_costo is not None:
        # flete_costo = base sin IVA (lo que es gasto); lo capturado se conserva aparte
        from costeo_yelke.api.fletes import base_sin_iva

        if doc.meta.get_field("flete_importe_capturado"):
            doc.flete_importe_capturado = flt(flete_costo)
            doc.flete_costo = base_sin_iva(flete_costo, cint(doc.get("flete_incluye_iva")))
        else:
            doc.flete_costo = flt(flete_costo)
    if items is not None:
        rows = json.loads(items) if isinstance(items, str) else items
        by_name = {r.get("name"): r for r in rows}
        for it in doc.items:
            r = by_name.get(it.name)
            if not r:
                continue
            if r.get("qty") is not None:
                it.qty = flt(r.get("qty"))
            if r.get("warehouse"):
                it.warehouse = r.get("warehouse")
    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


def _payable_account_para_proveedor(company, proveedor):
    """Cuenta por pagar a usar en la póliza de flete: primero la cuenta específica del
    proveedor si la tiene configurada (Párty Account); si no, la cuenta genérica de
    'Cuentas por pagar proveedores' del catálogo -- a propósito NO se usa
    Company.default_payable_account como último recurso porque en este sitio esa
    default apunta a una cuenta ajena (pólizas de seguro, de otro negocio que comparte
    el mismo Frappe) y sería contablemente incorrecto usarla aquí."""
    specific = frappe.db.get_value(
        "Party Account", {"parenttype": "Supplier", "parent": proveedor, "company": company}, "account"
    )
    if specific:
        return specific
    generic = frappe.get_cached_value(
        "Account", {"account_name": "CUENTAS POR PAGAR PROVEEDORES", "company": company}, "name"
    )
    if generic:
        return generic
    frappe.throw(_(
        "No se encontró una cuenta por pagar para {0} ni la cuenta genérica de proveedores "
        "para {1}. Configura la cuenta del proveedor o la cuenta 'Cuentas por pagar proveedores'."
    ).format(proveedor, company))


def _crear_poliza_flete_remision(doc):
    """Registra el costo de envío al cliente como póliza contable: cargo a Fletes y
    Transportes (gasto de distribución) contra la cuenta por pagar del proveedor de
    transporte. No se puede meter el flete a la tabla de impuestos de la remisión porque
    la app de CFDI exige clasificar cada renglón como IVA/ISR/IEPS (mexico_tax_type
    obligatorio) y un flete no es un impuesto."""
    monto = flt(doc.get("flete_costo"))
    proveedor = doc.get("flete_proveedor")
    if monto <= 0 or not proveedor:
        return None

    flete_account = frappe.get_cached_value(
        "Account", {"account_name": "TRANSPORTE Y FLETES", "company": doc.company}, "name"
    )
    if not flete_account:
        frappe.throw(_("No se encontró la cuenta 'TRANSPORTE Y FLETES' para la compañía {0}.").format(doc.company))
    payable_account = _payable_account_para_proveedor(doc.company, proveedor)
    cost_center = frappe.get_cached_value("Company", doc.company, "cost_center")

    je = frappe.new_doc("Journal Entry")
    je.voucher_type = "Journal Entry"
    je.company = doc.company
    je.posting_date = doc.posting_date
    je.user_remark = _("Flete de envío al cliente — Remisión {0}").format(doc.name)
    je.append("accounts", {
        "account": flete_account,
        "debit_in_account_currency": monto,
        "cost_center": cost_center,
    })
    je.append("accounts", {
        "account": payable_account,
        "credit_in_account_currency": monto,
        "party_type": "Supplier",
        "party": proveedor,
        "cost_center": cost_center,
    })
    je.flags.ignore_permissions = True
    je.insert()
    je.submit()
    return je.name


def _overhead_pct_promedio(doc, qty_por_producto=None):
    """% de overhead FIJO promedio (ponderado por costo) capturado en el paso Costear --
    lo usan la póliza de overhead y get_reporte_final, para que den lo mismo.

    Se promedia el % capturado (overhead_pct), no se reconstruye del monto por prenda:
    ese viene redondeado a centavos ($10.15 de $202.93) y daba 5.0017% en vez de 5%.
    Solo si un renglón no trae el % se deduce de su monto."""
    base_total = 0.0
    overhead_total = 0.0
    for p in doc.costeo_producto:
        if qty_por_producto is not None and p.finished_item not in qty_por_producto:
            continue
        qty = flt(qty_por_producto.get(p.finished_item, p.qty)) if qty_por_producto is not None else flt(p.qty)
        base = (flt(p.total_unit_cost) - flt(p.overhead_amt)) * qty
        pct = flt(p.overhead_pct) or ((flt(p.overhead_amt) / (base / qty) * 100) if base > 0 and qty else 0)
        base_total += base
        overhead_total += base * pct / 100
    return (overhead_total / base_total * 100) if base_total > 0 else 0


def _pinvs_validadas_de_oc(po):
    """Facturas de compra VALIDADAS que facturan esta OC (directo o vía su recibo:
    ERPNext rellena `purchase_order` en los dos casos)."""
    return list(dict.fromkeys(frappe.db.sql_list(
        """select distinct pii.parent
             from `tabPurchase Invoice Item` pii
             join `tabPurchase Invoice` pi on pi.name = pii.parent
            where pii.purchase_order = %s and pi.docstatus = 1""",
        po)))


def _facturado_de_oc(po_doc):
    """Renglones ya FACTURADOS por el proveedor contra esta OC, agrupados por renglón.
    ``None`` si todavía no hay ninguna factura validada.

    Es la fuente PREFERIDA del costo real: la factura es lo que de verdad se le debe al
    proveedor. Las notas de crédito (``is_return``) traen importe negativo, así que la
    suma queda neta sin tener que filtrarlas."""
    filas = frappe.db.sql(
        """select pii.po_detail, pii.item_code, pii.item_name,
                  sum(pii.qty) qty, sum(pii.base_net_amount) amount
             from `tabPurchase Invoice Item` pii
             join `tabPurchase Invoice` pi on pi.name = pii.parent
            where pii.purchase_order = %s and pi.docstatus = 1
            group by pii.po_detail, pii.item_code, pii.item_name""",
        po_doc.name, as_dict=True,
    )
    if not filas:
        return None
    out = []
    for r in filas:
        qty = flt(r.qty)
        out.append({
            "item_code": r.item_code, "item_name": r.item_name,
            "qty": qty, "amount": flt(r.amount),
            "rate": flt(r.amount) / qty if qty else 0.0,
        })
    return out


def _costo_real_de_oc(po_doc):
    """Renglones del costo REAL de una OC y de dónde salieron, en este orden:

      1. ``factura`` -- lo facturado por el proveedor: lo que de verdad se debe.
      2. ``recibo``  -- lo recibido (recepciones de servicio de maquila), cuando el
                        taller ya entregó pero todavía no factura.
      3. ``orden``   -- lo contratado en la OC, cuando no hay ni recibo ni factura.

    Antes se usaba (2) y, si no había recepciones, (3) la OC COMPLETA. Eso contaba como
    costo real trabajo que el taller no había hecho, y además el total podía BAJAR al
    empezar a recibir, porque cambiaba de base a media marcha."""
    from costeo_yelke.api.compra_intercompania import costo_interno_de_oc, es_compra_otra_compania

    if es_compra_otra_compania(po_doc):
        # Comprada con otra razón social: al proyecto le cuesta lo que le paga a esa
        # compañía (venta interna al costo, sin flete), no lo que ella pagó.
        return costo_interno_de_oc(po_doc)
    facturado = _facturado_de_oc(po_doc)
    if facturado is not None:
        return facturado, "factura"
    recibida = _maquila_recibida_de_oc(po_doc)
    if recibida is not None:
        return recibida, "recibo"
    return ([{
        "item_code": it.item_code, "item_name": it.item_name, "qty": flt(it.qty),
        "rate": flt(it.rate), "amount": flt(it.amount),
    } for it in po_doc.items], "orden")


def _por_facturar_de_oc(po_doc):
    """Cuánto de esta OC falta por facturar: lo contratado menos lo ya facturado. Es lo
    que impide dar el reporte por cerrado -- sin esto podía salir "completo" con las
    facturas del proveedor sin capturar, y el costo real quedaba corto."""
    from costeo_yelke.api.compra_intercompania import es_compra_otra_compania, por_facturar_interno_de_oc

    if es_compra_otra_compania(po_doc):
        return por_facturar_interno_de_oc(po_doc)
    facturado = _facturado_de_oc(po_doc)
    if facturado is None:
        return flt(sum(flt(it.amount) for it in po_doc.items))
    falta = flt(sum(flt(it.amount) for it in po_doc.items)) - flt(sum(r["amount"] for r in facturado))
    return falta if falta > 0.005 else 0.0


def _flete_materiales_de_oc(po_doc):
    """Flete real de una OC de materia prima, con la misma preferencia que el costo:
    el de las FACTURAS validadas si ya hay (es lo que se debe, e incluye cualquier
    ajuste), si no el de sus RECEPCIONES validadas -- donde se captura, por el candado
    validar_envio_capturado_recibo -- y si no hay ninguna, el de la propia OC.

    Tomar factura Y recibo a la vez lo duplicaría: la factura nace del recibo y arrastra
    su renglón de flete."""
    from costeo_yelke.api.compra_intercompania import es_compra_otra_compania

    if es_compra_otra_compania(po_doc):
        return 0.0  # el flete se queda en la compañía que compró: no es del proyecto
    pinvs = _pinvs_validadas_de_oc(po_doc.name)
    if pinvs:
        return sum(_get_shipping_row_amount(frappe.get_doc("Purchase Invoice", n)) for n in pinvs)
    prs = list(dict.fromkeys(frappe.get_all(
        "Purchase Receipt Item", filters={"purchase_order": po_doc.name, "docstatus": 1}, pluck="parent")))
    if prs:
        return sum(_get_shipping_row_amount(frappe.get_doc("Purchase Receipt", pr)) for pr in prs)
    return _get_shipping_row_amount(po_doc)


def _maquila_recibida_de_oc(po_doc):
    """Renglones de maquila REALMENTE recibida (recepciones de servicio nacidas de los
    recibos de taller) agrupados por renglón de la OC. None si la OC no tiene
    recepciones de servicio (datos anteriores a ese flujo): entonces se usa la OC."""
    filas = frappe.db.sql(
        """select pri.purchase_order_item, sum(pri.qty) qty, sum(pri.base_net_amount) amount
           from `tabPurchase Receipt Item` pri join `tabPurchase Receipt` pr on pr.name = pri.parent
           where pri.purchase_order=%s and pr.docstatus=1 and ifnull(pr.subcontracting_receipt, '') != ''
           group by pri.purchase_order_item""",
        po_doc.name, as_dict=True,
    )
    if not filas:
        return None
    por_fila = {f.purchase_order_item: f for f in filas}
    out = []
    for it in po_doc.items:
        f = por_fila.get(it.name)
        if f:
            out.append({"item_code": it.item_code, "item_name": it.item_name, "qty": flt(f.qty),
                        "rate": flt(it.rate), "amount": flt(f.amount)})
    return out


def _material_sobrante_de_costeo(costeo, con_existencia=False):
    """Valor de la materia prima del costeo que NO se consumió y sigue siendo inventario
    de la empresa = lo recibido (valuado, ya con su flete) menos lo que de verdad
    consumieron los recibos de taller del costeo. Lo devuelto de un lote que se volvió
    a usar en otro SÍ es costo de este pedido -- por eso no se resta "lo devuelto",
    sino solo lo que no se consumió. Regresa (total, libre_en_talleres, resto_en_almacen).

    Con ``con_existencia`` agrega un cuarto valor: lo que los talleres consumieron de
    MÁS sobre lo recibido -- existencia que ya estaba en el almacén (el sobrante de un
    proyecto anterior que el plan descontó). También es costo de este pedido: antes el
    saldo negativo se recortaba a 0 y el reporte salía más barato que el inventario."""
    mat_pos = frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 0, "docstatus": 1},
                             pluck="name")
    prs = list(dict.fromkeys(frappe.get_all(
        "Purchase Receipt Item", filters={"purchase_order": ["in", mat_pos or [""]], "docstatus": 1},
        pluck="parent"))) if mat_pos else []
    recibido = flt(frappe.db.sql(
        """select sum(stock_value_difference) from `tabStock Ledger Entry`
           where voucher_type='Purchase Receipt' and voucher_no in %(prs)s and is_cancelled=0""",
        {"prs": prs or [""]},
    )[0][0])

    sub_pos = frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": 1},
                             pluck="name")
    scrs = list(dict.fromkeys(frappe.get_all(
        "Subcontracting Receipt Item", filters={"purchase_order": ["in", sub_pos or [""]], "docstatus": 1},
        pluck="parent"))) if sub_pos else []
    # Solo materia prima: las piezas intermedias que un recibo produce y otro consume
    # no son compras.
    consumido = flt(frappe.db.sql(
        """select sum(si.amount) from `tabSubcontracting Receipt Supplied Item` si
           where si.parent in %(scrs)s and si.docstatus=1
             and si.rm_item_code not in (
                 select it.item_code from `tabSubcontracting Receipt Item` it where it.parent in %(scrs)s)""",
        {"scrs": scrs or [""]},
    )[0][0])
    # El flete de ida al taller se capitaliza a la materia prima que viaja (costo
    # adicional repartido por renglón de la transferencia), así que el consumo del
    # taller ya lo trae dentro: hay que sumarlo a lo que entró o el sobrante sale
    # negativo y se recorta a 0 (pasó en la prueba: $580 de flete escondían $37.73
    # de botones sobrantes). Solo la parte que cayó en materia prima -- la de piezas
    # intermedias tampoco cuenta en `consumido`.
    scos = frappe.get_all("Subcontracting Order", filters={"purchase_order": ["in", sub_pos], "docstatus": 1},
                          pluck="name") if sub_pos else []
    flete_ida_mp = flt(frappe.db.sql(
        """select sum(d.additional_cost) from `tabStock Entry Detail` d
           join `tabStock Entry` se on se.name=d.parent
           where se.subcontracting_order in %(scos)s and se.purpose='Send to Subcontractor' and se.docstatus=1
             and d.item_code not in (
                 select it.item_code from `tabSubcontracting Receipt Item` it where it.parent in %(scrs)s)""",
        {"scos": scos or [""], "scrs": scrs or [""]},
    )[0][0])
    saldo = round(recibido + flete_ida_mp - consumido, 2)
    total = max(saldo, 0.0)
    de_existencia = max(-saldo, 0.0)

    en_talleres = 0.0
    # Solo materiales que este proyecto compró: el almacén de un taller puede tener
    # sobrante de OTRO proyecto (7.5 m de gabardina naranja de la camisola en el de
    # corte), y se contaba como si fuera de este.
    propios = set(frappe.get_all("Purchase Receipt Item", filters={"parent": ["in", prs or [""]]}, pluck="item_code"))
    try:
        for t in sub_saldo_talleres(costeo).get("talleres", []):
            for m in t.get("materiales", []):
                if m["item_code"] not in propios:
                    continue
                vr = flt(frappe.db.get_value("Bin", {"item_code": m["item_code"], "warehouse": t["warehouse"]},
                                             "valuation_rate"))
                en_talleres += flt(m.get("libre")) * vr
    except Exception:
        pass
    en_talleres = round(min(en_talleres, total), 2)
    if con_existencia:
        return total, en_talleres, round(total - en_talleres, 2), de_existencia
    return total, en_talleres, round(total - en_talleres, 2)


def _costo_directo_real(costeo):
    """Suma de todo el costo real del costeo: materiales (+ su flete), subcontratación
    (+ fletes ida/regreso al taller) y flete de entrega al cliente -- misma fórmula que
    usa get_reporte_final para 'costo_directo'; si se toca una, tocar la otra.

    El importe de cada OC sale de lo FACTURADO por el proveedor cuando ya hay factura
    validada, y solo cae a lo recibido o a lo contratado mientras no la haya (ver
    _costo_real_de_oc). OJO: esta función también alimenta la póliza de overhead de la
    factura de venta (_crear_poliza_overhead_venta), así que facturar al cliente antes
    de capturar las facturas de los proveedores absorbe overhead sobre un costo todavía
    incompleto."""
    material_directo_real = 0.0
    flete_materiales_real = 0.0
    for po in frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 0, "docstatus": 1}, pluck="name"):
        po_doc = frappe.get_doc("Purchase Order", po)
        flete_materiales_real += _flete_materiales_de_oc(po_doc)
        # Lo FACTURADO manda sobre lo contratado (ver _costo_real_de_oc).
        renglones, _base = _costo_real_de_oc(po_doc)
        material_directo_real += sum(flt(r["amount"]) for r in renglones)
    # El material que sobró y sigue en inventario no es costo de este pedido; el que
    # se tomó de existencia previa, sí.
    _sobra, _t, _a, _de_existencia = _material_sobrante_de_costeo(costeo, con_existencia=True)
    material_directo_real += _de_existencia - _sobra

    servicio_directo_real = 0.0
    flete_taller_ida_real = 0.0
    flete_taller_regreso_real = 0.0
    for po in frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": 1}, pluck="name"):
        po_doc = frappe.get_doc("Purchase Order", po)
        renglones, _base = _costo_real_de_oc(po_doc)
        servicio_directo_real += sum(flt(r["amount"]) for r in renglones)
        for sco in frappe.get_all("Subcontracting Order", filters={"purchase_order": po, "docstatus": 1}, pluck="name"):
            sco_doc = frappe.get_doc("Subcontracting Order", sco)
            for c in sco_doc.additional_costs:
                flete_taller_ida_real += flt(c.amount)
            for se in frappe.get_all(
                "Stock Entry",
                filters={"subcontracting_order": sco, "purpose": "Send to Subcontractor", "docstatus": 1},
                pluck="name",
            ):
                se_doc = frappe.get_doc("Stock Entry", se)
                for c in se_doc.additional_costs:
                    flete_taller_ida_real += flt(c.amount)
            scr_names = list(dict.fromkeys(
                frappe.get_all("Subcontracting Receipt Item", filters={"subcontracting_order": sco}, pluck="parent")
            ))
            for scr_name in scr_names:
                if frappe.db.get_value("Subcontracting Receipt", scr_name, "docstatus") != 1:
                    continue
                scr_doc = frappe.get_doc("Subcontracting Receipt", scr_name)
                for c in scr_doc.additional_costs:
                    flete_taller_regreso_real += flt(c.amount)

    flete_cliente_real = flt(frappe.db.sql(
        "select coalesce(sum(flete_costo), 0) from `tabDelivery Note` where costeo=%s and docstatus=1", costeo,
    )[0][0])

    return (
        material_directo_real + flete_materiales_real
        + servicio_directo_real + flete_taller_ida_real + flete_taller_regreso_real
        + flete_cliente_real
    )


def _crear_poliza_overhead_venta(si_doc, costeo):
    """Registra el overhead (nóminas, luz, internet, renta -- indirectos que contabilidad
    fija como % aparte, ver Costeo Producto.overhead_pct) absorbido por esta venta como
    póliza contable: cargo a Costo de Ventas, abono a Gastos Indirectos Absorbidos. El
    gasto real de nómina/luz/renta ya se registra aparte por sus propias pólizas/facturas
    de compra -- esta póliza solo reclasifica, como costo de venta, la porción que le
    corresponde a ESTA venta según el mismo % y costo real que ya se muestran en el
    Reporte final (ver _overhead_pct_promedio/_costo_directo_real)."""
    doc = frappe.get_doc("Costeo", costeo)
    overhead_pct = _overhead_pct_promedio(doc)
    if not overhead_pct:
        return None
    monto = flt(_costo_directo_real(costeo) * (overhead_pct / 100))
    if monto <= 0:
        return None

    # La cuenta de costo de ventas de cada compañía no siempre se llama igual
    # (ej. "COSTO DE VENTAS" en SUS INDUSTRIAL vs "Costo sobre ventas" en YELKE
    # TEXTILES) -- se usa la que la propia Compañía ya tiene configurada como su
    # cuenta de gastos default, en vez de buscar un nombre literal fijo que solo
    # coincidía por casualidad con el catálogo de una compañía en particular.
    costo_venta_account = frappe.get_cached_value("Company", si_doc.company, "default_expense_account") or \
        frappe.get_cached_value("Account", {"account_name": "COSTO DE VENTAS", "company": si_doc.company}, "name")
    if not costo_venta_account:
        frappe.throw(_(
            "No hay una cuenta de costo de ventas configurada para la compañía {0} "
            "(revisa 'Cuenta de gastos default' en la Compañía)."
        ).format(si_doc.company))
    overhead_account = frappe.get_cached_value(
        "Account", {"account_name": "GASTOS INDIRECTOS ABSORBIDOS", "company": si_doc.company}, "name"
    )
    if not overhead_account:
        frappe.throw(_(
            "No se encontró la cuenta 'GASTOS INDIRECTOS ABSORBIDOS' para la compañía {0}. "
            "Créala en el catálogo de cuentas (tipo Gasto, de preferencia bajo el mismo grupo "
            "que 'COSTO DE VENTAS') para poder registrar los gastos de esta factura."
        ).format(si_doc.company))
    cost_center = frappe.get_cached_value("Company", si_doc.company, "cost_center")

    je = frappe.new_doc("Journal Entry")
    je.voucher_type = "Journal Entry"
    je.company = si_doc.company
    je.posting_date = si_doc.posting_date
    je.user_remark = _("Gastos absorbidos — Factura de venta {0} ({1}% de costo directo real)").format(
        si_doc.name, round(overhead_pct, 1)
    )
    je.append("accounts", {
        "account": costo_venta_account,
        "debit_in_account_currency": monto,
        "cost_center": cost_center,
    })
    je.append("accounts", {
        "account": overhead_account,
        "credit_in_account_currency": monto,
        "cost_center": cost_center,
    })
    je.flags.ignore_permissions = True
    je.insert()
    je.submit()
    return je.name


@frappe.whitelist()
def validar_remision(name: str) -> dict:
    """Valida (submit) la remisión: libera el producto terminado del inventario, genera
    el costo de venta real, registra el flete al cliente (si se capturó) como póliza
    contable, y -- solo si la Orden de Venta queda completamente entregada (puede haber
    varias remisiones parciales) -- marca el costeo como 'Entregado'."""
    doc = frappe.get_doc("Delivery Note", name)
    if flt(doc.get("flete_costo")) > 0 and not doc.get("flete_proveedor"):
        frappe.throw(_("Indica el proveedor de paquetería del envío al cliente."))
    doc.flags.ignore_permissions = True
    doc.submit()
    je_name = None
    if doc.meta.get_field("flete_factura"):
        # Factura del transportista (borrador, con IVA y retención) -- ver api/fletes.py.
        from costeo_yelke.api import fletes

        pi = fletes.crear_factura_flete(doc.company, doc.get("flete_proveedor"), flt(doc.get("flete_costo")),
                                        fletes.cuenta_gasto_distribucion(doc.company), doc.posting_date,
                                        doc.doctype, doc.name, _("Envío al cliente"), doc.get("costeo"))
        if pi:
            frappe.db.set_value("Delivery Note", doc.name, "flete_factura", pi)
    else:
        je_name = _crear_poliza_flete_remision(doc)
        if je_name:
            frappe.db.set_value("Delivery Note", doc.name, "flete_journal_entry", je_name)
    costeo = doc.get("costeo")
    if costeo and frappe.db.exists("Costeo", costeo):
        so_name = doc.items[0].against_sales_order if doc.items else None
        per_delivered = flt(frappe.db.get_value("Sales Order", so_name, "per_delivered")) if so_name else 100
        if per_delivered >= 99.99:
            frappe.db.set_value("Costeo", costeo, "costeo_status", "Entregado")
            # Cobrado por adelantado: con la entrega ya queda completo.
            from costeo_yelke.api.cierre_proyecto import revisar
            revisar(costeo)
    return {"name": doc.name, "docstatus": doc.docstatus, "flete_journal_entry": je_name}


# =============================================================================
# FACTURAS DE COMPRA (cuentas por pagar): materiales (desde Recibo) y maquila (desde OC)
# =============================================================================

def _pinv_for(field, value):
    """Factura de compra (no cancelada) ligada a un documento origen vía Purchase Invoice Item."""
    parent = frappe.db.get_value("Purchase Invoice Item", {field: value, "docstatus": ["<", 2]}, "parent")
    if not parent:
        return None
    return frappe.db.get_value(
        "Purchase Invoice", parent,
        ["name", "docstatus", "status", "base_net_total", "grand_total", "currency", "bill_no"],
        as_dict=True,
    )


def _pos_del_costeo(costeo, sales_order=None):
    """OC del costeo (de la OV activa si hay varias), con su lote."""
    if not frappe.db.has_column("Purchase Order", "costeo"):
        return []
    campos = ["name", "is_subcontracted", "supplier", "supplier_name"]
    if frappe.db.has_column("Purchase Order", "lote_ref"):
        campos.append("lote_ref")
    pos = frappe.get_all("Purchase Order", filters={"costeo": costeo, "docstatus": ["<", 2]}, fields=campos)
    alcance = _alcance_ov(costeo, sales_order=sales_order)
    if alcance:
        pos = [p for p in pos if p.name in alcance["purchase_orders"]]
    return pos


def _scos_de_pos(pos_maquila):
    if not pos_maquila:
        return {}
    campos = ["name", "purchase_order", "supplier", "supplier_name"]
    if frappe.db.has_column("Subcontracting Order", "lote_ref"):
        campos.append("lote_ref")
    return {s.name: s for s in frappe.get_all(
        "Subcontracting Order", filters={"purchase_order": ["in", pos_maquila], "docstatus": ["<", 2]}, fields=campos)}


def _lote_de_documento(doctype, name):
    """Lote de producción de un documento (para ubicar las facturas de flete)."""
    if doctype == "Delivery Note":
        return frappe.db.get_value("Delivery Note", name, "lote_ref") if frappe.db.has_column("Delivery Note", "lote_ref") else ""
    if doctype == "Purchase Receipt":
        po = frappe.db.get_value("Purchase Receipt Item", {"parent": name}, "purchase_order")
        return (frappe.db.get_value("Purchase Order", po, "lote_ref") or "") if po and frappe.db.has_column("Purchase Order", "lote_ref") else ""
    sco = None
    if doctype == "Stock Entry":
        sco = frappe.db.get_value("Stock Entry", name, "subcontracting_order")
    elif doctype == "Subcontracting Receipt":
        sco = frappe.db.get_value("Subcontracting Receipt Item", {"parent": name}, "subcontracting_order")
    if sco and frappe.db.has_column("Subcontracting Order", "lote_ref"):
        return frappe.db.get_value("Subcontracting Order", sco, "lote_ref") or ""
    return ""


@frappe.whitelist()
def get_movimientos_produccion(costeo: str, sales_order: str = None) -> list:
    """TODOS los movimientos físicos de la producción del costeo, para la bandeja de
    Envíos: entradas de material (recibos de compra), envíos al taller, recibos del
    taller y devoluciones de sobrante -- en borrador o validados, cada uno con su
    lote. Las remisiones al cliente ya llegan en get_costeo_related."""
    pos = _pos_del_costeo(costeo, sales_order)
    out = []
    mat = {p.name: p for p in pos if not p.is_subcontracted}
    if mat:
        po_de = {}
        for r in frappe.get_all("Purchase Receipt Item", filters={"purchase_order": ["in", list(mat)]},
                                fields=["parent", "purchase_order"]):
            po_de.setdefault(r.parent, r.purchase_order)
        for pr in frappe.get_all("Purchase Receipt", filters={"name": ["in", list(po_de) or [""]], "docstatus": ["<", 2]},
                                 fields=["name", "docstatus", "posting_date", "supplier", "supplier_name", "is_return"]):
            po = mat[po_de[pr.name]]
            out.append({"tipo": "devolucion_proveedor" if pr.is_return else "entrada", "doctype": "Purchase Receipt",
                        "name": pr.name, "docstatus": pr.docstatus, "fecha": pr.posting_date,
                        "tercero": pr.supplier_name or pr.supplier, "lote_ref": po.get("lote_ref") or "",
                        "referencia": po.name})
    scos = _scos_de_pos([p.name for p in pos if p.is_subcontracted])
    if scos:
        for se in frappe.get_all("Stock Entry", filters={"subcontracting_order": ["in", list(scos)], "docstatus": ["<", 2]},
                                 fields=["name", "docstatus", "posting_date", "purpose", "subcontracting_order"]):
            sco = scos[se.subcontracting_order]
            out.append({"tipo": "envio" if se.purpose == "Send to Subcontractor" else "devolucion",
                        "doctype": "Stock Entry", "name": se.name, "docstatus": se.docstatus, "fecha": se.posting_date,
                        "tercero": sco.supplier_name or sco.supplier, "lote_ref": sco.get("lote_ref") or "",
                        "referencia": sco.name})
        sco_de = {}
        for r in frappe.get_all("Subcontracting Receipt Item", filters={"subcontracting_order": ["in", list(scos)]},
                                fields=["parent", "subcontracting_order"]):
            sco_de.setdefault(r.parent, r.subcontracting_order)
        for scr in frappe.get_all("Subcontracting Receipt", filters={"name": ["in", list(sco_de) or [""]], "docstatus": ["<", 2]},
                                  fields=["name", "docstatus", "posting_date", "supplier", "supplier_name", "is_return"]):
            sco = scos[sco_de[scr.name]]
            out.append({"tipo": "devolucion" if scr.is_return else "recibo_taller", "doctype": "Subcontracting Receipt",
                        "name": scr.name, "docstatus": scr.docstatus, "fecha": scr.posting_date,
                        "tercero": scr.supplier_name or scr.supplier, "lote_ref": sco.get("lote_ref") or "",
                        "referencia": sco.name})
    return out


@frappe.whitelist()
def get_facturas_compra(costeo: str, sales_order: str = None) -> dict:
    """Fuentes facturables de compra del costeo, con su factura si ya existe.
    Materiales → desde el Recibo de compra. Maquila → desde la OC de subcontratación.

    ``sales_order``, si se manda, es la OV activa elegida en el SPA: con un costeo de
    varias OV cada una ve solo sus propias compras (ver _alcance_ov). Con una sola OV
    se comporta igual que siempre.

    Cada renglón trae además de dónde viene, para poder agruparlo por lote en la
    bandeja de Facturas: ``lote_ref`` en materiales (el lote de la OC que se recibió)
    y ``lotes`` en maquila (la OC de un taller cubre todos los lotes que le encargaron,
    por eso es una lista)."""
    materiales, maquila = [], []
    if not frappe.db.has_column("Purchase Order", "costeo"):
        return {"materiales": materiales, "maquila": maquila}

    alcance = _alcance_ov(costeo, sales_order=sales_order)
    pos_alcance = alcance["purchase_orders"] if alcance else None
    tiene_lote = frappe.db.has_column("Purchase Order", "lote_ref")

    _f_mat = {"costeo": costeo, "is_subcontracted": 0, "docstatus": 1}
    if pos_alcance is not None:
        _f_mat["name"] = ["in", list(pos_alcance) or [""]]
    mat_pos = frappe.get_all(
        "Purchase Order", filters=_f_mat,
        fields=["name", "lote_ref"] if tiene_lote else ["name"],
    )
    lote_de_po = {p["name"]: (p.get("lote_ref") or "") for p in mat_pos}
    mat_po_names = list(lote_de_po)
    # Recibo -> lote de la(s) OC que recibió. Normalmente una sola; si un recibo
    # juntara OC de dos lotes se muestran ambos, no se inventa uno.
    lote_de_recibo = {}
    rec_names = []
    if mat_po_names:
        for r in frappe.get_all(
            "Purchase Receipt Item",
            filters={"purchase_order": ["in", mat_po_names]}, fields=["parent", "purchase_order"],
        ):
            if r.parent not in lote_de_recibo:
                rec_names.append(r.parent)
                lote_de_recibo[r.parent] = []
            lote = lote_de_po.get(r.purchase_order) or ""
            if lote and lote not in lote_de_recibo[r.parent]:
                lote_de_recibo[r.parent].append(lote)
    # Una fila por ORDEN DE COMPRA, no por recibo: la OC puede llegar en varias
    # entregas y su factura las junta todas (ver crear_factura_compra). Se factura
    # cuando ya se recibió todo -- antes la fila sale con `recibido_todo` en falso y
    # la pantalla no ofrece crearla.
    po_de_recibo = {}
    if mat_po_names:
        for r in frappe.get_all("Purchase Receipt Item", filters={"purchase_order": ["in", mat_po_names]},
                                fields=["parent", "purchase_order"]):
            po_de_recibo.setdefault(r.parent, r.purchase_order)
    por_po = {}
    for r in rec_names:
        rd = frappe.db.get_value(
            "Purchase Receipt", r,
            ["name", "supplier", "supplier_name", "base_net_total", "grand_total", "docstatus", "status"],
            as_dict=True,
        )
        if not rd or rd.docstatus != 1:
            continue
        po = po_de_recibo.get(r) or r
        fila = por_po.get(po)
        if not fila:
            est = estado_recibos_oc(po) if po != r else {"recibido_completo": True, "pendiente_recibir": 0}
            fila = por_po[po] = frappe._dict(
                name=r, supplier=rd.supplier, supplier_name=rd.supplier_name, base_net_total=0, grand_total=0,
                docstatus=1, status=rd.status, source_doctype="Purchase Receipt", purchase_order=po if po != r else None,
                recibos=[], invoice=None, lote_ref=(lote_de_recibo.get(r) or [""])[0], lotes=lote_de_recibo.get(r) or [],
                recibido_todo=est["recibido_completo"], pendiente_recibir=est["pendiente_recibir"])
            materiales.append(fila)
        fila.recibos.append(r)
        fila.name = r  # el último validado sirve de fuente para la factura
        fila.base_net_total = flt(fila.base_net_total) + flt(rd.base_net_total)
        fila.grand_total = flt(fila.grand_total) + flt(rd.grand_total)
        inv = _pinv_for("purchase_receipt", r)
        if inv and (not fila.invoice or inv.get("docstatus", 0) <= fila.invoice.get("docstatus", 0)):
            fila.invoice = inv

    _f_sub = {"costeo": costeo, "is_subcontracted": 1, "docstatus": 1}
    if pos_alcance is not None:
        _f_sub["name"] = ["in", list(pos_alcance) or [""]]
    sub_pos = frappe.get_all(
        "Purchase Order", filters=_f_sub,
        fields=["name", "supplier", "supplier_name", "base_net_total", "grand_total", "status",
                "per_received"],
        order_by="creation asc",
    )
    for p in sub_pos:
        p["source_doctype"] = "Purchase Order"
        # La factura de maquila es UNA por OC de subcontratación -- el comportamiento
        # nativo de ERPNext --, así que solo se captura cuando el taller ya devolvió
        # TODO lo que se le encargó, de todos los lotes. Hasta entonces el importe que
        # se vería sería engañoso: el precio del servicio viaja completo en una pieza
        # portadora (ver precio-pieza-portadora), de modo que con una sola pieza de
        # vuelta la OC ya muestra el total del servicio.
        p["per_received"] = flt(p.get("per_received"))
        p["recibido_todo"] = p["per_received"] >= 99.99
        # Una OC de maquila se va facturando por lo RECIBIDO (recepciones de servicio
        # que nacen de cada recibo de taller), así que puede tener varias facturas.
        facturas = _pinvs_de_oc(p["name"])
        p["invoices"] = facturas
        p["invoice"] = next((f for f in facturas if f.docstatus == 0), None) or (facturas[-1] if facturas else None)
        p["pendiente_facturar"] = _maquila_pendiente_de_facturar(p["name"])
        # Los lotes que esta OC de taller ya cubre (sus encargos). La factura es por
        # taller, no por lote: el mismo importe aparecería duplicado si se mostrara
        # dentro de cada lote.
        p["lotes"] = sorted({
            r for r in frappe.get_all(
                "Subcontracting Order",
                filters={"purchase_order": p["name"], "docstatus": ["<", 2]}, pluck="lote_ref")
            if r
        }) if frappe.db.has_column("Subcontracting Order", "lote_ref") else []
        maquila.append(p)

    # Facturas de FLETE (proveedores de paquetería) de este costeo -- se crean solas en
    # borrador al validar el documento con el envío (api/fletes.py); aquí se completan
    # con el folio del CFDI y sus adjuntos y se validan.
    fletes = []
    if frappe.db.has_column("Purchase Invoice", "flete_costeo"):
        fletes = frappe.get_all(
            "Purchase Invoice", filters={"flete_costeo": costeo, "es_factura_flete": 1, "docstatus": ["<", 2]},
            fields=["name", "supplier", "supplier_name", "base_net_total", "grand_total", "docstatus", "status",
                    "flete_origen_doctype", "flete_origen", "bill_no", "posting_date"],
            order_by="creation desc")
        for f in fletes:
            f["lote_ref"] = _lote_de_documento(f.flete_origen_doctype, f.flete_origen) if f.flete_origen else ""
    # Compras con otra razón social: la venta interna y la compra interna de cada
    # remisión / recibo interno (api/compra_intercompania.py).
    from costeo_yelke.api.compra_intercompania import facturas_internas_de_costeo

    internas = facturas_internas_de_costeo(costeo)
    if pos_alcance is not None:
        internas = [f for f in internas if f["purchase_order"] in set(pos_alcance)]
    return {"materiales": materiales, "maquila": maquila, "fletes": fletes, "internas": internas}


def _pinvs_de_oc(po):
    parents = list(dict.fromkeys(frappe.get_all(
        "Purchase Invoice Item", filters={"purchase_order": po, "docstatus": ["<", 2]},
        pluck="parent", order_by="creation asc",
    )))
    return [
        frappe.db.get_value(
            "Purchase Invoice", pi,
            ["name", "docstatus", "status", "base_net_total", "grand_total", "currency", "bill_no"], as_dict=True,
        )
        for pi in parents
    ]


def _recepciones_servicio_de_oc(po, solo_sin_facturar=False):
    """Recepciones de servicio (nacidas de recibos de taller) validadas de una OC de maquila."""
    prs = list(dict.fromkeys(frappe.get_all(
        "Purchase Receipt Item", filters={"purchase_order": po, "docstatus": 1}, pluck="parent",
    )))
    out = []
    for pr in prs:
        r = frappe.db.get_value("Purchase Receipt", pr, ["name", "per_billed", "base_net_total",
                                                          "subcontracting_receipt", "status"], as_dict=True)
        if not r or not r.subcontracting_receipt:
            continue
        if solo_sin_facturar and (flt(r.per_billed) >= 99.99 or r.status in ("Completed", "Closed")):
            continue
        out.append(r)
    return out


def _asegurar_recepciones_servicio(po):
    """Crea la recepción de servicio de los recibos de taller de esta OC que no la
    tengan (si al validar el recibo falló -- ver contabilidad.despues_de_validar_recibo_taller)."""
    from costeo_yelke.api.contabilidad import asegurar_recepcion_servicio

    scrs = list(dict.fromkeys(frappe.get_all(
        "Subcontracting Receipt Item", filters={"purchase_order": po, "docstatus": 1}, pluck="parent",
    )))
    for scr in scrs:
        if frappe.db.get_value("Subcontracting Receipt", scr, "is_return"):
            continue
        asegurar_recepcion_servicio(scr)


def _maquila_pendiente_de_facturar(po):
    return round(sum(
        flt(r.base_net_total) * (1 - flt(r.per_billed) / 100.0)
        for r in _recepciones_servicio_de_oc(po, solo_sin_facturar=True)
    ), 2)


def _tope_recibo_renglon(doc, it):
    poi = it.get("purchase_order_item")
    if not poi or doc.get("is_return"):
        return {}
    from costeo_yelke.api.contabilidad import TOLERANCIA_RECEPCION_PCT

    pedido = flt(frappe.db.get_value("Purchase Order Item", poi, "stock_qty"))
    if pedido <= 0:
        return {}
    otras = flt(frappe.db.sql("""select sum(stock_qty) from `tabPurchase Receipt Item`
        where purchase_order_item=%s and docstatus=1 and parent!=%s
          and ifnull(return_qty_from_rejected_warehouse, 0) = 0""", (poi, doc.name))[0][0])
    return {"po_stock": pedido, "po_recibido_otros": otras,
            "tope_stock": max(pedido * (1 + TOLERANCIA_RECEPCION_PCT / 100.0) - otras, 0.0),
            "tolerancia_pct": TOLERANCIA_RECEPCION_PCT}


def _borrador_factura_de_oc(po):
    """Factura de compra en borrador de una OC de materia prima (por recibo o anticipada)."""
    r = frappe.db.sql("""select pii.parent from `tabPurchase Invoice Item` pii
        left join `tabPurchase Receipt Item` pri on pri.name = pii.pr_detail
        where pii.docstatus = 0 and (pii.purchase_order = %s or pri.purchase_order = %s) limit 1""", (po, po))
    return r[0][0] if r else None


def _facturado_por_po_detail(po_details, excepto=None):
    """{po_detail: qty ya facturada (borrador o validada)} en la UDM de la OC."""
    if not po_details:
        return {}
    filas = frappe.db.sql("""select coalesce(pii.po_detail, pri.purchase_order_item) as pod, sum(pii.qty)
        from `tabPurchase Invoice Item` pii
        left join `tabPurchase Receipt Item` pri on pri.name = pii.pr_detail
        where pii.docstatus < 2 and pii.parent != %s
          and coalesce(pii.po_detail, pri.purchase_order_item) in %s
        group by pod""", (excepto or "", tuple(po_details)))
    return {r[0]: flt(r[1]) for r in filas}


def _recortar_a_no_facturado(pinv):
    """Cada renglón de la factura, a lo que su renglón de la OC todavía no tiene
    facturado: una anticipada más la factura del recibo no cobran dos veces."""
    pods = [it.get("po_detail") for it in pinv.items if it.get("po_detail")]
    ya = _facturado_por_po_detail(pods, excepto=pinv.name)
    qty_po = dict(frappe.get_all("Purchase Order Item", filters={"name": ["in", pods or [""]]},
                                 fields=["name", "qty"], as_list=True))
    # Lo aceptado en los recibos puede pasar de la OC hasta 5 %: ese es el tope.
    for r in frappe.db.sql("""select purchase_order_item, sum(qty) from `tabPurchase Receipt Item`
            where docstatus = 1 and purchase_order_item in %s
              and ifnull(return_qty_from_rejected_warehouse, 0) = 0 group by 1""", (tuple(pods) or ("",),)):
        qty_po[r[0]] = max(flt(qty_po.get(r[0])), flt(r[1]))
    usado = {}
    quedan = []
    for it in pinv.items:
        # De un recibo se factura solo lo ACEPTADO (lo rechazado se devuelve).
        if it.get("pr_detail"):
            acept = flt(frappe.db.get_value("Purchase Receipt Item", it.pr_detail, "qty"))
            ya_pr = flt(frappe.db.sql("""select sum(qty) from `tabPurchase Invoice Item`
                where pr_detail = %s and docstatus < 2 and parent != %s""", (it.pr_detail, pinv.name or ""))[0][0])
            # Exactamente lo aceptado que falta facturar: ERPNext resta la devolución
            # del RECHAZADO como si fuera de lo aceptado, y facturaba de menos.
            if abs(flt(it.qty) - (acept - ya_pr)) > 1e-6:
                it.qty = max(acept - ya_pr, 0)
                if it.get("received_qty") is not None:
                    it.received_qty = it.qty
            if it.qty <= 1e-6:
                continue
        pod = it.get("po_detail")
        if pod and pod in qty_po:
            libre = flt(qty_po[pod]) - ya.get(pod, 0) - usado.get(pod, 0)
            if libre <= 1e-6:
                continue
            if flt(it.qty) > libre + 1e-6:
                it.qty = libre
                if it.get("received_qty") is not None:
                    it.received_qty = libre
            usado[pod] = usado.get(pod, 0) + flt(it.qty)
        quedan.append(it)
    if not quedan:
        frappe.throw(_("Ya está facturado todo lo de esta orden."))
    pinv.set("items", quedan)
    for i, it in enumerate(pinv.items, 1):
        it.idx = i
    pinv.run_method("calculate_taxes_and_totals")


def facturacion_oc(po):
    """Facturación de una OC de materia prima para el paso Factura del lote: facturas,
    recibos sin facturar, lo que falta facturar (en UDM de la OC) y si ya está todo."""
    items = frappe.get_all("Purchase Order Item", filters={"parent": po}, fields=["name", "qty", "received_qty"])
    ya = _facturado_por_po_detail([i.name for i in items])
    validado = {}
    for r in frappe.db.sql("""select coalesce(pii.po_detail, pri.purchase_order_item), sum(pii.qty)
            from `tabPurchase Invoice Item` pii left join `tabPurchase Receipt Item` pri on pri.name = pii.pr_detail
            where pii.docstatus = 1 and coalesce(pii.po_detail, pri.purchase_order_item) in %s
            group by 1""", (tuple(i.name for i in items) or ("",),)):
        validado[r[0]] = flt(r[1])
    from costeo_yelke.api.contabilidad import TOLERANCIA_RECEPCION_PCT

    aceptado = {r[0]: flt(r[1]) for r in frappe.db.sql("""select purchase_order_item, sum(qty)
        from `tabPurchase Receipt Item` where docstatus = 1 and purchase_order_item in %s
          and ifnull(return_qty_from_rejected_warehouse, 0) = 0 group by 1""",
        (tuple(i.name for i in items) or ("",),))}

    def objetivo(i):
        # Se factura lo ACEPTADO cuando ya llegó dentro de la tolerancia (±5 %); si
        # todavía falta material, lo de la OC.
        rec = aceptado.get(i.name, 0)
        return rec if rec >= flt(i.qty) * (1 - TOLERANCIA_RECEPCION_PCT / 100.0) - 1e-6 else max(flt(i.qty), rec)

    por_facturar = sum(max(objetivo(i) - ya.get(i.name, 0), 0) for i in items)
    recibido_sin_facturar = sum(max(aceptado.get(i.name, 0) - ya.get(i.name, 0), 0) for i in items)
    facturas = frappe.db.sql("""select distinct pi.name, pi.docstatus, pi.grand_total, pi.bill_no,
            (select count(*) from `tabPurchase Invoice Item` x where x.parent = pi.name and ifnull(x.purchase_receipt, '') = '') > 0 as anticipada
        from `tabPurchase Invoice` pi join `tabPurchase Invoice Item` pii on pii.parent = pi.name
        left join `tabPurchase Receipt Item` pri on pri.name = pii.pr_detail
        where pi.docstatus < 2 and (pii.purchase_order = %s or pri.purchase_order = %s)
        order by pi.creation""", (po, po), as_dict=True)
    recibos = []
    if recibido_sin_facturar > 1e-6:
        for r in _recibos_de("Purchase Receipt", "purchase_order", po):
            if r["docstatus"] == 1 and flt(frappe.db.get_value("Purchase Receipt", r["name"], "per_billed")) < 99.99:
                recibos.append(r)
    completa = bool(facturas) and por_facturar <= 1e-6 and all(f.docstatus == 1 for f in facturas)
    return {
        "facturas": facturas,
        "borrador": next((f.name for f in facturas if f.docstatus == 0), None),
        "recibos_sin_facturar": recibos,
        "por_facturar": round(por_facturar, 6),
        "sin_recibir_por_facturar": round(max(por_facturar - recibido_sin_facturar, 0), 6),
        "completa": completa,
        "facturado_validado": round(sum(validado.values()), 6),
    }


def _factura_de_recepciones(prs):
    """La factura de compra (la más reciente, borrador o validada) que toma alguna de
    estas recepciones, o None. ``{"name", "docstatus"}``."""
    if not prs:
        return None
    padres = frappe.get_all("Purchase Invoice Item", filters={"purchase_receipt": ["in", list(prs)], "docstatus": ["<", 2]},
                            pluck="parent")
    if not padres:
        return None
    r = frappe.get_all("Purchase Invoice", filters={"name": ["in", padres]}, fields=["name", "docstatus"],
                       order_by="docstatus desc, creation desc", limit=1)
    return r[0] if r else None


def _estado_factura_sco(sco, po, cache_po):
    """¿La maquila de este encargo ya está facturada? Se mira la recepción de servicio
    de cada recibo de taller validado: con importe, facturada al 100%; en $0 (pieza
    que no carga el precio, ver precio-pieza-portadora) no hay nada que facturar de
    ella, y cuenta como facturada cuando su OC ya no tiene maquila pendiente.
    Regresa ``(facturado, factura)``."""
    scrs = frappe.get_all("Subcontracting Receipt Item", filters={"subcontracting_order": sco, "docstatus": 1},
                          pluck="parent")
    prs = frappe.get_all("Purchase Receipt", filters={"subcontracting_receipt": ["in", list(set(scrs)) or [""]],
                                                      "docstatus": 1},
                         fields=["name", "grand_total", "per_billed"]) if scrs else []
    if not prs:
        return False, None
    if po not in cache_po:
        cache_po[po] = (_maquila_pendiente_de_facturar(po),
                        any(f.docstatus == 1 for f in _pinvs_de_oc(po)))
    pendiente_po, hay_factura_po = cache_po[po]
    facturado = all(
        (flt(r.per_billed) >= 99.99) if flt(r.grand_total) > 0 else (pendiente_po <= 0.005 and hay_factura_po)
        for r in prs)
    return facturado, _factura_de_recepciones([r.name for r in prs if flt(r.grand_total) > 0])


@frappe.whitelist()
def crear_factura_compra(source_doctype: str, source_name: str, modo: str = None) -> dict:
    """Crea una Factura de Compra (Purchase Invoice) en borrador desde un Recibo de compra
    (materiales) o una OC de subcontratación (maquila).

    Materia prima, ``modo``:
      - "todos" (por omisión): UNA factura con todos los recibos validados de la OC que
        aún no se facturan (aunque todavía falte material por llegar).
      - "recibo": la factura de ESE recibo solamente (el proveedor factura cada entrega).
      - "anticipada": desde la OC (``source_doctype`` = Purchase Order), ANTES de recibir:
        el proveedor manda el CFDI primero y el material después. No mueve inventario;
        el recibo que llegue después se cruza con ella por la OC.
    En los tres casos nunca se factura dos veces lo mismo: cada renglón se recorta a lo
    que la OC todavía no tiene facturado (_recortar_a_no_facturado)."""
    requiere_vista("facturas")
    field = "purchase_receipt" if source_doctype == "Purchase Receipt" else "purchase_order"

    # Factura ANTICIPADA de materia prima: desde la OC, antes del material.
    if source_doctype == "Purchase Order" and modo == "anticipada":
        if frappe.db.get_value("Purchase Order", source_name, "is_subcontracted"):
            frappe.throw(_("La factura anticipada es para órdenes de materia prima."))
        if frappe.db.get_value("Purchase Order", source_name, "docstatus") != 1:
            frappe.throw(_("Valida la orden de compra primero."))
        borrador = _borrador_factura_de_oc(source_name)
        if borrador:
            return {"name": borrador}
        from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice as _po_a_pi

        pinv = _po_a_pi(source_name)
        pinv.update_stock = 0
        _recortar_a_no_facturado(pinv)
        pinv.flags.ignore_permissions = True
        pinv.flags.ignore_mandatory = True
        pinv.insert()
        pinv.add_comment("Comment", _("Factura anticipada: se registra antes de recibir el material."))
        return {"name": pinv.name, "docstatus": pinv.docstatus}

    # Recibo INTERNO (compra con otra razón social): su factura es la compra interna,
    # ligada a la factura de venta interna (api/compra_intercompania.py).
    if source_doctype == "Purchase Receipt" and frappe.db.has_column("Purchase Receipt", "oc_origen") \
            and frappe.db.get_value("Purchase Receipt", source_name, "oc_origen"):
        from costeo_yelke.api.compra_intercompania import crear_factura_compra_interna

        return crear_factura_compra_interna(source_name)

    # Maquila: se factura lo RECIBIDO, encadenando sus recepciones de servicio aún no
    # facturadas en una sola factura (mapeo nativo recepción -> factura). Una OC sin
    # recepciones de servicio (datos anteriores a este flujo) sigue facturándose desde
    # la OC como antes.
    if source_doctype == "Purchase Order" and frappe.db.get_value("Purchase Order", source_name, "is_subcontracted"):
        borrador = frappe.db.get_value(
            "Purchase Invoice Item", {"purchase_order": source_name, "docstatus": 0}, "parent")
        if borrador:
            return {"name": borrador}
        _asegurar_recepciones_servicio(source_name)
        pendientes = _recepciones_servicio_de_oc(source_name, solo_sin_facturar=True)
        if pendientes:
            from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice as _pr_a_pi
            pinv = None
            for r in pendientes:
                pinv = _pr_a_pi(r.name, target_doc=pinv)
            pinv.flags.ignore_permissions = True
            pinv.flags.ignore_mandatory = True
            pinv.insert()
            return {"name": pinv.name, "docstatus": pinv.docstatus}
        if _recepciones_servicio_de_oc(source_name):
            # Ya hay recepciones y todas están facturadas: no hay nada nuevo que facturar.
            facturas = _pinvs_de_oc(source_name)
            if facturas:
                return {"name": facturas[-1].name, "docstatus": facturas[-1].docstatus}

    # Materia prima recibida en VARIAS entregas: una factura junta todos los recibos
    # validados de la OC que aún no se facturan (mapeo nativo recibo -> factura,
    # encadenado). Un borrador abierto de cualquiera de ellos se reutiliza.
    if source_doctype == "Purchase Receipt":
        po = frappe.db.get_value("Purchase Receipt Item", {"parent": source_name}, "purchase_order")
        if po:
            est = estado_recibos_oc(po)
            recibos = [r["name"] for r in est["receipts"] if r["docstatus"] == 1]
            ya = frappe.db.get_value("Purchase Invoice Item", {"purchase_receipt": ["in", recibos or [""]],
                                                               "docstatus": ["<", 2]}, "parent")
            # Ya no se espera a que llegue todo (2026-12-09): se puede facturar cada
            # entrega o juntar las que haya. Un borrador abierto de la OC se reutiliza.
            borrador = _borrador_factura_de_oc(po)
            if borrador:
                return {"name": borrador}
            sin_facturar = [r for r in recibos if flt(frappe.db.get_value("Purchase Receipt", r, "per_billed")) < 100]
            if modo == "recibo":
                sin_facturar = [r for r in sin_facturar if r == source_name]
            if sin_facturar:
                from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice as _pr_a_pi
                pinv = None
                for r in sin_facturar:
                    pinv = _pr_a_pi(r, target_doc=pinv)
                _recortar_a_no_facturado(pinv)
                pinv.flags.ignore_permissions = True
                pinv.flags.ignore_mandatory = True
                pinv.insert()
                return {"name": pinv.name, "docstatus": pinv.docstatus}
            if ya:
                return {"name": ya}
            frappe.throw(_("No hay recibos de esta orden pendientes de facturar."))

    existing = frappe.db.get_value("Purchase Invoice Item", {field: source_name, "docstatus": ["<", 2]}, "parent")
    if existing:
        return {"name": existing}

    if source_doctype == "Purchase Receipt":
        from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
    else:
        from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice

    pinv = make_purchase_invoice(source_name)
    pinv.flags.ignore_permissions = True
    pinv.flags.ignore_mandatory = True
    pinv.insert()
    return {"name": pinv.name, "docstatus": pinv.docstatus}


@frappe.whitelist()
def get_factura_compra(name: str) -> dict:
    """Detalle de una factura de compra para la vista editable."""
    doc = frappe.get_doc("Purchase Invoice", name)
    return {
        "name": doc.name,
        "docstatus": doc.docstatus,
        "status": doc.status,
        "supplier": doc.supplier,
        "supplier_name": doc.supplier_name,
        "posting_date": str(doc.posting_date) if doc.posting_date else "",
        "due_date": str(doc.due_date) if doc.due_date else "",
        "bill_no": doc.bill_no or "",
        "bill_date": str(doc.bill_date) if doc.bill_date else "",
        "payment_terms_template": doc.payment_terms_template,
        "tc_name": doc.tc_name,
        "base_net_total": doc.base_net_total,
        "net_total": doc.net_total,
        "grand_total": doc.grand_total,
        "base_grand_total": doc.base_grand_total,
        "currency": doc.currency,
        "company": doc.company,
        "company_currency": _moneda_compania(doc.company),
        "conversion_rate": flt(doc.conversion_rate) or 1.0,
        "es_factura_flete": cint(doc.get("es_factura_flete")),
        "flete_origen_doctype": doc.get("flete_origen_doctype") or "",
        "flete_origen": doc.get("flete_origen") or "",
        # Flete que cobra el mismo proveedor (heredado del recibo): su IVA se ajusta
        # aquí contra el CFDI (fletes.ajustar_iva_flete).
        "flete_importe": next((flt(t.tax_amount) for t in (doc.get("taxes") or [])
                               if t.description == FLETE_DESCRIPTION and t.category != "Valuation"), 0),
        # Lo que la factura trae de verdad (una creada antes de la casilla puede tenerla
        # marcada sin el renglón); al guardar, ajustar_iva_flete lo pone o lo quita.
        "flete_cobra_iva": 1 if any(t.description == "IVA del flete" for t in (doc.get("taxes") or [])) else 0,
        "flete_iva": next((flt(t.tax_amount) for t in (doc.get("taxes") or [])
                           if t.description == "IVA del flete"), 0),
        "sin_alta_sat": cint(frappe.db.get_value("Supplier", doc.supplier, "sin_alta_sat"))
                        if frappe.db.has_column("Supplier", "sin_alta_sat") else 0,
        # Archivos de la factura (patch v0_2_58): el PDF es obligatorio para validar.
        "archivos_factura": frappe.db.has_column("Purchase Invoice", "factura_pdf"),
        "factura_pdf": doc.get("factura_pdf") or "",
        "factura_xml": doc.get("factura_xml") or "",
        "items": [
            {"item_code": r.item_code, "item_name": r.item_name, "qty": r.qty, "uom": r.uom, "rate": r.rate, "amount": r.amount}
            for r in (doc.items or [])
        ],
    }


@frappe.whitelist()
def actualizar_factura_compra(name: str, posting_date=None, due_date=None, bill_no=None, bill_date=None,
                              payment_terms_template=None, tc_name=None, conversion_rate=None,
                              flete_cobra_iva=None) -> dict:
    """Actualiza los datos manuales de una factura de compra en borrador."""
    requiere_vista("facturas")
    doc = frappe.get_doc("Purchase Invoice", name)
    if doc.docstatus != 0:
        frappe.throw(_("La factura ya está validada; no se puede editar."))
    if posting_date:
        doc.set_posting_time = 1
        doc.posting_date = posting_date
    if bill_no is not None:
        doc.bill_no = bill_no or None
    if bill_date:
        doc.bill_date = bill_date
    _poner_plantilla_pago(doc, payment_terms_template)
    # Con condiciones de pago el vencimiento sale de ellas y de la fecha de factura;
    # a mano solo sin plantilla (igual que en la factura de venta).
    if doc.payment_terms_template:
        _vencimiento_desde_condicion(doc)
    elif due_date:
        doc.due_date = due_date
    doc.tc_name = tc_name or None
    doc.terms = resolver_terminos(tc_name)
    # Factura en moneda extranjera: el tipo de cambio que vale es el de la factura
    # (el del DOF de su fecha), capturado a mano.
    if doc.currency != _moneda_compania(doc.company) and flt(conversion_rate) > 0:
        doc.conversion_rate = flt(conversion_rate)
    if flete_cobra_iva is not None and doc.meta.has_field("flete_cobra_iva"):
        doc.flete_cobra_iva = 1 if cint(flete_cobra_iva) else 0
    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


@frappe.whitelist()
def dashboard_metrics(company=None) -> dict:
    """Compatibilidad: las mismas llaves de antes, calculadas ahora por
    api/tablero.get_tablero (solo lo validado, margen ponderado, cobrado contra el
    total redondeado, sin plantillas...; ver el docstring de ese módulo). Sin periodo:
    todo el historial, como antes."""
    from costeo_yelke.api.tablero import get_tablero

    t = get_tablero(company=company, periodo="todo")
    v, c, p = t["ventas"], t["compras"], t["produccion"]
    return {
        "total_costeos": t["costeos"]["total"],
        "costeos_por_estado": {e["etapa"]: e["n"] for e in t["costeos"]["etapas"]},
        "valor_cotizado": v["cotizado"],
        "valor_vendido": v["vendido"],
        "valor_facturado": v["facturado"],
        "valor_cobrado": v["cobrado"],
        "compras_mp": c["material"],
        "gasto_maquila": c["maquila"],
        "prendas_vendidas": v["prendas"],
        "margen_prom": v["margen"] or 0.0,
        "produccion": {"total": p["total"], "recibidas": p["completas"], "pendientes": p["total"] - p["completas"]},
        "top_clientes": [{"customer": f["nombre"], "monto": f["monto"], "ordenes": f["n"]} for f in t["clientes"]["filas"]],
        "talleres": [{"supplier": f["clave"], "supplier_name": f["nombre"], "monto": f["monto"], "ordenes": f["n"]}
                     for f in t["talleres"]["filas"]],
        "facturado_mes": [{"mes": m["mes"], "monto": m["facturado"]} for m in t["serie"]],
        "moneda": t["moneda"],
        "usuario": frappe.utils.get_fullname(frappe.session.user),
    }


@frappe.whitelist()
def crear_boms(costeo: str) -> dict:
    """Wrapper para la creación de BOMs server-side (llama a la lógica existente)."""
    # La lógica completa de BOMs vive en costeo.py; aquí se expone como endpoint del SPA.
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _build_stage_subcontracting_rows,
        _as_dict,
    )
    # Por ahora solo confirmamos que el documento existe.
    frappe.get_doc("Costeo", costeo)
    return {"ok": True, "message": "Usa los botones del formulario Costeo en el Desk para crear BOMs."}


@frappe.whitelist()
def delete_costeo(name: str) -> dict:
    """Elimina un Costeo (y sus tablas hijas en cascada)."""
    frappe.delete_doc("Costeo", name, force=True, ignore_permissions=False)
    return {"ok": True, "deleted": name}


@frappe.whitelist()
def delete_quotation(name: str) -> dict:
    """Elimina una cotización -- mismo mecanismo estándar de Frappe que usa el botón
    Eliminar de ERPNext Desk (frappe.delete_doc), así que hereda automáticamente los
    mismos permisos y validaciones: truena igual que en Desk si el usuario no tiene
    permiso de borrado o si la cotización está validada (submitted) y no se puede
    eliminar sin cancelarla primero."""
    requiere_vista("cotizar")  # accesos por vista
    frappe.delete_doc("Quotation", name, force=True, ignore_permissions=False)
    return {"ok": True, "deleted": name}


@frappe.whitelist()
def delete_sales_order(name: str) -> dict:
    """Elimina una Orden de Venta -- mismo mecanismo estándar de Frappe que usa el
    botón Eliminar de ERPNext Desk, con los mismos permisos y validaciones heredados
    (truena si está validada/tiene documentos ligados sin cancelar primero)."""
    requiere_vista("vender")  # accesos por vista
    frappe.delete_doc("Sales Order", name, force=True, ignore_permissions=False)
    return {"ok": True, "deleted": name}


def _precio_acordado_price_list():
    return frappe.db.get_single_value("Selling Settings", "selling_price_list") or "Standard Selling"


def _precio_acordado_vigente(item_code, customer):
    """Precio acordado (Item Price con cliente) más reciente para ese artículo, y si
    sigue vigente hoy -- fijado desde "Fijar Precio" en la Cotización
    (item_api.crear_precio_acordado). Solo cuenta si ya lo validó un CEO -- mientras
    esté en borrador (recién capturado o editado, pendiente de aprobación) se trata
    igual que si no existiera ningún precio acordado."""
    filters = {"item_code": item_code, "customer": customer, "price_list": _precio_acordado_price_list()}
    if frappe.db.has_column("Item Price", "precio_acordado_validado"):
        filters["precio_acordado_validado"] = 1
    row = frappe.db.get_value(
        "Item Price", filters, ["price_list_rate", "valid_upto"], as_dict=True, order_by="valid_upto desc",
    )
    if not row:
        return None
    row["vigente"] = not row.valid_upto or getdate(row.valid_upto) >= getdate(nowdate())
    return row


def _ultimo_precio_venta(item_code, customer):
    """Último precio con el que se le vendió ese artículo a ese cliente: el renglón de
    la Orden de Venta validada más reciente. None si nunca se le ha vendido."""
    r = frappe.db.sql(
        """select soi.rate from `tabSales Order Item` soi
           join `tabSales Order` so on so.name = soi.parent
           where so.docstatus = 1 and so.customer = %s and soi.item_code = %s
           order by so.transaction_date desc, so.creation desc, soi.idx asc limit 1""",
        (customer, item_code),
    )
    return flt(r[0][0]) if r else None


def _precio_nueva_ov(item_code, customer, respaldo):
    """Precio de un artículo en una OV nueva de pedido recurrente: manda el precio
    acordado (validado) si existe; si no, el último precio con que se le vendió al
    cliente; y si tampoco hay, el de la OV base (``respaldo``)."""
    acordado = _precio_acordado_vigente(item_code, customer)
    if acordado:
        return {"rate": flt(acordado.price_list_rate), "origen": "acordado", "tiene_precio_acordado": True,
                "vigente": bool(acordado.vigente), "valid_upto": acordado.valid_upto}
    ultimo = _ultimo_precio_venta(item_code, customer)
    return {"rate": ultimo if ultimo is not None else flt(respaldo), "origen": "ultimo", "tiene_precio_acordado": False,
            "vigente": True, "valid_upto": None}


@frappe.whitelist()
def get_precio_acordado_status(sales_order: str) -> dict:
    """Precios con los que saldría una OV nueva basada en esta -- para "Generar nueva
    OV" en el SPA (mismo criterio que generar_replica_ov revalida del lado servidor).

    El precio acordado tiene prioridad; un artículo sin precio acordado ya no bloquea:
    toma el último precio con que se le vendió al cliente. Lo único que bloquea es un
    precio acordado VENCIDO, salvo para quien puede aprobar precios."""
    from costeo_yelke.roles import puede_aprobar_precios

    so = frappe.get_doc("Sales Order", sales_order)
    items = []
    for it in so.items:
        items.append({"item_code": it.item_code, "item_name": it.item_name, "qty": flt(it.qty),
                      **_precio_nueva_ov(it.item_code, so.customer, it.rate)})
    vencido = any(i["tiene_precio_acordado"] and not i["vigente"] for i in items)
    return {
        "items": items,
        "puede_generar": bool(items) and not vencido,
        "vencido": vencido,
        "es_ceo": puede_aprobar_precios(),
    }


@frappe.whitelist()
def generar_replica_ov(sales_order: str, items) -> dict:
    """Crea una Orden de Venta nueva reusando los mismos artículos de una OV existente
    del mismo cliente -- salta Costear/Cotizar para un pedido recurrente. El precio de
    cada artículo lo decide el servidor (_precio_nueva_ov): el acordado si existe, si
    no el último con que se le vendió. Un precio acordado vencido solo lo puede usar
    quien aprueba precios (no se borra ni se modifica, solo se autoriza generar con él)."""
    requiere_vista("vender")  # accesos por vista
    from costeo_yelke.roles import puede_aprobar_precios

    if isinstance(items, str):
        items = json.loads(items)
    if not items:
        frappe.throw(_("Agrega al menos un artículo."))

    so = frappe.get_doc("Sales Order", sales_order)
    puede_vencido = puede_aprobar_precios()
    rate_base = {it.item_code: it.rate for it in so.items}

    precios = {}
    for it in items:
        p = _precio_nueva_ov(it["item_code"], so.customer, rate_base.get(it["item_code"], it.get("rate")))
        if p["tiene_precio_acordado"] and not p["vigente"] and not puede_vencido:
            frappe.throw(_(
                "El precio acordado de {0} venció el {1}. Alguien que apruebe precios debe generar esta OV, o vuelve a fijarlo desde la cotización."
            ).format(it["item_code"], formatdate(p["valid_upto"])))
        precios[it["item_code"]] = p["rate"]

    new_so = frappe.new_doc("Sales Order")
    new_so.customer = so.customer
    new_so.company = so.company
    new_so.transaction_date = nowdate()
    new_so.delivery_date = add_days(nowdate(), 15)
    if frappe.db.has_column("Sales Order", "costeo"):
        new_so.costeo = so.get("costeo")
    for it in items:
        new_so.append("items", {
            "item_code": it["item_code"],
            "qty": flt(it.get("qty")) or 1,
            "rate": precios[it["item_code"]],
        })
    new_so.flags.ignore_permissions = True
    new_so.insert()
    frappe.db.commit()
    return {"name": new_so.name}


@frappe.whitelist()
def eliminar_orden_y_costeo(orden_venta_id: str) -> dict:
    """Elimina una Orden de Venta ya cancelada junto con su Costeo relacionado.

    Usado por el botón "Eliminar por Costeo" del Client Script en Sales Order,
    que solo se muestra cuando la orden ya está cancelada — se revalida aquí
    porque nunca hay que confiar en el estado que reporta el cliente.
    """
    so = frappe.get_doc("Sales Order", orden_venta_id)
    if so.docstatus != 2:
        frappe.throw(_("Solo se puede eliminar una Orden de Venta que ya esté cancelada."))

    costeo_name = so.get("costeo")

    frappe.delete_doc("Sales Order", orden_venta_id, force=True, ignore_permissions=False)

    if costeo_name and frappe.db.exists("Costeo", costeo_name):
        frappe.delete_doc("Costeo", costeo_name, force=True, ignore_permissions=False)

    frappe.db.commit()
    return {"ok": True, "deleted_sales_order": orden_venta_id, "deleted_costeo": costeo_name}


@frappe.whitelist()
def duplicate_costeo(name: str) -> dict:
    """Crea una copia del Costeo con estatus Borrador."""
    original = frappe.get_doc("Costeo", name)
    copy = frappe.copy_doc(original)
    copy.costeo_status = "Borrador"
    # El reparto en lotes sale de la producción del original (Preparación); la copia
    # arma el suyo. Si se quedaba, un lote del original que el nuevo no use seguía vivo.
    copy.set("tabla_lotes_costeo", [])
    copy.fecha = copy.posting_date = nowdate()
    copy.insert(ignore_permissions=False)
    frappe.db.commit()
    return {"ok": True, "name": copy.name}


@frappe.whitelist()
def get_item_price(item_code, price_list=None):
    """Returns price of an item from a given (or default) price list."""
    if not price_list:
        price_list = frappe.db.get_default("buying_price_list") or "Compra estandar"
    price = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": price_list},
        "price_list_rate",
    )
    currency = frappe.db.get_value("Price List", price_list, "currency") or "MXN"
    return {"price": float(price or 0), "currency": currency, "price_list": price_list}


@frappe.whitelist()
def servicios_de_proveedor(supplier: str) -> list:
    """Servicios (grupo Servicios) registrados a ese proveedor: los que tiene en su
    lista de precios de COMPRA (mismo criterio que proveedores_para_item) o en la
    tabla de proveedores del artículo. Para filtrar el buscador de servicios del
    paso cuando ya se eligió el taller en Costear."""
    if not supplier:
        return []
    por_precio = frappe.get_all("Item Price", filters={"supplier": supplier, "buying": 1}, pluck="item_code")
    por_proveedor = frappe.get_all("Item Supplier", filters={"supplier": supplier, "parenttype": "Item"}, pluck="parent")
    codigos = list(dict.fromkeys([*por_precio, *por_proveedor]))
    if not codigos:
        return []
    return frappe.get_all("Item", filters={"name": ["in", codigos], "item_group": "Servicios", "disabled": 0},
                          pluck="name", order_by="name asc")


@frappe.whitelist()
def proveedores_para_item(item_code):
    """Proveedores que tienen este ítem en su lista de precios de COMPRA (Item Price buying),
    con su precio. Sirve para filtrar el proveedor y auto-rellenar el precio en el costeo."""
    rows = frappe.get_all(
        "Item Price",
        filters={"item_code": item_code, "buying": 1, "supplier": ["is", "set"]},
        fields=["supplier", "price_list_rate", "price_list", "currency", "valid_from", "modified"],
        order_by="valid_from desc, modified desc",
    )
    out = {}
    for r in rows:
        if r.supplier in out:
            continue  # nos quedamos con el más reciente por proveedor
        out[r.supplier] = {
            "supplier": r.supplier,
            "supplier_name": frappe.db.get_value("Supplier", r.supplier, "supplier_name") or r.supplier,
            "rate": float(r.price_list_rate or 0),
            "price_list": r.price_list,
            "currency": r.currency or "MXN",
        }
    return list(out.values())


def _stage_sort_key_int(e):
    """Sort stage rows numerically when possible, then alphabetically."""
    try:
        return (0, int(e.etapa or 0))
    except (ValueError, TypeError):
        return (1, str(e.etapa or ""))


def _match_material_stage(mat_etapa_value, etapas_of_product):
    """A qué etapa corresponde un material, dado el valor libre que trae en su
    campo 'etapa' -- puede ser un stage_id (dato nuevo, capturado desde el
    selector de 'Preparar Manufactura') o un número de etapa legado (dato de
    antes de que existiera stage_id). Se intenta primero como stage_id porque es
    inequívoco; el número solo sirve de respaldo para costeos viejos."""
    if not mat_etapa_value:
        return None
    for e in etapas_of_product:
        if e.get("stage_id") and e.get("stage_id") == mat_etapa_value:
            return e
    for e in etapas_of_product:
        if str(e.get("etapa") or "") == str(mat_etapa_value):
            return e
    return None


def _split_materials_by_stage(mats, etapas_of_product, splits_all):
    """Reparte cada materia prima entre las etapas que la consumen.

    ``splits_all`` es Costeo.tabla_materiales_etapa completa (filas cuyo stage_id no
    corresponda a ninguna de ``etapas_of_product`` se ignoran, así que es seguro
    mandarla sin filtrar por producto). Regresa (por_etapa, sin_etapa) donde cada
    elemento es una tupla ``(fila_de_material, qty_por_pieza)``:

    - por_etapa: {stage_id: [(mat, qty), ...]} -- lo que consume esa etapa física.
    - sin_etapa: [(mat, qty), ...] -- material que no quedó atribuido a ninguna
      etapa; el caller lo mete en la(s) etapa(s) raíz, como siempre.

    Un material con filas propias en ``splits_all`` usa ESAS cantidades (puede
    aparecer en varias etapas a la vez, ej. 4 de cinta reflejante = 2 en la manga +
    2 en el frente). Un material SIN filas ahí -- o cuyas filas quedaron todas
    inválidas (cantidad 0, o etapa borrada) -- cae al comportamiento de siempre:
    se atribuye COMPLETO a la única etapa de su campo escalar 'etapa'. Por eso los
    costeos ya capturados dan exactamente el mismo BOM que antes de este cambio."""
    splits_by_material = {}
    for row in splits_all or []:
        mid = row.get("material_id")
        sid = row.get("stage_id")
        if mid and sid:
            splits_by_material.setdefault(mid, []).append(row)

    stage_keys = {e.get("stage_id") for e in etapas_of_product if e.get("stage_id")}

    por_etapa, sin_etapa = {}, []
    for mat in mats:
        # supplier_qty es el total a comprar (consumo x piezas); solo sirve de
        # respaldo para costeos viejos que nunca capturaron internal_qty.
        base_qty = float(mat.internal_qty or mat.supplier_qty or 1)

        asignado = [
            (row.get("stage_id"), float(row.get("qty") or 0))
            for row in splits_by_material.get(mat.get("material_id") or "", [])
            if row.get("stage_id") in stage_keys and float(row.get("qty") or 0) > 0
        ]
        if asignado:
            for stage_id, qty in asignado:
                por_etapa.setdefault(stage_id, []).append((mat, qty))
            continue

        matched = _match_material_stage(mat.etapa, etapas_of_product)
        if matched:
            mk = matched.get("stage_id") or matched.get("name") or matched.get("etapa")
            por_etapa.setdefault(mk, []).append((mat, base_qty))
        else:
            sin_etapa.append((mat, base_qty))
    return por_etapa, sin_etapa


def _repair_stale_bom_no(bom_name, company, mantener_vacio=None):
    """Si este BOM ya existía de un intento anterior que falló A MEDIAS (ej. el BOM
    de la pieza que recibe como insumo no se había podido crear todavía), su fila
    de esa pieza quedó con 'bom_no' vacío -- crear_boms_spa solo lo llena al
    momento de armar el BOM, y si esa pieza aún no existía, se queda así para
    siempre aunque su BOM se termine creando después en un reintento posterior.

    Consecuencia real (no cosmética): la explosión multinivel de materiales del
    Production Plan (y por lo tanto la Solicitud de Materiales) se corta justo en
    esa fila -- cualquier materia prima que esté MÁS ARRIBA en la cadena nunca se
    cuenta, sin ningún aviso.

    Esta función se llama cada vez que crear_boms_spa encuentra un BOM que YA
    existe (se iba a saltar sin más): completa la(s) fila(s) que ahora sí tienen
    su BOM disponible y recalcula la explosión. Como las operaciones se procesan
    en orden topológico (raíz primero), una sola corrida repara toda la cadena de
    abajo hacia arriba.

    ``mantener_vacio`` (set de item_code, opcional): filas que NO hay que tocar
    aunque su BOM ya exista -- son las que crear_boms_spa dejó sin bom_no A
    PROPÓSITO por ser un vínculo "recibe de" redundante (ver
    _resolve_production_operations, upstream_redundantes): si esta función las
    "reparara", volvería a contar de más la materia prima compartida entre varios
    caminos en paralelo, justo lo que ese diseño evita."""
    bom = frappe.get_doc("BOM", bom_name)
    tocado = False
    for row in bom.items:
        if row.bom_no or not row.item_code or row.do_not_explode:
            continue
        if mantener_vacio and row.item_code in mantener_vacio:
            continue
        up_bom = frappe.db.get_value(
            "BOM", {"item": row.item_code, "is_active": 1, "docstatus": 1, "company": company}, "name",
        )
        if up_bom:
            row.db_set("bom_no", up_bom, update_modified=False)
            tocado = True
    if tocado:
        bom.update_exploded_items(save=True)
        frappe.db.commit()


def _splits_por_pieza(doc):
    """{(material_id, pieza): qty} de Costeo Material Etapa -- atribución EXPLÍCITA de
    una materia prima a una pieza concreta (ej. "de los 1.45 m de gabardina, 0.40 son
    del frente"). El campo `subensamblaje` es opcional: mientras no exista o venga
    vacío, el reparto entre piezas es automático (ver _materiales_por_pieza)."""
    out = {}
    for row in (doc.get("tabla_materiales_etapa") or []):
        pieza = (row.get("subensamblaje") or "").strip()
        mid = row.get("material_id")
        if pieza and mid and flt(row.get("qty")) > 0:
            out[(mid, pieza)] = out.get((mid, pieza), 0.0) + flt(row.get("qty"))
    return out


def _materiales_por_pieza(stage_mats, salidas, splits_pieza):
    """Reparte la materia prima de una etapa entre las PIEZAS que esa etapa produce.

    Regresa ``{pieza: {item_code: qty por UNIDAD de esa pieza}}`` -- por unidad porque
    el BOM de una pieza se arma para cantidad 1, y la prenda ya multiplica por
    ``cantidad_por_prenda`` en el BOM del producto terminado.

    Con atribución explícita se usa esa cantidad (capturada como total por prenda, así
    que se divide entre las unidades que lleva la prenda). Sin atribución se reparte
    parejo entre todas las UNIDADES FÍSICAS de la etapa -- 6 tipos de pieza con puños
    ×2 son 7 unidades -- de modo que la suma sobre las piezas reproduce exactamente la
    cantidad original de la etapa y la explosión multinivel del Production Plan sigue
    pidiendo la misma materia prima que antes del rediseño.

    Un error de atribución entre piezas NO altera el costo de la prenda: se cancela al
    sumar, solo cambia la valuación de la pieza intermedia."""
    por_pieza = {e.pieza: {} for e in salidas}
    if not salidas:
        return por_pieza
    unidades_total = sum(flt(e.cantidad) for e in salidas) or 1.0

    for mat, total in stage_mats:
        mid = mat.get("material_id")
        explicitos = {
            e.pieza: flt(splits_pieza.get((mid, e.pieza)))
            for e in salidas
            if mid and flt(splits_pieza.get((mid, e.pieza)))
        }
        for e in salidas:
            if explicitos:
                asignado = explicitos.get(e.pieza)
                if not asignado:
                    continue
                qty_unidad = asignado / (flt(e.cantidad) or 1.0)
            else:
                qty_unidad = flt(total) / unidades_total
            if qty_unidad:
                por_pieza[e.pieza][mat.item] = por_pieza[e.pieza].get(mat.item, 0.0) + qty_unidad
    return por_pieza


def _fila_bom_semi(item_code, qty, company, explotar=True):
    """Renglón de BOM para un semiterminado (estado de pieza, kit o sub-ensamblaje).

    ``explotar=False`` marca do_not_explode: la pieza se sigue listando pero NO se
    re-explora su receta. Hace falta en un vínculo redundante (ver
    upstream_redundantes) porque si se explorara por dos rutas, la materia prima
    compartida se contaría dos veces en el desglose multinivel.

    OJO: dejar bom_no vacío NO BASTA -- BOM.set_bom_material_details() (nativo, corre
    en cada validate()) rellena cualquier bom_no vacío con el default_bom del ítem, así
    que un vínculo "en blanco a propósito" se re-conecta solo al guardar.
    do_not_explode es el único mecanismo nativo que evita ese refill."""
    uom = frappe.db.get_value("Item", item_code, "stock_uom") or "Pieza"
    bom_no = "" if not explotar else (
        frappe.db.get_value(
            "BOM",
            {"item": item_code, "is_active": 1, "docstatus": ["in", [0, 1]], "company": company},
            "name",
        ) or ""
    )
    return {
        "item_code": item_code,
        "qty": qty,
        "uom": uom,
        "stock_uom": uom,
        "rate": 0,
        "bom_no": bom_no,
        "do_not_explode": 0 if explotar else 1,
    }


def _fila_bom_material(mat_item, qty, uom):
    return {"item_code": mat_item, "qty": qty, "uom": uom, "stock_uom": uom, "rate": 0}


def _uom_material(mat):
    return (
        mat.get("internal_uom")
        or frappe.db.get_value("Item", mat.item, "stock_uom")
        or "Pieza"
    )


def _bom_specs_de_producto(finished_item, operaciones, ps, mats_by_key, mats_sin_etapa,
                           splits_pieza, company):
    """Los BOM que hay que crear para un producto, en orden de creación (cada uno
    referencia solo BOMs ya creados antes).

    SIN piezas declaradas produce exactamente un BOM por operación con los mismos
    renglones de siempre -- un estado por operación cuyo item es ``op.output_item`` y
    cuyos insumos son los ``upstream_keys`` tal cual. CON piezas declaradas produce un
    BOM por ESTADO DE PIEZA (insumo: el estado anterior de esa misma pieza + su parte
    de materia prima), uno por KIT (insumo: las piezas que entran a esa etapa
    completas + la materia prima de la etapa -- es lo que se le manda al taller) y el
    del producto terminado (insumo: el estado final de cada pieza × su cantidad por
    prenda).

    Cada spec es ``{item, filas, supplier, redundantes}``."""
    op_por_key = {op.op_key: op for op in operaciones}
    specs = []

    def _mats_de_op(op):
        stage_mats = []
        for sk in op.member_stage_keys:
            stage_mats += mats_by_key.get(sk, [])
        if not op.upstream_keys:
            stage_mats += mats_sin_etapa
        return stage_mats

    def _redundantes_de(op):
        return {
            op_por_key[uk].output_item
            for uk in (op.upstream_redundantes or set())
            if uk in op_por_key and op_por_key[uk].output_item
        }

    for op in operaciones:
        if op.is_terminal:
            continue
        salidas = ps.salidas_por_op.get(op.op_key) or []
        stage_mats = _mats_de_op(op)
        redundantes = _redundantes_de(op)
        mats_pieza = _materiales_por_pieza(stage_mats, salidas, splits_pieza) if ps.hay_piezas else {}

        for est in salidas:
            filas = [
                _fila_bom_semi(item, qty, company, explotar=item not in redundantes)
                for item, qty in est.insumos
            ]
            if ps.hay_piezas:
                for mat_item, qty in (mats_pieza.get(est.pieza) or {}).items():
                    uom = next((_uom_material(m) for m, _q in stage_mats if m.item == mat_item), "Pieza")
                    filas.append(_fila_bom_material(mat_item, qty, uom))
            else:
                # Sin piezas: la materia prima de la etapa entra COMPLETA, agrupando
                # un mismo material repartido entre varias etapas fusionadas.
                agrupado, uoms = {}, {}
                for mat, qty in stage_mats:
                    uoms[mat.item] = _uom_material(mat)
                    agrupado[mat.item] = agrupado.get(mat.item, 0) + qty
                for mat_item, qty in agrupado.items():
                    filas.append(_fila_bom_material(mat_item, qty, uoms[mat_item]))
            specs.append({"item": est.item, "filas": filas, "supplier": op.supplier,
                          "redundantes": redundantes})


    terminal = next((op for op in operaciones if op.is_terminal), None)
    if terminal:
        redundantes = _redundantes_de(terminal)
        filas = [
            _fila_bom_semi(item, qty, company, explotar=item not in redundantes)
            for item, qty in ps.terminal_insumos
        ]
        agrupado, uoms = {}, {}
        for mat, qty in _mats_de_op(terminal):
            uoms[mat.item] = _uom_material(mat)
            agrupado[mat.item] = agrupado.get(mat.item, 0) + qty
        for mat_item, qty in agrupado.items():
            filas.append(_fila_bom_material(mat_item, qty, uoms[mat_item]))
        specs.append({"item": terminal.output_item, "filas": filas,
                      "supplier": terminal.supplier, "redundantes": redundantes})

    return specs


@frappe.whitelist()
def crear_boms_spa(costeo: str) -> dict:
    """Crea BOMs siguiendo exactamente la lógica del botón del doctype antiguo:

    - Un BOM por ETAPA (no uno por producto).
    - Etapas no-últimas → BOM para el subensamblaje de esa etapa.
    - Etapa final → BOM para el finished_item.
    - Ítems del BOM: subensamblaje de la etapa anterior (si existe) +
      materias primas de costeo_producto_detalle filtradas por número de etapa.
    - Cantidad siempre = 1 (no la qty del producto).
    - Usa internal_qty / internal_uom para las cantidades.
    - Omite si ya existe un BOM (enviado o borrador) para ese ítem.
    - Configuración: rm_cost_as_per="Price List", buying_price_list="Compra estandar".
    """
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    doc     = frappe.get_doc("Costeo", costeo)
    company = doc.compañia
    created, errors, skipped = [], [], []

    # ── 1. Agrupar etapas por producto ───────────────────────────────────────
    etapas_por_producto: dict = {}
    for e in doc.tabla_etapas_costeo:
        if e.producto_terminado:
            etapas_por_producto.setdefault(e.producto_terminado, []).append(e)

    if not etapas_por_producto:
        frappe.throw("No hay etapas configuradas en el costeo.")

    # ── 2. Agrupar materias primas por producto ──────────────────────────────
    mats_por_producto: dict = {}
    for d in doc.costeo_producto_detalle:
        if d.finished_item and d.concept_type == "Materia Prima" and d.item:
            mats_por_producto.setdefault(d.finished_item, []).append(d)

    # ── 3. Procesar cada producto ─────────────────────────────────────────────
    for producto in doc.costeo_producto:
        finished_item = producto.finished_item
        if not finished_item or float(producto.qty or 0) <= 0:
            continue

        etapas = etapas_por_producto.get(finished_item, [])
        if not etapas:
            errors.append(f"{finished_item}: sin etapas configuradas")
            continue

        # Operaciones ya vienen en orden topológico -- procesa primero las raíz, así
        # el BOM que una operación referencia como upstream ya existe cuando le toca.
        # _resolve_production_operations fusiona las etapas del mismo proveedor que
        # están en el mismo punto del flujo en UNA operación con varios servicios y
        # UN resultado; si nada se fusiona hay una operación por nodo, idéntico al
        # comportamiento lineal de siempre.
        operaciones = _resolve_production_operations(etapas, finished_item)
        # Cada entrada es (fila_de_material, qty_por_pieza): la cantidad ya viene
        # repartida por etapa cuando el costeo declaró el reparto explícito (ver
        # _split_materials_by_stage), en vez de asumir que la etapa consume el
        # material completo.
        mats_by_key, mats_sin_etapa = _split_materials_by_stage(
            mats_por_producto.get(finished_item, []), etapas, doc.get("tabla_materiales_etapa")
        )

        ps = _piece_states_de(doc, finished_item, operaciones)
        specs = _bom_specs_de_producto(
            finished_item, operaciones, ps, mats_by_key, mats_sin_etapa,
            _splits_por_pieza(doc), company,
        )
        errors += [f"{finished_item}: {a}" for a in ps.avisos]

        for spec in specs:
            bom_item = spec["item"]
            items_bom = spec["filas"]
            proveedor = spec["supplier"] or "?"
            if not bom_item:
                errors.append(
                    f"{finished_item} ({spec['supplier'] or '?'}): falta el sub-ensamblaje que "
                    "produce esta operación. Complétalo antes de crear los BOMs."
                )
                continue

            if not items_bom:
                errors.append(
                    f"{bom_item} ({proveedor}): no tiene materiales ni resultado "
                    "de entrada asignados — no se puede armar su BOM."
                )
                continue

            # ── Verificar si ya existe BOM ───────────────────────────────────
            # SIEMPRE acotado a la compañía: el BOM es por compañía en ERPNext, así que
            # el de otra empresa no sirve aquí -- sin este filtro, un costeo de la
            # compañía B se saltaba la creación porque A ya tenía un BOM de ese ítem, y
            # después la producción de B se quedaba sin BOM propio.
            existing = frappe.db.get_value(
                "BOM",
                {"item": bom_item, "docstatus": ["in", [0, 1]], "company": company},
                "name",
            )
            if existing:
                _repair_stale_bom_no(existing, company, mantener_vacio=spec["redundantes"])
                skipped.append(f"{bom_item}: BOM ya existe ({existing})")
                continue

            # ── Crear y enviar BOM ───────────────────────────────────────────
            try:
                bom = frappe.new_doc("BOM")
                bom.item               = bom_item
                bom.quantity           = 1
                bom.company            = company
                bom.is_active          = 1
                bom.is_default         = 1
                bom.with_operations    = 0
                bom.rm_cost_as_per     = "Price List"
                bom.buying_price_list  = "Compra estandar"
                if frappe.db.has_column("BOM", "costeo"):
                    bom.costeo = costeo
                for it in items_bom:
                    bom.append("items", it)

                bom.flags.ignore_permissions = True
                bom.flags.ignore_links       = True
                bom.insert()
                bom.submit()
                created.append(bom.name)
            except Exception as exc:
                errors.append(f"{bom_item} ({proveedor}): {exc}")

    frappe.db.commit()
    return {"created": created, "errors": errors, "skipped": skipped}


@frappe.whitelist()
def crear_solicitud_material(costeo: str) -> dict:
    """Creates a Material Request (Purchase) from raw-material rows."""
    doc = frappe.get_doc("Costeo", costeo)
    company = doc.compañia

    mr = frappe.new_doc("Material Request")
    mr.material_request_type = "Purchase"
    mr.transaction_date = nowdate()
    mr.company  = company
    mr.status   = "Draft"
    if frappe.db.has_column("Material Request", "costeo"):
        mr.costeo = costeo

    added = 0
    for d in doc.costeo_producto_detalle:
        if d.concept_type == "Materia Prima" and d.item and float(d.supplier_qty or 0) > 0:
            uom = d.supplier_uom or frappe.db.get_value("Item", d.item, "stock_uom") or "Pieza"
            row = {
                "item_code":     d.item,
                "qty":           float(d.supplier_qty),
                "uom":           uom,
                "schedule_date": nowdate(),
                "warehouse":     doc.almacen_materias_primas or "",
            }
            if d.supplier:
                row["supplier"] = d.supplier
            mr.append("items", row)
            added += 1

    if not added:
        frappe.throw("No hay materias primas con cantidad > 0 en este costeo.")

    mr.flags.ignore_permissions = True
    mr.flags.ignore_links       = True
    mr.flags.ignore_mandatory   = True
    mr.insert()
    frappe.db.commit()
    return {"name": mr.name}


@frappe.whitelist()
def crear_ordenes_trabajo(costeo: str) -> dict:
    """Creates Work Orders for each finished item (requires an active BOM)."""
    doc = frappe.get_doc("Costeo", costeo)
    company = doc.compañia
    created, errors = [], []

    for producto in doc.costeo_producto:
        finished_item = producto.finished_item
        qty = float(producto.qty or 1)
        if not finished_item or qty <= 0:
            continue

        bom = frappe.db.get_value(
            "BOM",
            {"item": finished_item, "is_active": 1, "is_default": 1, "docstatus": 1, "company": company},
            "name",
        ) or frappe.db.get_value(
            # Respaldo por si el BOM no está marcado como predeterminado -- pero SIN
            # salirse de la compañía: usar el BOM de otra empresa haría que la orden
            # de trabajo apunte a estructuras y almacenes que no son suyos.
            "BOM",
            {"item": finished_item, "is_active": 1, "docstatus": 1, "company": company},
            "name",
        )
        if not bom:
            errors.append(f"{finished_item}: sin BOM activo — crea el BOM primero")
            continue

        try:
            wo = frappe.new_doc("Work Order")
            wo.production_item = finished_item
            wo.bom_no  = bom
            wo.qty     = qty
            wo.company = company
            if frappe.db.has_column("Work Order", "costeo"):
                wo.costeo = costeo
            wo.wip_warehouse = doc.almacen_trabajo_en_proceso or ""
            wo.fg_warehouse  = frappe.db.get_value(
                "Item Default",
                {"parent": finished_item, "company": company},
                "default_warehouse",
            ) or ""
            wo.flags.ignore_permissions = True
            wo.flags.ignore_links       = True
            wo.insert()
            created.append(wo.name)
        except Exception as exc:
            errors.append(f"{finished_item}: {exc}")

    frappe.db.commit()
    return {"created": created, "errors": errors}


@frappe.whitelist()
def crear_pos_subcontratacion(costeo: str) -> dict:
    """Creates Subcontracting Purchase Orders from stage (etapa) rows."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _as_dict,
        _build_stage_subcontracting_rows,
        _create_subcontracting_pos_from_stages,
    )
    doc = frappe.get_doc("Costeo", costeo)
    source = doc.as_dict()
    stage_rows = _build_stage_subcontracting_rows(source)
    if not stage_rows:
        frappe.throw(
            "No hay etapas de subcontratación con proveedor y servicio. "
            "Configúralas en la pestaña 'Etapas de Manufactura'."
        )
    result = _create_subcontracting_pos_from_stages(source, stage_rows)
    if frappe.db.has_column("Purchase Order", "costeo"):
        for po_name in result.get("purchase_orders", []):
            frappe.db.set_value("Purchase Order", po_name, "costeo", costeo, update_modified=False)
        frappe.db.commit()
    return result


def _crear_un_subcontracting_bom(doc, costeo, finished_good, servicio, servicios, k,
                                 created, errors, skipped):
    """Crea el Subcontracting BOM de UNA pieza. Uso interno de
    crear_subcontracting_bom -- extraído porque ahora hay uno por pieza de la
    operación, no uno por operación."""
    # Subcontracting BOM NO tiene campo de compañía (es un mapeo global
    # producto->servicio en ERPNext), así que se acota por la compañía del BOM que
    # referencia: si el que existe es de OTRA empresa, saltarlo en silencio dejaría a
    # ésta apuntando a la estructura equivocada, así que se avisa.
    existentes = frappe.get_all(
        "Subcontracting BOM", filters={"finished_good": finished_good},
        fields=["name", "finished_good_bom"],
    )
    propio = next(
        (e for e in existentes
         if frappe.db.get_value("BOM", e.finished_good_bom, "company") == doc.compañia),
        None,
    )
    if propio:
        skipped.append(f"{finished_good} (ya existe: {propio.name})")
        return
    if existentes:
        errors.append(
            f"{finished_good}: ya hay un BOM de subcontratación ({existentes[0].name}) "
            f"de otra compañía. Revísalo antes de producirlo en {doc.compañia}."
        )
        return

    bom_name = frappe.db.get_value(
        "BOM",
        {"item": finished_good, "is_active": 1, "is_default": 1, "docstatus": 1,
         "company": doc.compañia},
        "name",
    )
    if not bom_name:
        errors.append(
            f"{finished_good}: no existe BOM activo y enviado. Crea los BOMs normales primero.")
        return

    lote_qty = flt(servicios[0].get("lote_qty")) or 1
    if k > 1:
        # Varios servicios sobre UNA pieza: el SubBOM usa el servicio primario con
        # conversion_factor = k, para que los k renglones produzcan UNA pieza y cada
        # servicio se facture completo.
        finished_good_uom = frappe.db.get_value("Item", finished_good, "stock_uom") or "Pieza"
        svc_uom = frappe.db.get_value("Item", servicio, "stock_uom") or "Pieza"
        finished_good_qty, service_item_qty = 1, k
    elif lote_qty > 1:
        # El proveedor cobra por lote (ej. $19 por 25 confecciones): "1 Lote de
        # servicio produce lote_qty de producto", no "1 servicio = 1 pieza".
        finished_good_uom = (servicios[0].get("lote_uom")
                             or frappe.db.get_value("Item", finished_good, "stock_uom") or "Pieza")
        svc_uom = LOTE_UOM
        finished_good_qty, service_item_qty = lote_qty, 1
    else:
        finished_good_uom = frappe.db.get_value("Item", finished_good, "stock_uom") or "Pieza"
        svc_uom = frappe.db.get_value("Item", servicio, "stock_uom") or "Pieza"
        finished_good_qty, service_item_qty = 1, 1

    try:
        subc = frappe.new_doc("Subcontracting BOM")
        subc.finished_good     = finished_good
        subc.finished_good_qty = finished_good_qty
        subc.finished_good_uom = finished_good_uom
        subc.finished_good_bom = bom_name
        subc.is_active         = 1
        subc.service_item      = servicio
        subc.service_item_qty  = service_item_qty
        subc.service_item_uom  = svc_uom
        subc.conversion_factor = service_item_qty / finished_good_qty
        subc.flags.ignore_permissions = True
        subc.flags.ignore_links       = True
        subc.flags.ignore_mandatory   = True
        if frappe.db.has_column("Subcontracting BOM", "costeo"):
            subc.costeo = costeo
        subc.insert()
        subc.submit()
        created.append(subc.name)
    except Exception as exc:
        errors.append(f"{finished_good} / {servicio}: {exc}")


@frappe.whitelist()
def crear_subcontracting_bom(costeo: str) -> dict:
    """Crea un Subcontracting BOM por PIEZA de cada operación (ver
    _fg_items_de_operacion): son los mismos fg_item con los que la OC etiqueta sus
    renglones, y sin ellos ERPNext no sabe qué material mandarle al taller.

    Se salta el que ya exista."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _fg_items_de_operacion,
        _resolve_production_operations,
    )

    doc     = frappe.get_doc("Costeo", costeo)
    created, errors, skipped = [], [], []

    for producto in doc.costeo_producto:
        finished_item = producto.finished_item
        if not finished_item:
            continue
        etapas_prod = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == finished_item]
        if not etapas_prod:
            continue
        operaciones = _resolve_production_operations(etapas_prod, finished_item)
        ps_sub = _piece_states_de(doc, finished_item, operaciones)

        for op in operaciones:
            servicios = [s for s in op.servicios if s.get("service_item")]
            if not servicios:
                continue

            # Cada pieza va con SU servicio y factor 1 -- los renglones de la OC ya
            # vienen así (ver _resolve_piece_states.lineas_por_op), y el
            # Subcontracting BOM tiene que decir exactamente lo mismo o ERPNext
            # multiplica la cantidad de servicio por el número de servicios de la
            # tarjeta. El factor k>1 solo aplica cuando VARIOS servicios se reparten
            # UNA misma pieza (ahí sí cada uno factura la pieza entera).
            lineas = ps_sub.lineas_por_op.get(op.op_key) or []
            if lineas and not op.is_terminal:
                servicios_por_pieza = {}
                for ln in lineas:
                    servicios_por_pieza.setdefault(ln.item, set()).add(ln.service_item)
                for finished_good, svcs in servicios_por_pieza.items():
                    primario = sorted(svcs)[0]
                    definicion = [sv for sv in servicios if sv["service_item"] in svcs] or servicios
                    _crear_un_subcontracting_bom(
                        doc, costeo, finished_good, primario, definicion, len(svcs),
                        created, errors, skipped)
                continue

            # Etapa terminal (o producto sin piezas): comportamiento de siempre.
            for finished_good in _fg_items_de_operacion(op, ps_sub):
                if not finished_good:
                    continue
                _crear_un_subcontracting_bom(
                    doc, costeo, finished_good, servicios[0]["service_item"], servicios,
                    len(servicios), created, errors, skipped)

    frappe.db.commit()
    return {"created": created, "errors": errors, "skipped": skipped}


def _get_plan_for_so(costeo: str, sales_order: str):
    """Nombre del Production Plan (no cancelado) que ya está ligado a esa OV específica,
    vía la tabla hija nativa 'Production Plan Sales Order' -- o None si no existe todavía.
    Es la base de "un plan por OV" en vez de "un plan por costeo": cada OV bajo un mismo
    Costeo (réplicas de pedidos recurrentes incluidas) necesita poder tener su propio plan
    sin que el de otra OV lo bloquee."""
    if not sales_order:
        return None
    plan_names = frappe.get_all(
        "Production Plan", filters={"costeo": costeo, "docstatus": ["!=", 2]}, pluck="name"
    )
    if not plan_names:
        return None
    return frappe.db.get_value(
        "Production Plan Sales Order",
        {"parent": ["in", plan_names], "sales_order": sales_order},
        "parent",
    )


@frappe.whitelist()
def desbloquear_plan_produccion(costeo: str, sales_order: str = None) -> dict:
    """Crea un Production Plan LIGADO a una Orden de Venta específica del Costeo.

    ``sales_order``, si se manda, es la OV activa elegida en el SPA -- se valida que
    pertenezca a este costeo y esté validada, y el plan se construye DESDE ella
    (get_items_from='Sales Order' + get_items()), de modo que los po_items arrastren
    sales_order / sales_order_item y se conserve la trazabilidad OV -> plan -> MR/WO.
    Sin ``sales_order`` cae al comportamiento anterior (la OV validada más reciente del
    costeo, o la primera si ninguna está validada) -- para no romper costeos con una sola OV.
    Si no hay OV en absoluto, cae a construir los po_items directamente del costeo.
    """
    doc     = frappe.get_doc("Costeo", costeo)
    company = doc.compañia

    so_name = None
    if sales_order:
        so_name = frappe.db.get_value(
            "Sales Order", {"name": sales_order, "costeo": costeo, "docstatus": 1}, "name"
        )
        if not so_name:
            frappe.throw(_(
                "La Orden de Venta {0} no existe, no pertenece a este Costeo o no está validada."
            ).format(sales_order))
    elif frappe.db.has_column("Sales Order", "costeo"):
        so_name = (
            frappe.db.get_value("Sales Order", {"costeo": costeo, "docstatus": 1}, "name")
            or frappe.db.get_value("Sales Order", {"costeo": costeo}, "name")
        )

    pp = frappe.new_doc("Production Plan")
    pp.company          = company
    pp.transaction_date = nowdate()
    pp.status           = "Draft"
    if frappe.db.has_column("Production Plan", "costeo"):
        pp.costeo = costeo

    linked_so = None
    if so_name:
        try:
            so = frappe.get_doc("Sales Order", so_name)
            pp.get_items_from = "Sales Order"
            pp.append("sales_orders", {
                "sales_order":      so.name,
                "sales_order_date": so.transaction_date,
                "customer":         so.customer,
                "grand_total":      so.grand_total,
            })
            pp.get_items()  # llena po_items con referencia a la OV
            for row in pp.get("po_items") or []:
                if not row.bom_no:
                    row.bom_no = frappe.db.get_value(
                        "BOM",
                        {"item": row.item_code, "is_active": 1, "docstatus": 1, "company": doc.compañia},
                        "name",
                    ) or ""
            if pp.get("po_items"):
                linked_so = so.name
        except Exception:
            pp.set("po_items", [])
            pp.set("sales_orders", [])
            pp.get_items_from = ""

    if not pp.get("po_items"):
        _fill_po_items_from_costeo(pp, doc, company)

    # Almacén de materias primas (el del costeo) + "Obtener materias primas para comprar"
    # (netea contra el inventario del almacén).
    if doc.almacen_materias_primas:
        pp.for_warehouse = doc.almacen_materias_primas
        try:
            pp.get_sub_assembly_items()
        except Exception:
            pass
        _fill_mr_items_from_inventory(pp, doc.almacen_materias_primas)

    # Guarda la cantidad EXACTA requerida (antes de que alguien la edite) -- es la
    # base contra la que se valida el margen de "hasta 5% más" al guardar el plan.
    if frappe.db.has_column("Production Plan Item", "planned_qty_original"):
        for row in pp.get("po_items") or []:
            row.planned_qty_original = row.planned_qty

    pp.flags.ignore_permissions = True
    pp.flags.ignore_links       = True
    pp.flags.ignore_mandatory   = True
    pp.insert()
    frappe.db.commit()
    return {"name": pp.name, "sales_order": linked_so}


def _fill_mr_items_from_inventory(pp, warehouse):
    """Ejecuta 'Obtener materias primas para comprar' del Production Plan neteando
    contra el inventario del almacén dado, y llena mr_items."""
    if not warehouse:
        return
    from erpnext.manufacturing.doctype.production_plan.production_plan import (
        get_items_for_material_requests,
    )
    try:
        rows = get_items_for_material_requests(pp.as_dict(), warehouses=[{"warehouse": warehouse}])
    except Exception:
        rows = []
    pp.set("mr_items", [])
    skip = {"name", "idx", "parent", "parenttype", "parentfield", "docstatus", "doctype",
            "creation", "modified", "modified_by", "owner"}
    for row in (rows or []):
        clean = {k: v for k, v in dict(row).items() if not str(k).startswith("__") and k not in skip}
        # Los sub-ensamblajes (grupo "Sub-Ensamblajes", ver auto_materializar_subensamblajes)
        # NUNCA se compran -- crear_pos_subcontratacion los produce por subcontratación
        # directo desde las etapas del costeo, sin pasar por esta Solicitud de Material.
        # Si el explode multi-nivel de ERPNext los mete aquí de todos modos, mr_crear_oc
        # ya no puede armar NINGUNA OC (ni la del proveedor real): la MR queda con
        # renglones con proveedor (materia prima) mezclados con renglones sin proveedor
        # (sub-ensamblaje), y make_purchase_order se rinde en cuanto ve la mezcla. Se
        # descartan aquí, antes de que lleguen a la MR, para no depender de que cada
        # botón que genera OC sepa filtrarlos por su cuenta.
        item_group = frappe.db.get_value("Item", clean.get("item_code"), "item_group")
        if item_group == "Sub-Ensamblajes":
            continue
        clean["warehouse"] = warehouse
        # Redondear SIEMPRE hacia arriba -- para compra y control es mejor pedir de
        # más (aunque quede una merma pequeña) que quedarse corto de materia prima
        # a medio proceso. flt() por seguridad (get_items_for_material_requests
        # puede regresar Decimal/str según la versión de ERPNext).
        if clean.get("quantity") is not None:
            clean["quantity"] = math.ceil(flt(clean["quantity"]) - 1e-6)
        pp.append("mr_items", clean)


def _fill_po_items_from_costeo(pp, doc, company):
    """Fallback: arma po_items directamente de los productos del costeo (sin OV)."""
    added = 0
    for producto in doc.costeo_producto:
        finished_item = producto.finished_item
        qty           = float(producto.qty or 1)
        if not finished_item or qty <= 0:
            continue
        bom_name = (
            frappe.db.get_value("BOM", {"item": finished_item, "is_active": 1,
                                        "is_default": 1, "docstatus": 1, "company": company}, "name")
            # Respaldo sin "is_default", pero SIEMPRE dentro de la compañía del costeo.
            or frappe.db.get_value("BOM", {"item": finished_item, "is_active": 1,
                                           "docstatus": 1, "company": company}, "name")
            or ""
        )
        pp.append("po_items", {
            "item_code":   finished_item,
            "planned_qty": qty,
            "bom_no":      bom_name,
        })
        added += 1
    if not added:
        frappe.throw("No hay productos con cantidad en el costeo.")


# ── helpers ──────────────────────────────────────────────────────────────────

def _get_sales_tax_template(company: str):
    if not company:
        return None
    row = frappe.db.get_value(
        "Sales Taxes and Charges Template",
        {"company": company, "disabled": 0, "is_default": 1},
        "name",
    )
    if row:
        return row
    rows = frappe.get_all(
        "Sales Taxes and Charges Template",
        filters={"company": company, "disabled": 0},
        fields=["name"],
        limit=1,
    )
    return rows[0].name if rows else None


def _poner_plantilla_pago(doc, plantilla):
    """Cambia la plantilla de condiciones de pago y hace que el calendario la siga.

    ERPNext solo arma ``payment_schedule`` desde la plantilla cuando la tabla está
    vacía (AccountsController.set_payment_schedule): si solo se cambia la plantilla,
    el calendario viejo se queda -- y es lo que sale impreso (ej. la plantilla dice
    "50% anticipo" y el PDF sigue diciendo "30 días de Crédito"). Se vacía cuando la
    plantilla cambia, o cuando el calendario no corresponde a ella (documentos que
    quedaron así antes de esta corrección), y el validate del save lo vuelve a armar."""
    plantilla = plantilla or None
    if doc.get("payment_schedule") and (
        plantilla != (doc.payment_terms_template or None) or not _calendario_es_de(doc, plantilla)
    ):
        doc.payment_schedule = []
    doc.payment_terms_template = plantilla


def _calendario_es_de(doc, plantilla):
    terminos = [r.payment_term or None for r in doc.payment_schedule]
    if not plantilla:
        return not any(terminos)
    return terminos == frappe.get_all(
        "Payment Terms Template Detail", filters={"parent": plantilla}, pluck="payment_term", order_by="idx asc"
    )


def _aplicar_impuestos_venta(doc, template):
    """Aplica una plantilla de impuestos de venta (IVA) poblando doc.taxes -- fijar
    solo taxes_and_charges no llena la tabla hija (mismo patrón que _aplicar_impuestos_doc,
    versión venta)."""
    doc.taxes = []
    doc.taxes_and_charges = template
    if not template:
        return
    from erpnext.controllers.accounts_controller import get_taxes_and_charges
    for t in get_taxes_and_charges("Sales Taxes and Charges Template", template):
        doc.append("taxes", t)


# ── Documentos ligados y envío ────────────────────────────────────────────────

@frappe.whitelist()
def get_costeo_related(costeo: str, sales_order: str = None) -> dict:
    """Documentos generados a partir del Costeo (cotización, orden de venta, remisión, factura).

    ``sales_order``, si se manda, es la "OV activa" elegida en el SPA -- remisiones y
    factura se filtran por ESA orden en vez de adivinar "la más reciente" (puede haber
    varias OV bajo un mismo Costeo por réplicas de pedidos recurrentes)."""
    out = {"quotation": None, "quotations": [], "sales_order": None, "sales_orders": [], "delivery_notes": [], "delivery_per_delivered": 0, "sales_invoice": None}

    if frappe.db.has_column("Quotation", "costeo"):
        # Un Costeo puede tener varias cotizaciones a lo largo del tiempo (rechazada +
        # nueva, "Cotizar de nuevo", etc.) -- se regresan todas para el acordeón del
        # SPA; "quotation" (singular) se queda como la más reciente, para no romper la
        # lógica de otras fases (Vender, etc.) que asumen "la" cotización vigente.
        rows = frappe.get_all(
            "Quotation",
            filters={"costeo": costeo},
            fields=["name", "status", "docstatus", "grand_total", "currency", "contact_email",
                    "contact_mobile", "selling_price_list", "taxes_and_charges",
                    "valid_till", "payment_terms_template", "tc_name", "custom_tipo_formato",
                    "order_lost_reason", "transaction_date", "creation"],
            order_by="creation desc",
        )
        out["quotations"] = rows
        if rows:
            out["quotation"] = rows[0]
        # Cotizaciones de las revisiones ANTERIORES de este costeo (cadena amended_from):
        # "Editar Costeo" tras un rechazo crea una revisión nueva y la cotización
        # rechazada se queda colgada del costeo viejo -- sin esto desaparecía de la
        # pantalla. Van aparte, de solo lectura, para no contar como "la" cotización
        # vigente ni esconder el formulario de nueva cotización de la revisión.
        historial, anterior, vistos = [], frappe.db.get_value("Costeo", costeo, "amended_from"), {costeo}
        while anterior and anterior not in vistos:
            vistos.add(anterior)
            for q in frappe.get_all(
                "Quotation",
                filters={"costeo": anterior},
                fields=["name", "status", "docstatus", "grand_total", "currency",
                        "order_lost_reason", "transaction_date", "creation"],
                order_by="creation desc",
            ):
                q["costeo"] = anterior
                historial.append(q)
            anterior = frappe.db.get_value("Costeo", anterior, "amended_from")
        out["quotations_historial"] = historial

    if frappe.db.has_column("Sales Order", "costeo"):
        # Igual que con Quotation: puede haber varias OV bajo un mismo Costeo (réplicas
        # de un pedido recurrente) -- se regresan todas para el acordeón del SPA;
        # "sales_order" (singular) se queda como la más reciente.
        rows = frappe.get_all(
            "Sales Order",
            filters={"costeo": costeo},
            fields=["name", "status", "docstatus", "grand_total", "currency",
                    "delivery_date", "payment_terms_template", "tc_name", "contact_email",
                    "contact_mobile", "selling_price_list", "taxes_and_charges", "po_no"]
                   # La OC del cliente adjunta (patch v0_2_56): sin ella en la respuesta, la
                   # pantalla la mostraba vacía al volver aunque sí estuviera guardada.
                   + (["oc_cliente_archivo"] if frappe.db.has_column("Sales Order", "oc_cliente_archivo") else [])
                   + (["motivo_cancelacion"] if frappe.db.has_column("Sales Order", "motivo_cancelacion") else []),
            order_by="creation desc",
        )
        # Cantidad por producto de cada OV -- la tarjeta "Orden de venta" del menú de
        # Producción muestra qué se está produciendo ("2,880 + 175 · 2 lotes"), y con
        # varias OV es el dato que las distingue de un vistazo. Una sola consulta para
        # todas, no una por OV.
        if rows:
            por_so = {}
            for it in frappe.get_all(
                "Sales Order Item", filters={"parent": ["in", [r["name"] for r in rows]]},
                fields=["parent", "item_code", "item_name", "qty"], order_by="idx asc",
            ):
                por_so.setdefault(it.parent, []).append(
                    {"item_code": it.item_code, "item_name": it.item_name, "qty": flt(it.qty)})
            for r in rows:
                r["cantidades"] = por_so.get(r["name"], [])
        out["sales_orders"] = rows
        # La OV vigente es la más reciente que NO esté cancelada: una cancelada se queda
        # en la lista solo como historial (ver cancelar_orden_venta).
        vivas = [r for r in rows if r["docstatus"] != 2]
        if vivas:
            out["sales_order"] = vivas[0]

    # OV activa para remisiones/factura: la que mandó el SPA si de verdad pertenece a
    # este Costeo, si no la más reciente (mismo comportamiento que antes de existir
    # selección explícita).
    active_so = None
    if sales_order and any(r["name"] == sales_order and r["docstatus"] != 2 for r in out["sales_orders"]):
        active_so = sales_order
    elif out["sales_order"]:
        active_so = out["sales_order"]["name"]

    # Notas de remisión ligadas a la OV activa (vía Delivery Note Item.against_sales_order) --
    # puede haber VARIAS (remisiones parciales a distintas direcciones del cliente).
    if active_so:
        dn_parents = list(dict.fromkeys(frappe.get_all(
            "Delivery Note Item",
            filters={"against_sales_order": active_so, "docstatus": ["<", 2]},
            pluck="parent",
        )))
        out["delivery_notes"] = sorted([
            frappe.db.get_value(
                "Delivery Note", p,
                ["name", "status", "docstatus", "posting_date", "grand_total", "shipping_address_name", "customer_name"]
                + (["lote_ref"] if frappe.db.has_column("Delivery Note", "lote_ref") else []),
                as_dict=True,
            )
            for p in dn_parents
        ], key=lambda d: d["name"])
        out["delivery_per_delivered"] = flt(
            frappe.db.get_value("Sales Order", active_so, "per_delivered")
        )

    # Factura de venta ligada a la OV activa (vía Sales Invoice Item.sales_order)
    if active_so:
        si_parent = frappe.db.get_value(
            "Sales Invoice Item",
            {"sales_order": active_so, "docstatus": ["<", 2]},
            "parent",
        )
        if si_parent:
            out["sales_invoice"] = frappe.db.get_value(
                "Sales Invoice", si_parent,
                ["name", "status", "docstatus", "grand_total", "base_net_total", "customer_name", "currency", "posting_date",
                 "due_date", "payment_terms_template", "tc_name", "contact_email", "contact_mobile"]
                + (["factura_pdf", "factura_xml"] if frappe.db.has_column("Sales Invoice", "factura_pdf") else []),
                as_dict=True,
            )
            out["sales_invoice"]["archivos_factura"] = frappe.db.has_column("Sales Invoice", "factura_pdf")

    # Reconcilia el estado del costeo con los documentos que EXISTEN realmente:
    # si borraron la cotización/OV desde ERPNext, baja el estado para no dejar
    # el SPA apuntando a un paso cuyo documento ya no existe.
    status = frappe.db.get_value("Costeo", costeo, "costeo_status") or "Borrador"
    new_status = status
    if status == "Cotizado" and not out["quotation"]:
        new_status = "Borrador"
    elif status == "Orden de Venta" and not out["sales_order"]:
        new_status = "Cotizado" if out["quotation"] else "Borrador"
    if new_status != status:
        frappe.db.set_value("Costeo", costeo, "costeo_status", new_status, update_modified=False)
    out["costeo_status"] = new_status

    return out


def _get_cadena_costeo(costeo: str) -> list:
    """Camina el campo amended_from en ambos sentidos -- Costeo funciona como una lista
    enlazada (cada revisión apunta a la anterior), así que no hace falta un doctype
    padre para reconstruir el historial completo, de la primera versión a la última."""
    chain_before = []
    current = costeo
    seen = {costeo}
    while True:
        amended_from = frappe.db.get_value("Costeo", current, "amended_from")
        if not amended_from or amended_from in seen:
            break
        seen.add(amended_from)
        chain_before.insert(0, amended_from)
        current = amended_from

    chain_after = []
    current = costeo
    while True:
        nxt = frappe.db.get_value("Costeo", {"amended_from": current}, "name")
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        chain_after.append(nxt)
        current = nxt

    all_names = chain_before + [costeo] + chain_after
    rows = frappe.get_all(
        "Costeo",
        filters={"name": ["in", all_names]},
        fields=["name", "docstatus", "motivo_revision", "amended_from", "creation", "costeo_status", "cliente"],
    )
    rows_by_name = {r.name: r for r in rows}
    return [rows_by_name[n] for n in all_names if n in rows_by_name]


@frappe.whitelist()
def get_historial_costeo(costeo: str) -> dict:
    """Historial completo para trazabilidad: todas las revisiones del costeo (de la
    primera a la última) y todas las cotizaciones generadas por cualquiera de esas
    revisiones -- así se ve de un vistazo cómo se llegó al estado actual, aunque haya
    habido rechazos y ajustes en el camino."""
    cadena = _get_cadena_costeo(costeo)
    names = [c["name"] for c in cadena] or [costeo]

    cotizaciones = []
    if frappe.db.has_column("Quotation", "costeo"):
        cotizaciones = frappe.get_all(
            "Quotation",
            filters={"costeo": ["in", names]},
            fields=["name", "status", "docstatus", "order_lost_reason", "creation", "grand_total", "costeo"],
            order_by="creation asc",
        )

    return {"cadena": cadena, "cotizaciones": cotizaciones}


# Estados en los que el flujo ya se confirmó ("Confirmar y pasar a producción"): sus
# BOMs y Subcontracting BOMs existen, y cambiar el flujo por debajo los dejaría sin
# coincidir. Solo se vuelve a editar con revertir_flujo_produccion.
_ESTADOS_FLUJO_CONFIRMADO = ("En Producción", "Entregado", "Completado")


def _exigir_flujo_editable(costeo):
    if frappe.db.get_value("Costeo", costeo, "costeo_status") in _ESTADOS_FLUJO_CONFIRMADO:
        frappe.throw(
            _("El flujo de producción ya está confirmado. Para corregirlo usa «Revertir flujo» en Flujo de Producción."),
            title=_("Flujo confirmado"),
        )


@frappe.whitelist()
def revertir_flujo_produccion(costeo: str) -> dict:
    """Deshace "Confirmar y pasar a producción" para poder corregir el flujo: cancela y
    borra el Plan de producción, los Subcontracting BOMs y las BOMs del costeo, intenta
    borrar los artículos de pieza intermedia que ya nadie usa, y regresa el costeo a
    "Orden de Venta" (Flujo de Producción vuelve a ser editable).

    Solo se puede mientras del plan no haya salido nada: con una solicitud de material,
    una OC, una orden de trabajo o una remisión activas, se pide cancelarlas primero --
    ahí ya hay compras o producción reales detrás. Todo o nada: si algo no se puede
    cancelar o borrar, no queda ningún cambio a medias."""
    requiere_vista("preparacion", "flujo_produccion")
    doc = frappe.get_doc("Costeo", costeo)
    if doc.costeo_status not in _ESTADOS_FLUJO_CONFIRMADO:
        frappe.throw(_("El flujo de este costeo todavía no se ha confirmado: se puede editar directamente."))
    if doc.costeo_status != "En Producción":
        frappe.throw(_("Este costeo ya tiene entregas ({0}): el flujo ya no se puede revertir.").format(doc.costeo_status))

    bloqueos = []
    for dt, etiqueta in (("Material Request", _("Solicitud de material")), ("Purchase Order", _("Orden de compra")),
                         ("Work Order", _("Orden de trabajo")), ("Delivery Note", _("Remisión"))):
        if frappe.db.has_column(dt, "costeo"):
            for n in frappe.get_all(dt, filters={"costeo": costeo, "docstatus": ["<", 2]}, pluck="name"):
                bloqueos.append(f"{etiqueta} {n}")
    if bloqueos:
        frappe.throw(
            _("Del plan ya salieron documentos de producción: {0}. Cancélalos primero; después podrás revertir el flujo.")
            .format(", ".join(bloqueos)),
            title=_("No se puede revertir todavía"),
        )

    productos = {p.finished_item for p in doc.costeo_producto}
    planes = frappe.get_all("Production Plan", filters={"costeo": costeo, "docstatus": ["<", 2]}, fields=["name", "docstatus"])
    sub_boms = frappe.get_all("Subcontracting BOM", filters={"costeo": costeo}, pluck="name") \
        if frappe.db.has_column("Subcontracting BOM", "costeo") else []
    boms = frappe.get_all("BOM", filters={"costeo": costeo, "docstatus": ["<", 2]}, fields=["name", "docstatus", "item"])
    intermedios = sorted({b.item for b in boms if b.item not in productos})
    hecho = {"planes": [], "subcontracting_boms": [], "boms": [], "articulos": [], "articulos_conservados": []}

    def _cancelar(dt, name):
        d = frappe.get_doc(dt, name)
        if d.docstatus == 1:
            d.flags.ignore_permissions = True
            d.cancel()

    def _en_orden(nombres, accion):
        """Una BOM que es componente de otra no se cancela ni se borra mientras la de
        arriba siga viva: se reintenta en vueltas hasta que no quede ninguna o ya no
        avance (ahí sí es un bloqueo real y se reporta)."""
        pendientes = list(nombres)
        while pendientes:
            fallos, ultimo = [], None
            for n in pendientes:
                frappe.db.savepoint("revertir_flujo")
                try:
                    accion(n)
                except Exception as e:
                    frappe.db.rollback(save_point="revertir_flujo")
                    fallos.append(n)
                    ultimo = e
            if len(fallos) == len(pendientes):
                raise frappe.ValidationError(_("{0}: {1}").format(fallos[0], ultimo))
            pendientes = fallos

    try:
        for p in planes:
            _cancelar("Production Plan", p.name)
            frappe.db.savepoint("revertir_plan")
            try:
                frappe.delete_doc("Production Plan", p.name, ignore_permissions=True)
            except frappe.LinkExistsError:
                # Lo liga algún documento ya cancelado: queda cancelado (no cuenta como
                # plan vigente, ver _get_plan_for_so) y al confirmar se crea uno nuevo.
                frappe.db.rollback(save_point="revertir_plan")
            hecho["planes"].append(p.name)
        for n in sub_boms:
            frappe.delete_doc("Subcontracting BOM", n, ignore_permissions=True)
            hecho["subcontracting_boms"].append(n)
        _en_orden([b.name for b in boms if b.docstatus == 1], lambda n: _cancelar("BOM", n))
        _en_orden([b.name for b in boms], lambda n: frappe.delete_doc("BOM", n, ignore_permissions=True))
        hecho["boms"] = [b.name for b in boms]
        for item in intermedios:
            frappe.db.savepoint("revertir_item")
            try:
                frappe.delete_doc("Item", item, ignore_permissions=True)
                hecho["articulos"].append(item)
            except Exception:
                # Lo usa algo más (otro costeo con el mismo producto, un movimiento
                # cancelado...): se queda; al volver a confirmar se reutiliza.
                frappe.db.rollback(save_point="revertir_item")
                hecho["articulos_conservados"].append(item)
    except Exception as e:
        frappe.db.rollback()
        frappe.throw(_("No se pudo revertir el flujo, no se cambió nada. Detalle: {0}").format(e),
                     title=_("No se pudo revertir"))

    frappe.db.set_value("Costeo", costeo, "costeo_status", "Orden de Venta")
    doc.add_comment("Comment", _(
        "Flujo de producción revertido para corregirlo. Se borraron: {0} plan(es), {1} Subcontracting BOM, "
        "{2} BOM y {3} artículo(s) de pieza intermedia."
    ).format(len(hecho["planes"]), len(hecho["subcontracting_boms"]), len(hecho["boms"]), len(hecho["articulos"])))
    frappe.db.commit()
    return {"ok": True, **hecho}


@frappe.whitelist()
def preparar_produccion(costeo: str, sales_order: str = None) -> dict:
    """Ejecuta toda la preparación de producción en un paso (idempotente por OV):
    BOMs → Subcontracting BOMs → Plan → Solicitud de material → OC de subcontratación → Work Orders.

    BOMs/Subcontracting BOMs son por producto, no por OV, así que se comparten entre
    todas las OV de un mismo costeo. El Plan sí es por OV: solo se salta si YA existe un
    plan para esta OV específica (no basta con que exista alguno para el costeo -- otra
    OV pudo haber creado el suyo antes)."""
    requiere_vista("preparacion", "flujo_produccion")
    existing = get_produccion_docs(costeo, sales_order)
    steps = []

    def run(label, fn, skip=False):
        if skip:
            steps.append({"label": label, "ok": True, "skipped": True, "detail": "Ya existía"})
            return
        try:
            r = fn() or {}
            # Cada paso reporta lo que creó con una llave distinta -- "creados" es la
            # de auto_materializar_subensamblajes; sin contemplarla, el resumen decía
            # "0 creado(s)" aunque hubiera creado los 30 artículos, y parecía que el
            # paso había fallado.
            created = (
                r.get("created")
                or r.get("creados")
                or r.get("purchase_orders")
                or ([r.get("name")] if r.get("name") else [])
            )
            errors = r.get("errors") or []
            detail = f"{len(created)} creado(s)"
            if errors:
                detail += f", {len(errors)} con aviso"
            steps.append({"label": label, "ok": not errors, "skipped": False, "detail": detail, "errors": errors})
        except Exception as e:
            steps.append({"label": label, "ok": False, "skipped": False, "detail": str(e), "errors": [str(e)]})

    # La automatización llega SOLO hasta el Production Plan. Los demás documentos
    # (solicitud de material, órdenes de trabajo, subcontratación) se generan DESDE
    # el plan, después de validarlo, para que queden asociados a él.
    # Los sub-ensamblajes (resultado de cada operación intermedia, sintético cuando
    # fusiona varios servicios) tienen que existir como Item antes de armar sus BOMs.
    # Es idempotente -- el frontend ya lo llama, esto cubre la llamada directa.
    run("Sub-ensamblajes", lambda: auto_materializar_subensamblajes(costeo))
    run("BOMs", lambda: crear_boms_spa(costeo))
    run("Subcontracting BOMs", lambda: crear_subcontracting_bom(costeo))
    run(
        "Plan de producción",
        lambda: desbloquear_plan_produccion(costeo, sales_order),
        skip=bool(existing.get("plan")),
    )

    # Solo se marca "En Producción" si de verdad se lograron crear (o ya existían)
    # los documentos base -- si algún paso falló (ver step["ok"]), avanzar el
    # estatus igual daría la falsa impresión de que la producción ya quedó
    # preparada cuando en realidad no hay BOMs/plan reales detrás.
    ok = all(s["ok"] for s in steps)
    if ok:
        frappe.db.set_value("Costeo", costeo, "costeo_status", "En Producción")
        # set_value no dispara eventos: el encargo de Flujo de producción se cierra aquí.
        from costeo_yelke.api.encargos import revisar
        revisar(costeo)
    return {"steps": steps, "ok": ok}


@frappe.whitelist()
def get_produccion_docs(costeo: str, sales_order: str = None) -> dict:
    """Documentos de producción ligados al costeo, agrupados para el panel.

    ``sales_order``, si se manda, es la OV activa elegida en el SPA -- el plan, las
    solicitudes de material y las OC (materiales y maquila) se filtran a SOLO lo que
    corresponde a esa OV en vez de mostrar todo lo del costeo mezclado (puede haber
    varias OV -- réplicas de pedidos recurrentes -- cada una con su propia producción)."""
    def parents_by_so(child_doctype, so):
        return list(dict.fromkeys(
            frappe.get_all(child_doctype, filters={"sales_order": so}, pluck="parent")
        ))

    def q(dt, fields, so_child=None):
        if not frappe.db.has_column(dt, "costeo"):
            return []
        filters = {"costeo": costeo}
        if sales_order:
            if dt == "Work Order":
                filters["sales_order"] = sales_order
            elif so_child:
                names = parents_by_so(so_child, sales_order)
                if not names:
                    return []
                filters["name"] = ["in", names]
        return frappe.get_all(dt, filters=filters, fields=fields, order_by="creation desc")

    if sales_order:
        plan_name = _get_plan_for_so(costeo, sales_order)
        plan = frappe.get_all(
            "Production Plan", filters={"name": plan_name}, fields=["name", "status", "docstatus"]
        ) if plan_name else []
    else:
        plan = q("Production Plan", ["name", "status", "docstatus"])

    mrs = q("Material Request", ["name", "status", "docstatus", "material_request_type"],
            so_child="Material Request Item")
    pos = q("Purchase Order", ["name", "status", "docstatus", "supplier", "supplier_name",
                               "grand_total", "currency", "is_subcontracted", "per_received"],
            so_child="Purchase Order Item")
    wos = q("Work Order", ["name", "status", "docstatus", "production_item", "qty", "produced_qty"])

    compras = [p for p in pos if not p.get("is_subcontracted")]
    maquila = [p for p in pos if p.get("is_subcontracted")]

    receipts = []
    po_names = [p["name"] for p in pos]
    if po_names:
        rows = frappe.get_all("Purchase Receipt Item",
                              filters={"purchase_order": ["in", po_names]},
                              fields=["parent"], distinct=True)
        rnames = list({r["parent"] for r in rows})
        if rnames:
            receipts = frappe.get_all("Purchase Receipt", filters={"name": ["in", rnames]},
                                      fields=["name", "status", "docstatus"], order_by="creation desc")

    return {
        "plan": plan[0] if plan else None,
        "material_requests": mrs,
        "compras": compras,
        "maquila": maquila,
        "work_orders": wos,
        "receipts": receipts,
    }


@frappe.whitelist()
def get_plan_detail(costeo: str, sales_order: str = None) -> dict:
    """Detalle del Production Plan ligado al costeo, para el panel Producir.

    ``sales_order``, si se manda, es la OV activa -- se busca el plan de ESA OV en vez
    del más reciente del costeo."""
    plan_name = None
    if sales_order:
        plan_name = _get_plan_for_so(costeo, sales_order)
    elif frappe.db.has_column("Production Plan", "costeo"):
        rows = frappe.get_all("Production Plan", filters={"costeo": costeo},
                              fields=["name"], order_by="creation desc", limit=1)
        plan_name = rows[0].name if rows else None
    if not plan_name:
        return {"plan": None}

    pp = frappe.get_doc("Production Plan", plan_name)

    # Consumo POR PRENDA tal como se capturó en el costeo, por producto terminado.
    # Es informativo: deja comprobar de un vistazo que el total que pide el plan
    # cuadra con lo costeado. Va como LISTA porque dos productos pueden compartir el
    # mismo material y cada uno lleva su propio consumo (una camisola 1.45 m y su
    # variante de talla 2.00 m, por ejemplo).
    #
    # OJO con las unidades: el plan pide en la UDM de COMPRA (el botón, en Mazo) y el
    # costeo captura en la de consumo (piezas), así que cada renglón trae la suya y no
    # hay que compararlas de frente.
    consumo_por_material = {}
    for r in frappe.get_all(
        "Costeo Producto Detalle",
        filters={"parent": costeo, "concept_type": "Materia Prima"},
        fields=["item", "finished_item", "internal_qty", "internal_uom"],
        order_by="idx asc",
    ):
        if not r.item:
            continue
        consumo_por_material.setdefault(r.item, []).append({
            "finished_item": r.finished_item,
            "item_name": frappe.db.get_value("Item", r.finished_item, "item_name") or r.finished_item,
            "qty": flt(r.internal_qty),
            "uom": r.internal_uom,
            "origen": "costeo",
        })

    # Un material puede venir en el plan SIN estar en el costeo: el plan explota el
    # BOM del artículo, y ese BOM pudo nacer de otro costeo o editarse aparte. En vez
    # de dejar el renglón mudo se saca su consumo del BOM y se marca el origen -- es
    # justo lo que conviene ver: el plan está comprando algo que este costeo no costeó.
    productos_costeo = [p.finished_item for p in
                        frappe.get_all("Costeo Producto", filters={"parent": costeo},
                                       fields=["finished_item"]) if p.finished_item]
    faltantes = {r.item_code for r in (pp.get("mr_items") or [])} - set(consumo_por_material)
    if faltantes:
        for fi in productos_costeo:
            bom = frappe.db.get_value(
                "BOM", {"item": fi, "is_active": 1, "is_default": 1}, ["name", "quantity"], as_dict=True)
            if not bom:
                continue
            por = flt(bom.quantity) or 1.0
            for b in frappe.get_all("BOM Item", filters={"parent": bom.name, "item_code": ["in", list(faltantes)]},
                                    fields=["item_code", "stock_qty", "stock_uom"]):
                consumo_por_material.setdefault(b.item_code, []).append({
                    "finished_item": fi,
                    "item_name": frappe.db.get_value("Item", fi, "item_name") or fi,
                    "qty": flt(b.stock_qty) / por,
                    "uom": b.stock_uom,
                    "origen": "bom",
                })

    # Tallas de cada producto según la OV («44 ×3 · 46 ×2 · 60 ×2»): el nombre de una
    # talla extra no las dice, y sin esto el plan no dejaba ver qué se va a producir.
    from costeo_yelke.api.tallas_ov import desglose_de_ov
    so_plan = pp.sales_orders[0].sales_order if pp.get("sales_orders") else None
    tallas_plan = {}
    generos = {t.finished_item: t.genero for t in frappe.get_all(
        "Costeo Producto Talla", filters={"parent": costeo}, fields=["finished_item", "genero"]) if t.genero}
    for code, filas in (desglose_de_ov(so_plan, generos) if so_plan else {}).items():
        # Agrupadas por género y en orden de talla, como en los formatos de impresión.
        grupos = {}
        for f in filas:
            if flt(f.get("cantidad")) > 0:
                grupos.setdefault(f.get("genero") or "", []).append(
                    {"talla": (f.get("talla") or "").strip(), "cantidad": cint(f.get("cantidad"))})
        orden = lambda t: (0, float(t["talla"])) if t["talla"].replace(".", "", 1).isdigit() else (1, t["talla"])
        tallas_plan[code] = [{"genero": g, "tallas": sorted(ts, key=orden)} for g, ts in grupos.items()]

    return {"plan": {
        "name": pp.name,
        "docstatus": pp.docstatus,
        "status": pp.status,
        "for_warehouse": pp.for_warehouse,
        "sales_order": pp.sales_orders[0].sales_order if pp.get("sales_orders") else None,
        "total_planned_qty": pp.total_planned_qty,
        "po_items": [{"name": r.name, "item_code": r.item_code, "planned_qty": r.planned_qty, "bom_no": r.bom_no,
                      "planned_qty_original": r.get("planned_qty_original") or r.planned_qty,
                      "planned_start_date": r.planned_start_date, "sales_order": r.sales_order,
                      "item_name": frappe.db.get_value("Item", r.item_code, "item_name") or r.item_code,
                      "tallas": tallas_plan.get(r.item_code) or []}
                     for r in pp.get("po_items") or []],
        "sub_assembly_items": [{"production_item": r.production_item, "qty": r.qty,
                                "type_of_manufacturing": r.type_of_manufacturing, "supplier": r.supplier}
                               for r in pp.get("sub_assembly_items") or []],
        "mr_items": [{"item_code": r.item_code, "quantity": r.quantity, "warehouse": r.warehouse,
                      "uom": r.uom, "consumo": consumo_por_material.get(r.item_code) or []}
                     for r in pp.get("mr_items") or []],
    }}


_QTY_TOLERANCIA_PCT = 0.05  # margen máximo permitido para "producir/comprar de más"


@frappe.whitelist()
def guardar_plan(plan: str, for_warehouse: str = None, items=None) -> dict:
    """``items``, si se manda, edita la cantidad a PRODUCIR de cada producto del plan
    (po_items.planned_qty) -- permite planear hasta un 5% más de lo que en realidad
    se necesita (para imprevistos: piezas defectuosas, muestras, etc.), nunca más.
    Como todo lo que sigue (sub-ensambles, Solicitud de Material, OC de
    subcontratación) sale de esta cantidad, subirla aquí es lo único que hace falta
    para que ese margen se refleje en TODO el flujo de producción sin tener que
    repetirlo lote por lote ni documento por documento."""
    requiere_vista("preparacion")
    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 0:
        frappe.throw(_("El plan ya está validado."))
    if for_warehouse:
        pp.for_warehouse = for_warehouse

    cambio_qty = False
    if items:
        rows = json.loads(items) if isinstance(items, str) else items
        by_name = {r.get("name"): r for r in rows if r.get("name")}
        has_original = frappe.db.has_column("Production Plan Item", "planned_qty_original")
        for it in pp.get("po_items") or []:
            r = by_name.get(it.name)
            if not r or r.get("planned_qty") is None:
                continue
            nueva_qty = flt(r.get("planned_qty"))
            original = (flt(it.get("planned_qty_original")) if has_original else 0) or flt(it.planned_qty)
            limite = original * (1 + _QTY_TOLERANCIA_PCT)
            if nueva_qty > limite + 0.001:
                frappe.throw(_(
                    "La cantidad a producir de {0} ({1}) excede el máximo permitido -- hasta 5% más de lo requerido ({2})."
                ).format(it.item_code, nueva_qty, round(limite, 2)))
            if abs(nueva_qty - flt(it.planned_qty)) > 0.001:
                it.planned_qty = nueva_qty
                cambio_qty = True

    if cambio_qty and pp.for_warehouse:
        # Recalcula sub-ensambles y materiales según la nueva cantidad -- si no, la
        # Solicitud de Material seguiría reflejando la cantidad vieja aunque aquí ya
        # se haya subido el plan.
        try:
            pp.get_sub_assembly_items()
        except Exception:
            pass
        _fill_mr_items_from_inventory(pp, pp.for_warehouse)

    pp.flags.ignore_permissions = True
    pp.save()
    return {"name": pp.name}


@frappe.whitelist()
def plan_obtener_materias_primas(plan: str, warehouse: str = None) -> dict:
    """Re-ejecuta 'Obtener materias primas para comprar' sobre un plan en borrador."""
    requiere_vista("preparacion")
    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 0:
        frappe.throw(_("El plan ya está validado."))
    if warehouse:
        pp.for_warehouse = warehouse
    _fill_mr_items_from_inventory(pp, pp.for_warehouse)
    pp.flags.ignore_permissions = True
    pp.save()
    return {"name": pp.name, "mr_items": len(pp.get("mr_items") or [])}


def _mrs_activos_del_plan(plan):
    """Nombres de Solicitud de Material ligadas a este plan, SIN las canceladas --
    una Solicitud cancelada (ej. se rehízo "limpio" tras un error, ver
    mr_dividir_en_lotes_por_piezas) deja sus renglones vivos en la tabla hija
    (Frappe no los borra al cancelar el padre), así que filtrar solo por
    `production_plan` los sigue arrastrando. Bug real encontrado en vivo: la
    Solicitud vieja cancelada se sumaba junto a la nueva en get_recibos, doblando
    el total y haciendo que la barra de materia prima marcara la mitad de lo que
    debía."""
    return list(dict.fromkeys(
        frappe.get_all(
            "Material Request Item",
            filters={"production_plan": plan, "docstatus": ["!=", 2]},
            pluck="parent",
        )
    ))


@frappe.whitelist()
def plan_crear_solicitud_material(plan: str) -> dict:
    """Crea las Solicitudes de Material DESDE el plan (nativo, quedan asociadas) y
    pre-llena el PROVEEDOR por materia prima tomándolo del Costeo (como la versión Desk),
    para habilitar la creación de una OC por proveedor."""
    requiere_vista("preparacion")
    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 1:
        frappe.throw(_("Valida el plan primero."))
    pp.make_material_request()
    mrs = _mrs_activos_del_plan(plan)
    # make_material_request() es el mapper nativo de ERPNext -- no conoce el campo
    # custom 'costeo', así que hay que ponerlo aparte (igual que crear_solicitud_material)
    # para que la Solicitud quede vinculada al Costeo y aparezca en su detalle/listas.
    if pp.get("costeo") and mrs and frappe.db.has_column("Material Request", "costeo"):
        for mr_name in mrs:
            frappe.db.set_value("Material Request", mr_name, "costeo", pp.get("costeo"))
    _asignar_proveedores_a_mrs(pp.get("costeo"), mrs)
    # Cada material en su UDM base (la de almacén): la de compra (Mazo, Rollo…) solo
    # se usa en la orden de compra, en paquetes completos (mr_crear_oc). ERPNext arma la
    # solicitud en la UDM de compra del artículo si tiene una.
    for mr_name in mrs:
        mr_doc = frappe.get_doc("Material Request", mr_name)
        if mr_doc.docstatus == 0 and _pasar_a_uom_almacen(mr_doc):
            mr_doc.flags.ignore_permissions = True
            mr_doc.save()
    # Guarda la cantidad EXACTA calculada (antes de que alguien la edite) -- es la
    # base contra la que se valida el margen de "hasta 5% más" al guardar la solicitud.
    if mrs and frappe.db.has_column("Material Request Item", "qty_original"):
        for mr_name in mrs:
            for it in frappe.get_all("Material Request Item", filters={"parent": mr_name}, fields=["name", "qty"]):
                frappe.db.set_value("Material Request Item", it.name, "qty_original", it.qty, update_modified=False)
    return {"ok": True, "material_requests": mrs}


def _asignar_proveedores_a_mrs(costeo, mr_names):
    """Pone el proveedor en cada línea de materia prima: primero el del Costeo
    (costeo_producto_detalle, tipo Materia Prima), luego el proveedor por defecto del Item."""
    if not costeo or not mr_names or not frappe.db.has_column("Material Request Item", "supplier"):
        return
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _build_raw_material_supplier_map

    doc = frappe.get_doc("Costeo", costeo)
    supplier_map = _build_raw_material_supplier_map(doc.as_dict())
    company = doc.get("compañia")

    for mr_name in mr_names:
        items = frappe.get_all("Material Request Item", filters={"parent": mr_name},
                               fields=["name", "item_code", "supplier"])
        for it in items:
            if it.supplier:
                continue
            sup = (
                supplier_map.get(it.item_code)
                or frappe.db.get_value("Item Default", {"parent": it.item_code, "company": company}, "default_supplier")
                or frappe.db.get_value("Item Default", {"parent": it.item_code}, "default_supplier")
            )
            if sup:
                frappe.db.set_value("Material Request Item", it.name, "supplier", sup, update_modified=False)
    frappe.db.commit()


@frappe.whitelist()
def get_solicitud_material(plan: str) -> dict:
    """MR(s) ligadas al plan + detalle de la principal, para la pestaña Solicitud de material."""
    mr_names = _mrs_activos_del_plan(plan)
    if not mr_names:
        return {"material_requests": [], "detail": None}

    has_sup = frappe.db.has_column("Material Request Item", "supplier")
    has_rate = frappe.db.has_column("Material Request Item", "rate")
    mrs = frappe.get_all(
        "Material Request", filters={"name": ["in", mr_names]},
        fields=["name", "status", "docstatus", "material_request_type", "transaction_date", "schedule_date"],
        order_by="creation asc",
    )
    primary = frappe.get_doc("Material Request", mr_names[0])
    costeo_mr = primary.get("costeo") if primary.meta.has_field("costeo") else None
    # Fecha requerida de cada lote: la de sus órdenes de compra de materia prima (se
    # captura al dividir la solicitud); si aún no hay, la del lote del costeo.
    fechas_lote = {}
    if costeo_mr:
        fechas_lote = {l: f for l, f in frappe.get_all("Costeo Lote", filters={"parent": costeo_mr},
                                                         fields=["lote_ref", "schedule_date"], as_list=True) if f}
        for l, f in frappe.db.sql("""select po.lote_ref, min(po.schedule_date) from `tabPurchase Order` po
                where po.costeo = %s and po.docstatus < 2 and ifnull(po.is_subcontracted, 0) = 0
                  and ifnull(po.lote_ref, '') != '' group by po.lote_ref""", (costeo_mr,)):
            fechas_lote[l] = f
    detail = {
        "name": primary.name,
        "docstatus": primary.docstatus,
        "status": primary.status,
        "material_request_type": primary.material_request_type,
        "transaction_date": str(primary.transaction_date) if primary.transaction_date else "",
        "schedule_date": str(primary.schedule_date) if primary.schedule_date else "",
        "company": primary.company,
        "items": [{
            "name": it.name, "item_code": it.item_code, "item_name": it.item_name,
            "qty": it.qty, "uom": it.uom, "conversion_factor": flt(it.conversion_factor) or 1,
            "warehouse": it.warehouse,
            "supplier": (it.get("supplier") if has_sup else ""),
            # None (no 0) cuando nadie ha forzado un precio -- el campo es Currency y
            # Frappe guarda 0.0 por default en la fila si nunca se ha tocado, no NULL;
            # sin este ajuste el campo se ve en pantalla como "$0" (parece un dato
            # capturado) en vez de vacío con el placeholder "Auto" (se va a jalar solo
            # al generar la OC). guardar_solicitud_material ya hace el mismo ajuste
            # en sentido inverso al guardar (flt(...) or None).
            "rate": (flt(it.get("rate")) or None if has_rate else None),
            "qty_original": it.get("qty_original") or it.qty,
            # Para agrupar la tabla por lote en pantalla, con la fecha del LOTE (Costeo
            # Lote): la de la línea de la solicitud es la de su creación.
            "lote_ref": it.get("lote_ref") or "",
            "schedule_date": str(fechas_lote.get(it.get("lote_ref")) or ""),
        } for it in primary.items],
    }
    detail["linked_ocs"] = list(dict.fromkeys(
        frappe.get_all("Purchase Order Item", filters={"material_request": primary.name}, pluck="parent")
    ))
    detail["linked_rfqs"] = list(dict.fromkeys(
        frappe.get_all("Request for Quotation Item", filters={"material_request": primary.name}, pluck="parent")
    ))
    detail["linked_sqs"] = list(dict.fromkeys(
        frappe.get_all("Supplier Quotation Item", filters={"material_request": primary.name}, pluck="parent")
    ))
    return {"material_requests": mrs, "detail": detail}


def _uom_conversion_factor(item_code, uom, stock_uom=None):
    """Factor de conversión de `uom` a la UDM de almacén del artículo -- SOLO si `uom`
    es la propia stock_uom o una conversión ya dada de alta en el artículo (Item.uoms,
    ver item_api.save_item_uoms/get_item_uoms). None si esa UDM no está permitida para
    este artículo -- así el cambio de UDM en Solicitud de Material nunca inventa una
    conversión que no se haya capturado ahí."""
    stock_uom = stock_uom or frappe.db.get_value("Item", item_code, "stock_uom")
    if uom == stock_uom:
        return 1.0
    factor = frappe.db.get_value(
        "UOM Conversion Detail", {"parent": item_code, "parenttype": "Item", "uom": uom}, "conversion_factor"
    )
    return flt(factor) if factor else None


def _convertir_uom_compra(item_code, qty_actual, conversion_factor_actual, nuevo_uom):
    """Recalcula qty + conversion_factor al cambiar la UDM de una línea de compra --
    misma cuenta que ya usa guardar_documento_compra, extraída aquí para que
    preview_conversion_uom_oc (recálculo instantáneo en el navegador, sin esperar a
    Guardar) y el guardado real compartan la MISMA lógica, nunca dos copias que se
    puedan desincronizar.

    Conserva la misma cantidad REAL de material (en stock_uom) -- si no, la cantidad
    capturada en la unidad vieja se reinterpreta tal cual en la nueva, pidiendo en
    silencio más o menos material del que en realidad se necesita. Si la nueva UDM
    es "de paquete" para este artículo (ver _es_compra_por_paquete), redondea hacia
    arriba al entero más cercano.

    Regresa (qty_nueva, conversion_factor_nuevo, stock_uom_real)."""
    stock_uom_real = frappe.db.get_value("Item", item_code, "stock_uom")
    factor_anterior = flt(conversion_factor_actual) or 1.0
    factor = _uom_conversion_factor(item_code, nuevo_uom, stock_uom=stock_uom_real)
    factor_nuevo = factor if factor else 1.0
    stock_qty_actual = flt(qty_actual) * factor_anterior
    qty_nueva = stock_qty_actual / factor_nuevo if factor_nuevo else stock_qty_actual
    if _es_compra_por_paquete(item_code, nuevo_uom):
        qty_nueva = math.ceil(qty_nueva - 1e-6)
    return qty_nueva, factor_nuevo, stock_uom_real


def _uom_compra_por_defecto(item_code, supplier=None, costeo_doc=None):
    """UDM en la que se COMPRA un material por defecto: la de la última compra en este
    costeo; si aquí no se ha comprado, la de la última compra de ese material en
    cualquier proyecto; luego la que se capturó en el costeo (supplier_uom, preferente
    la del mismo proveedor) y la UDM de compra del artículo (Item.purchase_uom).
    Solo vale si el artículo tiene esa conversión dada de alta. Regresa
    (uom, factor) o (None, None) cuando la de compra es la misma de almacén."""
    stock_uom, purchase_uom = frappe.db.get_value("Item", item_code, ["stock_uom", "purchase_uom"]) or (None, None)
    candidatas = []
    if costeo_doc and costeo_doc.get("name") and frappe.db.has_column("Purchase Order", "costeo"):
        # Lo que ya se compró en ESTE costeo manda: si el lote 1 se pidió en Rollo,
        # el lote 2 también (el costeo puede traer Metro aunque se compre en rollo).
        previas = frappe.db.sql("""
            select poi.uom from `tabPurchase Order Item` poi
            join `tabPurchase Order` po on po.name = poi.parent
            where po.costeo = %s and po.docstatus < 2 and ifnull(po.is_subcontracted, 0) = 0
              and poi.item_code = %s and poi.uom != %s
            order by (po.supplier = %s) desc, po.creation desc""",
            (costeo_doc.name, item_code, stock_uom, supplier or ""), pluck=True)
        candidatas += previas[:1]
    # Si en este costeo todavía no se compra, la última compra de ese material en
    # cualquier proyecto (la tela se compra en Rollo aunque el costeo diga Metro).
    # Si esa última compra fue en la base, no se propone otra.
    ultima = frappe.db.sql("""
        select poi.uom from `tabPurchase Order Item` poi
        join `tabPurchase Order` po on po.name = poi.parent
        where po.docstatus = 1 and ifnull(po.is_subcontracted, 0) = 0 and poi.item_code = %s
        order by (po.supplier = %s) desc, po.transaction_date desc, po.creation desc limit 1""",
        (item_code, supplier or ""), pluck=True)
    if ultima and ultima[0] == stock_uom and not candidatas:
        return None, None
    candidatas += ultima
    if costeo_doc:
        filas = [d for d in costeo_doc.get("costeo_producto_detalle") or []
                 if d.item == item_code and d.get("supplier_uom")]
        filas.sort(key=lambda d: 0 if supplier and d.supplier == supplier else 1)
        candidatas += [d.supplier_uom for d in filas]
    candidatas.append(purchase_uom)
    for uom in candidatas:
        if not uom or uom == stock_uom:
            continue
        factor = _uom_conversion_factor(item_code, uom, stock_uom=stock_uom)
        if factor:
            return uom, factor
    return None, None


def _pasar_a_uom_almacen(doc):
    """Pasa los renglones de una Solicitud de Material a la UDM de almacén (la base):
    botones en Pieza, no en Mazo. La UDM de compra y el redondeo a paquetes completos
    solo aplican en la orden de compra (_pasar_a_uom_compra, mr_crear_oc): un mazo no
    se divide, así que en la solicitud 13.02 mazos no significaban nada. Conserva la
    cantidad real de material. Regresa cuántos renglones cambió."""
    cambiados = 0
    for it in doc.get("items") or []:
        if not it.item_code:
            continue
        stock_uom = it.get("stock_uom") or frappe.db.get_value("Item", it.item_code, "stock_uom")
        if not it.uom or it.uom == stock_uom:
            continue
        cf = flt(it.conversion_factor) or 1.0
        qty = flt(it.qty) * cf
        # 13.022569 Mazo × 1,728 = 22,502.9992: el residuo es del redondeo de la UDM vieja.
        qty = float(round(qty)) if abs(qty - round(qty)) < 0.01 else round(qty, 6)
        if it.get("qty_original"):
            orig = flt(it.qty_original) * cf
            it.qty_original = float(round(orig)) if abs(orig - round(orig)) < 0.01 else round(orig, 6)
        it.uom, it.stock_uom, it.conversion_factor = stock_uom, stock_uom, 1.0
        it.qty = it.stock_qty = qty
        cambiados += 1
    return cambiados


def _pasar_a_uom_compra(doc, costeo_doc=None, redondear_paquete=False):
    """Pasa los renglones de una Solicitud de Material u Orden de Compra que vienen en
    la UDM de almacén (botones en Pieza) a la UDM de compra por defecto
    (_uom_compra_por_defecto: el Mazo del costeo). Conserva la cantidad REAL de
    material; en la orden, una UDM de paquete completo se redondea hacia arriba (en la
    solicitud no: ahí se guardan fracciones a propósito, ver mr_crear_oc). Un renglón
    que ya trae otra UDM (alguien la eligió) no se toca. Regresa cuántos cambió."""
    cambiados = 0
    for it in doc.get("items") or []:
        stock_uom = it.get("stock_uom") or frappe.db.get_value("Item", it.item_code, "stock_uom")
        if not it.item_code:
            continue
        if it.uom and it.uom != stock_uom:
            # Ya viene en la de compra (la solicitud guarda 13.04 Mazo): en la orden,
            # un paquete completo no se pide en fracción.
            if redondear_paquete and _es_compra_por_paquete(it.item_code, it.uom) \
                    and abs(flt(it.qty) - round(flt(it.qty))) > 1e-6:
                it.qty = math.ceil(flt(it.qty) - 1e-6)
                it.stock_qty = flt(it.qty) * (flt(it.conversion_factor) or 1.0)
                cambiados += 1
            continue
        uom, factor = _uom_compra_por_defecto(it.item_code, it.get("supplier") or doc.get("supplier"), costeo_doc)
        if not uom:
            continue
        stock_qty = flt(it.get("stock_qty")) or flt(it.qty) * (flt(it.conversion_factor) or 1.0)
        qty = stock_qty / factor
        if redondear_paquete and _es_compra_por_paquete(it.item_code, uom):
            qty = math.ceil(qty - 1e-6)
        it.uom = uom
        it.conversion_factor = factor
        it.qty = round(qty, 6)
        it.stock_qty = flt(it.qty) * factor
        cambiados += 1
    return cambiados


def _es_compra_por_paquete(item_code, uom=None):
    """True si, en ESA UDM puntual, este artículo se compra en paquetes completos --
    no se puede pedir una fracción a un proveedor (ej. Mazo/Gruesa/Pieza para
    botones, Rollo para una cinta que normalmente se compra suelta por metro). False
    para materiales/UDM continuas (metro, kilo...), donde una fracción SÍ es una
    compra real y válida. Es una propiedad del PAR (artículo, UDM), no solo del
    artículo -- la misma cinta puede comprarse suelta (Metro, fraccionable) o en
    rollo cerrado (Rollo, entero), y un artículo cuya UDM base ya es un paquete
    (botones en Mazo) puede tener ADEMÁS otras UDM de paquete (Gruesa, Pieza).

    Si `uom` es la propia stock_uom del artículo (o no se indica), se consulta el
    campo del ARTÍCULO (Item.compra_por_paquete_completo) -- la stock_uom no tiene
    fila propia en UOM Conversion Detail (ver save_item_uoms), así que no hay dónde
    más guardarlo. Para cualquier otra UDM, se consulta su propia fila (UOM
    Conversion Detail.compra_por_paquete_completo, ver item_api.get_item_uoms/
    save_item_uoms).

    Se intentó primero marcar esto en la UDM misma (`UOM.must_be_whole_number`),
    pero ERPNext lo valida nativamente en cualquier documento (incluida la
    Solicitud de Material, que guarda cantidades fraccionarias por lote a
    propósito, incluso en la stock_uom) -- por eso vive aquí, no ahí."""
    if not item_code:
        return False
    stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
    if not uom or uom == stock_uom:
        return bool(frappe.db.get_value("Item", item_code, "compra_por_paquete_completo"))
    return bool(frappe.db.get_value(
        "UOM Conversion Detail",
        {"parent": item_code, "parenttype": "Item", "uom": uom},
        "compra_por_paquete_completo",
    ))


@frappe.whitelist()
def guardar_solicitud_material(mr: str, items=None, schedule_date=None) -> dict:
    """Guarda ediciones de la MR en borrador -- SOLO proveedor y cantidad por línea, más
    la fecha. Para no confundir con dos lugares donde "se supone" que se ajusta lo mismo,
    ni la UDM ni el precio se tocan aquí: la Solicitud es el total real que sale del
    costeo, igual para cualquier proveedor. Ambos ajustes viven en la Orden de Compra que
    se genera desde esta MR (ver guardar_documento_compra) -- ahí sí importa el proveedor
    específico que se haya elegido, con su propia UDM y su propio precio.

    La cantidad se puede mover hasta un 5% de lo que en realidad se necesita
    (qty_original, capturada al crear la solicitud) -- de más (mermas/control de
    calidad) o de menos (ej. comprar en múltiplos/rollos cerrados) -- sin dejar que se
    dispare a lo que sea."""
    requiere_vista("preparacion")
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 0:
        frappe.throw(_("La solicitud ya está validada; no se puede editar."))
    if schedule_date:
        # También en cada renglón: ERPNext recalcula la fecha del encabezado con la más
        # temprana de los renglones, y si solo se cambiaba arriba regresaba a la de hoy.
        doc.schedule_date = schedule_date
        for it in doc.items:
            it.schedule_date = schedule_date
    if items:
        rows = json.loads(items) if isinstance(items, str) else items
        by_name = {r.get("name"): r for r in rows if r.get("name")}
        has_sup = frappe.db.has_column("Material Request Item", "supplier")
        has_original = frappe.db.has_column("Material Request Item", "qty_original")
        for it in doc.items:
            r = by_name.get(it.name)
            if not r:
                continue
            # Ni "uom" ni "rate" se aceptan aquí aunque lleguen en el payload -- se
            # ignoran a propósito (ver docstring). Se ajustan en la Orden de Compra.
            if r.get("qty") is not None:
                nueva_qty = flt(r.get("qty"))
                original = (flt(it.get("qty_original")) if has_original else 0) or flt(it.qty)
                limite_sup = original * (1 + _QTY_TOLERANCIA_PCT)
                limite_inf = original * (1 - _QTY_TOLERANCIA_PCT)
                if nueva_qty > limite_sup + 0.001 or nueva_qty < limite_inf - 0.001:
                    frappe.throw(_(
                        "La cantidad de {0} ({1}) se sale del margen permitido -- hasta 5% de más o de menos de lo requerido ({2} a {3})."
                    ).format(it.item_code, nueva_qty, round(limite_inf, 2), round(limite_sup, 2)))
                it.qty = nueva_qty
            if has_sup:
                it.supplier = r.get("supplier") or None
    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


def _precio_costeo_material(costeo, item_code):
    """Precio y UDM con los que se costeó este material (costeo_producto_detalle,
    renglones de Materia Prima) -- fuente PREFERIDA para la OC (ver _precio_para_oc),
    mientras la UDM de la OC no haya cambiado frente a la que se costeó."""
    if not costeo:
        return None, None
    rows = frappe.get_all(
        "Costeo Producto Detalle",
        filters={"parent": costeo, "concept_type": "Materia Prima", "item": item_code},
        fields=["unit_price", "internal_uom"],
        order_by="idx asc",
    )
    for r in rows:
        if flt(r.unit_price):
            # unit_price siempre es por UDM base (Costeo.derivar_precio_unitario): sin
            # internal_uom capturada, es la de almacén -- si no, $65/Metro se tomaba
            # como $65/Rollo al proponer la OC en Rollo.
            return flt(r.unit_price), r.internal_uom or frappe.db.get_value("Item", item_code, "stock_uom")
    return None, None


def _ultimo_precio_proveedor(item_code, supplier, uom=None):
    """El precio MÁS RECIENTE que se tiene de este artículo con este proveedor, de
    cualquiera de las fuentes donde nace un precio real:

    - Presupuesto de Proveedor (Supplier Quotation) validado: la respuesta a una
      solicitud de cotización.
    - Item Price de compra con ese `supplier`: el que se captura al dar de alta el
      artículo (un precio por cada múltiplo de compra), el que se refresca solo al
      validar cada OC (overrides/purchase_order.registrar_precios_oficiales) o uno
      capturado a mano en ERPNext. Los vencidos (valid_upto pasado) no cuentan.

    Gana el más nuevo (fecha de su última modificación), no una fuente fija: una OC
    validada después de un presupuesto viejo trae el precio vigente. Un precio en otra
    UDM se convierte con los factores reales del artículo (pieza -> mazo); si alguna
    de las dos UDM no tiene conversión dada de alta, ese precio no se usa."""
    if not item_code or not supplier:
        return None
    stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
    factor_destino = _uom_conversion_factor(item_code, uom, stock_uom=stock_uom) if uom else 1.0
    if not factor_destino:
        return None

    destino = uom or stock_uom
    candidatos = []   # (fecha, ¿ya venía en la UDM pedida?, precio en la UDM pedida)
    sq = frappe.qb.DocType("Supplier Quotation")
    sqi = frappe.qb.DocType("Supplier Quotation Item")
    filas_sq = (
        frappe.qb.from_(sqi).join(sq).on(sqi.parent == sq.name)
        .select(sqi.base_rate.as_("rate"), sqi.uom, sqi.conversion_factor, sq.modified)  # en pesos
        .where((sqi.item_code == item_code) & (sq.supplier == supplier) & (sq.docstatus == 1))
    ).run(as_dict=True)
    for r in filas_sq:
        if not flt(r.rate):
            continue
        factor = flt(r.conversion_factor) or _uom_conversion_factor(item_code, r.uom, stock_uom=stock_uom)
        if factor:
            candidatos.append((r.modified, (r.uom or stock_uom) == destino, flt(r.rate) / factor * factor_destino))

    hoy = frappe.utils.getdate()
    for r in frappe.get_all(
        "Item Price", filters={"item_code": item_code, "buying": 1, "supplier": supplier},
        fields=["price_list_rate", "uom", "valid_upto", "modified"],
    ):
        if not flt(r.price_list_rate) or (r.valid_upto and frappe.utils.getdate(r.valid_upto) < hoy):
            continue
        factor = _uom_conversion_factor(item_code, r.uom or stock_uom, stock_uom=stock_uom)
        if factor:
            candidatos.append((r.modified, (r.uom or stock_uom) == destino,
                               flt(r.price_list_rate) / factor * factor_destino))

    if not candidatos:
        return None
    # El más nuevo; empatados (el alta crea el de la pieza y el del mazo a la vez), el
    # que ya está en la UDM pedida, sin conversión de por medio.
    return round(max(candidatos, key=lambda c: (c[0], c[1]))[2], 6)


def _precio_para_oc(item_code, supplier, company=None, costeo=None, uom=None):
    """Precio para la OC, en orden de preferencia:

    1. El precio más reciente con ESE proveedor (_ultimo_precio_proveedor): su
       presupuesto validado, el que se capturó al dar de alta el artículo, el de su
       última OC validada o uno capturado a mano -- gana el más nuevo, convertido a
       la UDM de la línea.
    2. El precio con el que se costeó este material -- mientras ese proveedor no
       tenga ninguno de los anteriores. Si la UDM de esta línea de la OC ya no es la
       misma con la que se costeó, el precio se CONVIERTE proporcional al factor de
       conversión real del artículo (ver _uom_conversion_factor) -- ej. se costeó a
       $65/Metro, el artículo tiene registrado 1 Rollo = 100 Metro, la línea está en
       Rollo -> $6,500/Rollo. Si no hay un factor de conversión real para alguna de
       las dos UDM, no se adivina -- se pasa a la regla 3.
    3. Precio de lista / última compra (comportamiento nativo), como último recurso.
       Si se pidió una UDM puntual y el precio encontrado es de OTRA UDM, no se usa
       tal cual (ver _get_buying_rate) -- un precio de lista en Metro no es el mismo
       número en Rollo."""
    if supplier:
        ultimo = _ultimo_precio_proveedor(item_code, supplier, uom=uom)
        if ultimo:
            return ultimo
    precio_costeo, uom_costeo = _precio_costeo_material(costeo, item_code)
    if precio_costeo:
        if not uom or not uom_costeo or uom == uom_costeo:
            return precio_costeo
        # La UDM de la línea ya no es la del costeo -- convertir proporcional al
        # factor real de conversión del artículo (nunca inventado: si alguna de las
        # dos UDM no tiene una conversión real dada de alta, no se convierte).
        stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
        factor_costeo = 1.0 if uom_costeo == stock_uom else _uom_conversion_factor(item_code, uom_costeo, stock_uom=stock_uom)
        factor_nueva = 1.0 if uom == stock_uom else _uom_conversion_factor(item_code, uom, stock_uom=stock_uom)
        if factor_costeo and factor_nueva:
            return flt(precio_costeo) * flt(factor_nueva) / flt(factor_costeo)
    from costeo_yelke.api.costeo_template_api import _get_buying_rate
    return _get_buying_rate(item_code, supplier, uom=uom)


@frappe.whitelist()
def marcar_proveedor_sin_alta_sat(po: str, sin_alta: int = 0) -> dict:
    """Desde la orden a taller: marca si el proveedor está o no dado de alta en el SAT
    (dato del PROVEEDOR, vale para todas sus órdenes nuevas) y, si esta orden sigue en
    borrador, le quita o le pone el IVA. Una orden ya validada no se toca."""
    requiere_vista("preparacion", "talleres")
    sin_alta = cint(sin_alta)
    doc = frappe.get_doc("Purchase Order", po)
    if not frappe.db.has_column("Supplier", "sin_alta_sat"):
        frappe.throw(_("Falta el campo del proveedor (patch v0_2_65)."))
    frappe.db.set_value("Supplier", doc.supplier, "sin_alta_sat", sin_alta)
    if doc.docstatus == 0:
        flete = [r for r in (doc.get("taxes") or []) if r.description == FLETE_DESCRIPTION]
        doc.set("taxes", flete)
        doc.taxes_and_charges = None
        if not sin_alta:
            _aplicar_impuestos_doc(doc)
        doc.flags.ignore_permissions = True
        doc.save()
    return {"sin_alta_sat": sin_alta, "docstatus": doc.docstatus, "net_total": doc.net_total,
            "total_taxes_and_charges": doc.total_taxes_and_charges, "grand_total": doc.grand_total}


def _aplicar_impuestos_doc(doc):
    """Aplica la plantilla de impuestos de compra que le toca al PROVEEDOR del documento
    (formal / con retención / informal, ver costeo._get_purchase_tax_template) si el doc
    aún no tiene impuestos. La fila de flete ("Flete / Envío") no cuenta como impuesto:
    antes, si el flete se capturaba primero, el IVA ya nunca se aplicaba."""
    from costeo_yelke.api.fletes import FLETE_IVA_DESCRIPTION
    if any(r.description not in (FLETE_DESCRIPTION, FLETE_IVA_DESCRIPTION) for r in (doc.get("taxes") or [])):
        return False
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _get_purchase_tax_template
    from erpnext.controllers.accounts_controller import get_taxes_and_charges
    template = _get_purchase_tax_template(doc.company, doc.get("supplier"))
    if not template:
        return False
    flete = [r for r in (doc.get("taxes") or []) if r.description == FLETE_DESCRIPTION]
    doc.set("taxes", [])
    doc.taxes_and_charges = template
    for t in get_taxes_and_charges("Purchase Taxes and Charges Template", template) or []:
        doc.append("taxes", t)
    for r in flete:
        doc.append("taxes", r)
    return True


def _aplicar_precios_oc(po_names):
    for po_name in po_names:
        po = frappe.get_doc("Purchase Order", po_name)
        if po.docstatus != 0:
            continue
        costeo = po.get("costeo") if po.meta.get_field("costeo") else None
        # Los precios salen en pesos; una OC en dólares los lleva a su tipo de cambio.
        tc = (flt(po.conversion_rate) or 1.0) if po.currency != _moneda_compania(po.company) else 1.0
        changed = False
        for it in po.items:
            precio = _precio_para_oc(it.item_code, po.supplier, po.company, costeo=costeo, uom=it.uom)
            if precio is not None and abs(flt(precio) / tc - flt(it.rate)) > 0.000001:
                it.rate = flt(precio) / tc
                changed = True
        if _aplicar_impuestos_doc(po):
            changed = True
        if changed:
            po.flags.ignore_permissions = True
            po.save()  # recalcula totales e impuestos


@frappe.whitelist()
def mr_crear_oc(mr: str, items=None, schedule_date=None, lote_ref: str = None) -> dict:
    """Crea Orden(es) de Compra desde la MR (una OC por proveedor) y jala el precio (ver
    _precio_para_oc): primero el Presupuesto de Proveedor validado si existe (flujo
    normal opcional del ERP), si no el precio oficial ya registrado con ese proveedor
    puntual, si no el precio con el que se costeó el material (mientras la UDM no haya
    cambiado), si no la lista de precios / última compra.

    Sin `items`, mapea todo el saldo pendiente de la MR (comportamiento nativo). Con
    `items` ([{item_code, qty}]), crea un LOTE parcial: cada OC generada se recorta a
    solo esos materiales y esas cantidades -- se puede llamar varias veces mientras
    quede saldo, para escalonar la compra de materia prima en tandas (igual patrón que
    las Órdenes de Subcontratación parciales). ERPNext solo actualiza el saldo
    comprometido de la MR al VALIDAR la OC, así que a partir del segundo lote siempre
    hay que indicar `items` explícitamente -- si no, podría volver a mapear el saldo
    completo mientras el lote anterior siga en borrador.

    `schedule_date` (opcional): fecha requerida de este lote -- se aplica a la OC y a
    cada una de sus líneas. `lote_ref` (opcional) correlaciona esta OC con el lote de
    subcontratación del mismo nombre (ver get_lotes_produccion)."""
    requiere_vista("materia")
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 1:
        frappe.throw(_("Valida la solicitud primero."))

    existing_po_items = frappe.get_all(
        "Purchase Order Item", filters={"material_request": mr, "docstatus": ["<", 2]},
        fields=["item_code", "qty", "conversion_factor", "material_request_item"],
    )
    if not items and existing_po_items:
        frappe.throw(_(
            "Ya existe una orden de compra para esta solicitud. Indica la cantidad del nuevo lote."
        ))

    qty_by_item = None
    redondeos_aplicados = {}
    if items:
        rows = json.loads(items) if isinstance(items, str) else items
        qty_by_item = {r.get("item_code"): flt(r.get("qty")) for r in rows if r.get("item_code")}
        # STOCK_UOM del material, no la qty cruda de la línea -- si una OC anterior
        # cambió de UDM (ver guardar_documento_compra), su qty por sí sola ya no es
        # comparable directo contra el total de la MR (que siempre está en stock_uom).
        comprometido_stock = {}
        cubiertos_por_item = {}
        for r in existing_po_items:
            comprometido_stock[r.item_code] = comprometido_stock.get(r.item_code, 0) + flt(r.qty) * (flt(r.conversion_factor) or 1)
            if r.material_request_item:
                cubiertos_por_item.setdefault(r.item_code, set()).add(r.material_request_item)
        # Un mismo artículo puede tener VARIAS líneas en la MR (una por lote, tras
        # mr_dividir_en_lotes) -- el saldo disponible es la SUMA de todas esas líneas,
        # no la de una sola (si no, un lote se comparaba contra el tamaño de otro).
        # Todo se compara en UNIDAD DE INVENTARIO: la línea de la MR puede venir en
        # unidad de compra (botones en Mazo = 1,728 piezas) y lo ya pedido se suma en
        # piezas -- restar uno del otro sin convertir dejaba el lote 2 sin botones.
        # `qty` de cada material llega en la unidad de SU línea de la MR.
        total_mr = {}
        cf_mr, uom_mr = {}, {}
        for it in doc.items:
            if it.item_code in qty_by_item:
                cf = flt(it.conversion_factor) or 1.0
                total_mr[it.item_code] = total_mr.get(it.item_code, 0) + flt(it.qty) * cf
                cf_mr.setdefault(it.item_code, cf)
                uom_mr.setdefault(it.item_code, it.uom)
        costeo_mr = doc.get("costeo") if doc.meta.has_field("costeo") else None
        costeo_doc_mr = frappe.get_doc("Costeo", costeo_mr) if costeo_mr and frappe.db.exists("Costeo", costeo_mr) else None
        proveedor_mr = {it.item_code: it.get("supplier") for it in doc.items}
        for item_code, qty in list(qty_by_item.items()):
            cf = cf_mr.get(item_code, 1.0)
            # La solicitud viene en la UDM base (piezas): el paquete que no se divide es el
            # de COMPRA (Mazo = 1,728 piezas), así que el redondeo se hace en esa unidad.
            # Solicitudes viejas ya traen la de compra en la línea (cf_mr).
            uom_compra, factor_compra = _uom_compra_por_defecto(item_code, proveedor_mr.get(item_code), costeo_doc_mr)
            if uom_compra and abs(cf - 1.0) < 1e-9 and _es_compra_por_paquete(item_code, uom_compra):
                ya_cubierto = sum(
                    flt(it.qty) * (flt(it.conversion_factor) or 1.0) for it in doc.items
                    if it.item_code == item_code and it.name in cubiertos_por_item.get(item_code, set())
                )
                total_a_comprar = math.ceil((ya_cubierto + qty * cf) / factor_compra - 1e-6)
                paquetes = max(math.ceil(total_a_comprar - comprometido_stock.get(item_code, 0) / factor_compra - 1e-6), 0.0)
                if abs(paquetes - qty * cf / factor_compra) > 0.001:
                    redondeos_aplicados[item_code] = {
                        "solicitada": round(qty * cf / factor_compra, 3), "ajustada": paquetes, "uom": uom_compra,
                    }
                qty_by_item[item_code] = paquetes * factor_compra / cf
                continue
            if _es_compra_por_paquete(item_code, uom_mr.get(item_code)):
                uom_linea = uom_mr.get(item_code) or frappe.db.get_value("Item", item_code, "stock_uom")
                # No se puede pedir una fracción de paquete (Mazo/Gruesa/Pieza...) --
                # se redondea hacia arriba el TOTAL real necesario hasta este lote
                # (no la fracción de este lote sola), para que el sobrante de un lote
                # anterior se descuente aquí en vez de comprarse otra vez. Autolimitado
                # por construcción (nunca compra más que ceil(total real)), así que
                # este artículo no pasa por el check de "saldo pendiente" de abajo.
                ya_cubierto = sum(
                    flt(it.qty) * (flt(it.conversion_factor) or 1.0) for it in doc.items
                    if it.item_code == item_code and it.name in cubiertos_por_item.get(item_code, set())
                )
                total_necesario = ya_cubierto + qty * cf
                total_a_comprar = math.ceil(total_necesario / cf - 1e-6)
                qty_ajustada = max(math.ceil(total_a_comprar - comprometido_stock.get(item_code, 0) / cf - 1e-6), 0.0)
                if abs(qty_ajustada - qty) > 0.001:
                    redondeos_aplicados[item_code] = {
                        "solicitada": qty, "ajustada": qty_ajustada, "uom": uom_linea,
                    }
                qty_by_item[item_code] = qty_ajustada
                continue
            disponible = (total_mr.get(item_code, 0) - comprometido_stock.get(item_code, 0)) / cf
            if qty > disponible + 0.001:
                frappe.throw(_(
                    "La cantidad para {0} ({1}) excede el saldo pendiente de la solicitud ({2})."
                ).format(item_code, qty, round(disponible, 3)))

    from costeo_yelke.overrides.material_request import make_purchase_order

    pos_antes = set(frappe.get_all("Purchase Order Item", filters={"material_request": mr}, pluck="parent"))
    # Con `items` solo se mapean los renglones de esos materiales (del lote, si se
    # indicó): antes se mapeaba la solicitud completa -- una OC por cada proveedor de
    # todos los lotes -- y luego se borraban las que sobraban, lo que gastaba folios y
    # llenaba "Documentos eliminados" (6 OC creadas y 5 borradas por proveedor).
    args = None
    if qty_by_item:
        filas = [it for it in doc.items if it.item_code in qty_by_item]
        del_lote = [it for it in filas if lote_ref and it.get("lote_ref") == lote_ref]
        args = {"filtered_children": [it.name for it in (del_lote or filas)]}
    result = make_purchase_order(mr, args=args)
    pos_despues = list(dict.fromkeys(
        frappe.get_all("Purchase Order Item", filters={"material_request": mr}, pluck="parent")
    ))
    pos = [p for p in pos_despues if p not in pos_antes]
    if not pos and result is not None:
        try:
            result.flags.ignore_permissions = True
            result.insert()
            pos = [result.name]
        except Exception:
            pass

    if qty_by_item:
        final_pos = []
        for po_name in pos:
            po = frappe.get_doc("Purchase Order", po_name)
            # El mapeador nativo crea una línea de OC por cada línea de la MR -- si el
            # mismo artículo aparece en varias líneas de la MR (ej. una por lote, tras
            # mr_dividir_en_lotes), aquí saldrían varias líneas duplicadas del mismo
            # artículo. Se conserva solo UNA por artículo, con la cantidad del lote.
            kept = []
            seen = set()
            for it in po.items:
                if it.item_code not in qty_by_item or it.item_code in seen:
                    continue
                q = qty_by_item[it.item_code]
                if q <= 0:
                    continue
                it.qty = q
                kept.append(it)
                seen.add(it.item_code)
            if not kept:
                frappe.delete_doc("Purchase Order", po_name, force=True, ignore_permissions=True)
                continue
            po.set("items", kept)
            po.flags.ignore_permissions = True
            po.save()
            final_pos.append(po_name)
        pos = final_pos

    # Ligar las OC al costeo ANTES de jalar precios -- _precio_para_oc necesita
    # `po.costeo` para poder usar la regla 2 (precio con el que se costeó el
    # material, ver _precio_costeo_material). Se hacía DESPUÉS de
    # _aplicar_precios_oc (más abajo, "trazabilidad"), así que esa regla nunca
    # llegaba a aplicarse aquí -- toda OC creada por esta función caía siempre
    # a la regla 3 (lista de precios / última compra), silenciosamente, aunque
    # el costeo tuviera un precio distinto capturado. Bug real, encontrado al
    # ver que el precio de una OC no coincidía con el del costeo (ver
    # historial de Version de la OC: el precio ya salía mal desde la PRIMERA
    # versión, con el campo `costeo` todavía vacío en ese momento).
    plan = frappe.db.get_value("Material Request Item", {"parent": mr}, "production_plan")
    costeo = frappe.db.get_value("Production Plan", plan, "costeo") if plan else None
    if costeo and frappe.db.has_column("Purchase Order", "costeo"):
        for po in pos:
            frappe.db.set_value("Purchase Order", po, "costeo", costeo, update_modified=False)
    if lote_ref and frappe.db.has_column("Purchase Order", "lote_ref"):
        for po in pos:
            frappe.db.set_value("Purchase Order", po, "lote_ref", lote_ref, update_modified=False)

    # Solicitudes viejas (o un material sin UDM de compra al crearla) traen la UDM de
    # almacén: la orden sale en la de compra del costeo/artículo, con su precio.
    costeo_doc = frappe.get_doc("Costeo", costeo) if costeo else None
    for po_name in pos:
        po = frappe.get_doc("Purchase Order", po_name)
        if po.docstatus == 0 and _pasar_a_uom_compra(po, costeo_doc, redondear_paquete=True):
            po.flags.ignore_permissions = True
            po.save()

    # «Enviar a»: al crearse la orden todavía no estaba ligada al costeo
    # (envio_oc.prellenar_envio en before_insert no tenía de dónde sugerir).
    from costeo_yelke.api.envio_oc import prellenar_envio
    for po_name in pos:
        po = frappe.get_doc("Purchase Order", po_name)
        if po.docstatus == 0:
            prellenar_envio(po)  # por renglón; no toca renglones que ya traen su taller
            for it in po.items:
                if it.get("enviar_a_taller"):
                    it.db_set({"enviar_a_taller": it.enviar_a_taller,
                               "enviar_a_direccion": it.get("enviar_a_direccion")}, update_modified=False)

    _aplicar_precios_oc(pos)

    if schedule_date:
        for po_name in pos:
            po = frappe.get_doc("Purchase Order", po_name)
            if po.docstatus != 0:
                continue
            po.schedule_date = schedule_date
            for it in po.items:
                it.schedule_date = schedule_date
            po.flags.ignore_permissions = True
            po.save()

    frappe.db.commit()
    return {"ok": True, "purchase_orders": pos, "redondeos": redondeos_aplicados}


@frappe.whitelist()
def mr_crear_ocs_por_lotes(mr: str, lotes) -> dict:
    """Genera de un jalón varias Órdenes de Compra, una por lote, cada una con su
    propia fecha requerida -- para cuando ya se definieron los lotes de entrega ANTES
    de validar la solicitud (en vez de ir creando 'Nuevo lote' uno por uno después).

    `lotes`: [{"schedule_date": "2026-01-01", "lote_ref": "Lote 1", "items": [{"item_code","qty"}, ...]}, ...]
    Se procesan en el orden recibido -- cada llamada a mr_crear_oc ya valida que no se
    exceda el saldo pendiente de la solicitud. `lote_ref` es opcional; si se manda,
    correlaciona esa OC con el lote de subcontratación del mismo nombre."""
    rows = json.loads(lotes) if isinstance(lotes, str) else lotes
    purchase_orders = []
    for lote in rows:
        items = lote.get("items") or []
        if not items:
            continue
        r = mr_crear_oc(
            mr, items=json.dumps(items), schedule_date=lote.get("schedule_date") or None,
            lote_ref=lote.get("lote_ref") or None,
        )
        purchase_orders.extend(r.get("purchase_orders") or [])
    return {"ok": True, "purchase_orders": purchase_orders}


@frappe.whitelist()
def mr_dividir_en_lotes(mr: str, lotes) -> dict:
    """Divide las líneas de la MR (todavía en BORRADOR) en una fila por lote, cada
    una etiquetada con lote_ref -- a diferencia de mr_crear_ocs_por_lotes, esto NO
    crea ninguna Orden de Compra: la OC de cada lote se genera después, desde su
    propia pantalla (mr_generar_oc_lote), justo antes de comprometerse, por si algo
    cambió mientras tanto (precio de un presupuesto de proveedor, cantidad, etc.).

    `lotes`: [{"schedule_date": "2026-01-01", "lote_ref": "Lote 1", "items": [{"item_code","qty"}, ...]}, ...]
    Materiales que no queden en ningún lote se quedan como una fila normal, sin
    lote_ref -- disponibles para comprarse fuera del flujo de lotes si hace falta."""
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 0:
        frappe.throw(_("La solicitud ya está validada."))
    rows = json.loads(lotes) if isinstance(lotes, str) else lotes

    asignado = {}
    for lote in rows:
        for item in lote.get("items") or []:
            code = item.get("item_code")
            asignado[code] = asignado.get(code, 0) + flt(item.get("qty"))

    originals = [it.as_dict() for it in doc.items]
    doc.items = []

    def _append_row(base, qty, lote_ref=None, schedule_date=None):
        new_row = {k: v for k, v in base.items() if k not in ("name", "idx", "doctype", "parent", "parentfield", "parenttype")}
        new_row["qty"] = qty
        if lote_ref:
            new_row["lote_ref"] = lote_ref
        if schedule_date:
            # getdate(): la fecha llega como string (viene de JSON) -- las filas
            # que NO se tocan aquí se quedan con la de `base`, que al venir de
            # it.as_dict() YA es un datetime.date. Sin normalizar, ERPNext truena
            # al validar ("'<' not supported between instances of 'datetime.date'
            # and 'str'") en cuanto compara fechas de filas de los dos tipos --
            # mismo patrón de bug que ya se corrigió antes en otro lado (Orden de
            # Venta con variantes de talla).
            new_row["schedule_date"] = getdate(schedule_date)
        doc.append("items", new_row)

    for lote in rows:
        for item in lote.get("items") or []:
            qty = flt(item.get("qty"))
            if qty <= 0:
                continue
            base = next((r for r in originals if r.get("item_code") == item.get("item_code")), None)
            if not base:
                continue
            _append_row(base, qty, lote_ref=lote.get("lote_ref"), schedule_date=lote.get("schedule_date"))

    for base in originals:
        restante = flt(base.get("qty")) - asignado.get(base.get("item_code"), 0)
        if restante > 0.001:
            _append_row(base, restante)

    doc.flags.ignore_permissions = True
    doc.save()
    frappe.db.commit()
    return {"ok": True}


def _material_por_pieza(item_code, bom_no=None, _cache=None):
    """{item_code_material: qty_por_pieza} de UN producto -- explosión de BOM
    multinivel, la MISMA que ya usa Production Plan (get_items_for_material_requests)
    para calcular cuánta materia prima hace falta comprar, verificada a mano contra
    el plan real: reproduce exacto GABARDINA-NARANJA 1.45/pieza en el producto base,
    2.0/pieza en la variante XXL/3XL (recetas propias, no un promedio).

    - Salta los renglones de BOM marcados `do_not_explode` (enlace "redundante" --
      ya se llega a esa pieza vía otro camino, ver upstream_redundantes /
      "sin reducción transitiva") -- si se volvieran a explotar ahí, la materia
      prima compartida por varios caminos se contaría de más.
    - Los renglones de item_group "Sub-Ensamblajes" NUNCA se compran (se
      subcontratan, ver crear_pos_subcontratacion) -- si su enlace no es
      redundante, se explota su receta hacia abajo pero el renglón en sí no
      entra al resultado (mismo criterio que _fill_mr_items_from_inventory).
    - `_cache` (dict, opcional): para no re-explotar el mismo item_code varias
      veces cuando un producto se repite en varios lotes de la misma llamada."""
    cache = _cache if _cache is not None else {}
    if item_code in cache:
        return cache[item_code]

    out = {}
    bom_no = bom_no or frappe.db.get_value(
        "BOM", {"item": item_code, "is_active": 1, "is_default": 1, "docstatus": 1}, "name"
    )
    if not bom_no:
        cache[item_code] = out
        return out

    bom = frappe.get_doc("BOM", bom_no)
    factor = 1 / flt(bom.quantity or 1)
    for row in bom.items:
        if row.get("do_not_explode"):
            continue
        qty_por_pieza = flt(row.qty) * factor
        item_group = frappe.db.get_value("Item", row.item_code, "item_group")
        sub_bom = frappe.db.get_value(
            "BOM", {"item": row.item_code, "is_active": 1, "is_default": 1, "docstatus": 1}, "name"
        )
        if item_group == "Sub-Ensamblajes" and sub_bom:
            for mat, qty_mat in _material_por_pieza(row.item_code, sub_bom, cache).items():
                out[mat] = out.get(mat, 0) + qty_mat * qty_por_pieza
        else:
            out[row.item_code] = out.get(row.item_code, 0) + qty_por_pieza

    cache[item_code] = out
    return out


def _materiales_de_lotes_por_piezas(plan, lotes):
    """{lote_ref: {item_code_material: qty}} -- para cada lote (```lotes``` =
    [{"lote_ref", "piezas": {item_code_producto: qty}}, ...]), suma piezas x
    _material_por_pieza(producto) de todos sus productos. Comparte una sola
    `cache` entre lotes (un mismo producto puede repetirse en varios)."""
    pp = frappe.get_doc("Production Plan", plan)
    bom_por_producto = {r.item_code: r.bom_no for r in pp.get("po_items") or []}
    cache = {}
    out = {}
    for lote in lotes:
        materiales = {}
        for producto, piezas in (lote.get("piezas") or {}).items():
            piezas = flt(piezas)
            if piezas <= 0:
                continue
            for mat, qty_por_pieza in _material_por_pieza(producto, bom_por_producto.get(producto), cache).items():
                materiales[mat] = materiales.get(mat, 0) + piezas * qty_por_pieza
        out[lote.get("lote_ref") or ""] = materiales
    return out


@frappe.whitelist()
def mr_preview_lotes_materiales(plan: str, lotes) -> dict:
    """Vista previa (solo lectura, no guarda nada) de cuánta materia prima
    necesitará cada lote definido por PIEZAS de producto terminado -- para
    mostrarla mientras se captura, antes de validar la solicitud (ver
    mr_dividir_en_lotes_por_piezas). Redondeado solo para mostrar. Va en
    UNIDAD DE INVENTARIO (botones en piezas, no en Mazo), así que cada
    material lleva su unidad para que no se confunda con la de la solicitud."""
    lotes = json.loads(lotes) if isinstance(lotes, str) else lotes
    materiales_por_lote = _materiales_de_lotes_por_piezas(plan, lotes)
    mats = {m for materiales in materiales_por_lote.values() for m in materiales}
    udm = dict(frappe.get_all("Item", filters={"name": ["in", list(mats)]}, fields=["name", "stock_uom"], as_list=True)) if mats else {}
    return {
        lote_ref: {mat: {"qty": round(qty, 2), "uom": udm.get(mat) or ""} for mat, qty in materiales.items()}
        for lote_ref, materiales in materiales_por_lote.items()
    }


@frappe.whitelist()
def mr_dividir_en_lotes_por_piezas(mr: str, plan: str, lotes) -> dict:
    """Como mr_dividir_en_lotes, pero cada lote se define por PIEZAS de cada
    producto terminado (```lotes``` = [{"lote_ref", "schedule_date",
    "piezas": {item_code_producto: qty}}, ...]) en vez de por cantidad de cada
    materia prima a mano -- la materia prima de cada lote se deriva sola
    (_materiales_de_lotes_por_piezas, misma explosión de BOM que ya usa
    Production Plan). Sin redondeo por lote (evita que la suma de varios lotes
    se pase del total real por ir redondeando hacia arriba en cada uno).

    Aunque las piezas cubran el 100% de cada producto, casi siempre queda un
    resto MINÚSCULO por material (bajo 1 unidad): la fila original de la MR ya
    trae la cantidad total redondeada HACIA ARRIBA (ver
    _fill_mr_items_from_inventory, margen de seguridad de compra), mientras que
    la suma exacta de los lotes (sin ese redondeo) casi nunca cae justo en el
    mismo número. En vez de dejar ese resto suelto en una fila SIN lote (que se
    veía como un lote fantasma, confuso -- reportado en vivo), se suma al
    ÚLTIMO lote de la lista, igual que ya se hace con el resto de piezas que no
    se reparten exacto entre lotes (mr_dividir_en_lotes, "el último lote se
    lleva el residuo").

    Valida que la SUMA de piezas de cada producto, entre todos los lotes, no
    exceda su `planned_qty` en el plan -- el frontend ya lo bloquea antes de
    llegar aquí (contorno rojo en el campo), pero esta es la validación real:
    nunca hay que confiar solo en lo que ya filtró la pantalla."""
    requiere_vista("preparacion")
    lotes = json.loads(lotes) if isinstance(lotes, str) else lotes

    pp = frappe.get_doc("Production Plan", plan)
    planned_por_producto = {r.item_code: flt(r.planned_qty) for r in pp.get("po_items") or []}

    # Reparto por TALLA (api/tallas_lote.py). Solo aplica a los productos que la
    # orden de venta trae desglosados: para ellos la suma de cada talla tiene que
    # cuadrar exacto y las prendas del lote se DERIVAN de ese desglose, así que su
    # cantidad ya no se toma de lo que venga en `piezas`. Un producto sin desglose
    # -- o un costeo de antes -- no pasa por aquí y se valida como siempre.
    desglose_ov = tallas_lote.desglose_ov(pp.get("costeo"), tallas_lote.ov_del_plan(plan))
    reparto_tallas = tallas_lote.validar_reparto(desglose_ov, lotes, planned_por_producto) if desglose_ov else {}
    piezas_derivadas = tallas_lote.piezas_derivadas(reparto_tallas)
    con_tallas = {prod for productos in reparto_tallas.values() for prod in productos}
    for lote in lotes:
        derivadas = piezas_derivadas.get(lote.get("lote_ref") or "") or {}
        piezas = dict(lote.get("piezas") or {})
        for prod in con_tallas:
            piezas.pop(prod, None)
        piezas.update(derivadas)
        lote["piezas"] = piezas

    asignado_por_producto = {}
    for lote in lotes:
        for producto, piezas in (lote.get("piezas") or {}).items():
            asignado_por_producto[producto] = asignado_por_producto.get(producto, 0) + flt(piezas)
    excesos = [
        _("{0}: repartiste {1} piezas entre los lotes, pero el plan solo pide {2}.").format(
            producto, round(asignado, 2), round(planned_por_producto.get(producto, 0), 2)
        )
        for producto, asignado in asignado_por_producto.items()
        # Los productos con desglose por talla ya los validó validar_reparto con su
        # margen del 5% contra el plan; volver a exigirles "ni una pieza de más"
        # los bloquearía justo cuando el plan viene inflado a propósito.
        if producto not in con_tallas and asignado > planned_por_producto.get(producto, 0) + 0.001
    ]
    if excesos:
        frappe.throw(_("La cantidad de algún producto excede lo que pide el plan -- {0}").format("; ".join(excesos)))

    materiales_por_lote = _materiales_de_lotes_por_piezas(plan, lotes)

    # La explosión de BOM da la materia prima en UNIDAD DE INVENTARIO (botones en
    # piezas), pero la línea de la solicitud está en UNIDAD DE COMPRA (Mazo =
    # 1,728 piezas): se convierte con el factor de la propia línea antes de
    # repartir. Sin esto, 260 piezas se escribían como 260 Mazos. Se redondea a 4
    # decimales para no arrastrar ruido de la explosión (28.99999998 -> 29).
    mr_rows = frappe.get_doc("Material Request", mr).items
    cf_por_material = {r.item_code: flt(r.conversion_factor) or 1.0 for r in mr_rows}
    uom_por_material = {r.item_code: r.uom for r in mr_rows}
    materiales_por_lote = {
        ref: {mat: flt(qty / cf_por_material.get(mat, 1.0), 4) for mat, qty in (mats or {}).items()}
        for ref, mats in materiales_por_lote.items()
    }

    # Resto de redondeo por material (ver docstring) -- se suma al ÚLTIMO lote
    # para no dejar una fila "sin lote" fantasma.
    qty_original_por_material = {r.item_code: flt(r.qty) for r in mr_rows}
    asignado_por_material = {}
    for materiales in materiales_por_lote.values():
        for mat, qty in materiales.items():
            asignado_por_material[mat] = asignado_por_material.get(mat, 0) + qty
    # En los dos sentidos: también cuando la solicitud pide MENOS que la explosión
    # (el plan ya descontó lo que hay en almacén). Antes solo se sumaba el resto
    # positivo y los lotes volvían a pedir el total bruto: con 74 m de cinta en
    # almacén, 1,486 m de solicitud se convertían en 780 + 780 = 1,560 al dividir.
    resto_por_material = {
        mat: qty_original_por_material.get(mat, 0) - asignado
        for mat, asignado in asignado_por_material.items()
        if abs(qty_original_por_material.get(mat, 0) - asignado) > 0.001
    }

    # Artículos que se compran en PAQUETE COMPLETO (botones por Mazo, cinta por
    # Rollo...): no se le puede pedir 0.15 Mazo a un proveedor, así que la
    # solicitud tiene que decir ya lo que de verdad se va a comprar.
    #
    # Se redondea el ACUMULADO y se descuenta lo ya asignado a los lotes
    # anteriores, para no comprar un paquete por lote: con 0.15 y 57.85, el
    # primero pide 1 y el segundo 57 -- total 58, el mismo que sin redondear.
    # Es la misma cuenta que ya hacía mr_crear_oc al generar la OC, movida un paso
    # antes: así la OC pide exactamente lo que dice su renglón de la solicitud y
    # ERPNext deja de bloquear el validado por "documento por encima del límite"
    # (la tolerancia es un porcentaje y nunca alcanza para un lote chico: subir de
    # 0.15 a 1 Mazo es +564%).
    #
    # El ÚLTIMO lote absorbe cualquier diferencia contra el total de la solicitud,
    # igual que con el resto de redondeo de más abajo.
    paquete = {mat for mat in asignado_por_material if _es_compra_por_paquete(mat, uom_por_material.get(mat))}
    redondeo_paquete = {}
    if paquete:
        acumulado, asignado_ya = {}, {}
        for i, lote in enumerate(lotes):
            ref = lote.get("lote_ref") or ""
            for mat in paquete:
                exacto = flt((materiales_por_lote.get(ref) or {}).get(mat))
                if not exacto and mat not in acumulado:
                    continue
                acumulado[mat] = acumulado.get(mat, 0.0) + exacto
                previo = asignado_ya.get(mat, 0.0)
                if i == len(lotes) - 1:
                    # el último cuadra contra el total real de la solicitud
                    qty = max(flt(qty_original_por_material.get(mat, 0)) - previo, 0.0)
                else:
                    qty = max(math.ceil(acumulado[mat] - 1e-6) - previo, 0.0)
                asignado_ya[mat] = previo + qty
                redondeo_paquete.setdefault(ref, {})[mat] = qty

    lotes_items = []
    for i, lote in enumerate(lotes):
        lote_ref = lote.get("lote_ref") or ""
        materiales = dict(materiales_por_lote.get(lote_ref) or {})
        if i == len(lotes) - 1:
            for mat, resto in resto_por_material.items():
                if mat in paquete:
                    continue  # ya cuadrado arriba contra el total
                materiales[mat] = max(flt(materiales.get(mat, 0) + resto, 4), 0.0)
        materiales.update(redondeo_paquete.get(lote_ref) or {})
        if not materiales:
            continue
        lotes_items.append({
            "lote_ref": lote.get("lote_ref"),
            "schedule_date": lote.get("schedule_date"),
            "items": [{"item_code": mat, "qty": qty} for mat, qty in materiales.items() if qty > 0],
        })

    # Guarda las PIEZAS de cada lote (ver Costeo Lote). Antes solo se usaban para
    # derivar la materia prima y se perdían, y después la pantalla de Producción --
    # que saca la cantidad del lote de las Subcontracting Order existentes -- se
    # encontraba el lote "sin cantidad" y volvía a pedir un número ya capturado.
    _guardar_piezas_por_lote(pp.get("costeo"), lotes, reparto_tallas)

    return mr_dividir_en_lotes(mr, lotes_items)


def _guardar_piezas_por_lote(costeo, lotes, reparto_tallas=None):
    """Persiste ``[{lote_ref, schedule_date, piezas:{producto: qty}}]`` en
    Costeo.tabla_lotes_costeo, reemplazando lo que hubiera de esos mismos lotes
    (los demás se respetan: se puede redividir un lote sin tocar los otros).

    ``reparto_tallas`` ({lote_ref: {producto: [filas]}}, ver api/tallas_lote.py)
    guarda además qué tallas lleva cada lote. Sin él -- productos sin desglose en la
    orden de venta, o costeos de antes -- la fila queda igual que siempre."""
    if not costeo or not frappe.get_meta("Costeo").get_field("tabla_lotes_costeo"):
        return
    reparto_tallas = reparto_tallas or {}
    guarda_tallas = frappe.get_meta("Costeo Lote").get_field("desglose_tallas") is not None
    doc = frappe.get_doc("Costeo", costeo)
    refs = {l.get("lote_ref") for l in lotes if l.get("lote_ref")}
    for row in list(doc.get("tabla_lotes_costeo") or []):
        if row.lote_ref in refs:
            doc.tabla_lotes_costeo.remove(row)
    for l in lotes:
        ref = l.get("lote_ref")
        if not ref:
            continue
        for producto, piezas in (l.get("piezas") or {}).items():
            if flt(piezas) <= 0:
                continue
            fila = {
                "lote_ref": ref,
                "producto_terminado": producto,
                "piezas": flt(piezas),
                "schedule_date": l.get("schedule_date") or None,
            }
            filas_talla = (reparto_tallas.get(ref) or {}).get(producto)
            if guarda_tallas and filas_talla:
                fila["desglose_tallas"] = json.dumps(filas_talla, ensure_ascii=False)
            doc.append("tabla_lotes_costeo", fila)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_validate_update_after_submit = True
    doc.save()


@frappe.whitelist()
def posicion_material_costeo(costeo: str) -> dict:
    """Posición neta de cada materia prima de un costeo -- el cálculo de MRP de toda
    la vida, con los contadores nativos de ERPNext:

        por comprar = demanda - ya consumido - en talleres - disponible - en tránsito

    Qué es cada cosa:
      · demanda      lo que piden las Solicitudes de Material validadas del costeo.
      · consumido    lo que los talleres YA incorporaron a las piezas
                     (Subcontracting Order Supplied Item.consumed_qty).
      · en talleres  lo que se les mandó y todavía no consumen ni devuelven.
      · disponible   lo que este costeo compró y sigue en el almacén -- recibido
                     menos lo enviado más lo devuelto. Se limita a la existencia
                     real del almacén: nunca propone usar algo que no está.
      · en tránsito  comprado y aún no recibido.

    Por qué se mide contra lo que ESTE costeo recibió y no contra la existencia del
    almacén: Materia Prima es compartido entre proyectos, y netear contra el total
    haría que un costeo se coma el material de otro. Lo que este proyecto compró y
    no usó sí es suyo -- el rollo de 100 m del que solo ocupó 29, o lo que le
    devolvió un taller.

    Es auto-corregible: en cuanto se genera la OC, esa cantidad pasa a "en tránsito"
    y el siguiente lote ya no la vuelve a descontar.

    OJO con "en talleres" y "disponible" por separado: sub_devolver_material
    devuelve contra cada encargo (devolución nativa, sí suma a `returned_qty`), pero
    lo que no se pudo atribuir a ningún encargo va en un traspaso simple que NO toca
    ese contador: ese material sigue contando como "en talleres" y deja de contar
    como "disponible". El TOTAL no se afecta -- los dos se restan igual de la
    demanda, que es lo que decide cuánto comprar-- pero no hay que leer esas dos
    columnas por separado como si fueran la foto física del almacén.
    """
    doc = frappe.get_doc("Costeo", costeo)
    almacen = doc.get("almacen_materias_primas")

    mrs = frappe.get_all("Material Request",
                         filters={"costeo": costeo, "docstatus": 1}, pluck="name")
    pos_mat = frappe.get_all(
        "Purchase Order", filters={"costeo": costeo, "is_subcontracted": 0,
                                   "docstatus": ["<", 2]}, pluck="name"
    ) if frappe.db.has_column("Purchase Order", "costeo") else []
    pos_sub = frappe.get_all(
        "Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1,
                                   "docstatus": 1}, pluck="name"
    ) if frappe.db.has_column("Purchase Order", "costeo") else []
    scos = frappe.get_all("Subcontracting Order",
                          filters={"purchase_order": ["in", pos_sub], "docstatus": 1},
                          pluck="name") if pos_sub else []

    datos = {}

    def _fila(code):
        return datos.setdefault(code, {
            "item_code": code,
            "item_name": frappe.db.get_value("Item", code, "item_name") or code,
            "uom": frappe.db.get_value("Item", code, "stock_uom"),
            "demanda": 0.0, "recibido": 0.0, "enviado": 0.0,
            "consumido": 0.0, "devuelto": 0.0, "en_transito": 0.0,
        })

    if mrs:
        for r in frappe.get_all("Material Request Item", filters={"parent": ["in", mrs]},
                                fields=["item_code", "stock_qty", "qty"]):
            _fila(r.item_code)["demanda"] += flt(r.stock_qty) or flt(r.qty)

        for r in frappe.get_all("Purchase Receipt Item",
                                filters={"material_request": ["in", mrs], "docstatus": 1},
                                fields=["item_code", "stock_qty", "qty"]):
            _fila(r.item_code)["recibido"] += flt(r.stock_qty) or flt(r.qty)

    from costeo_yelke.api.compra_intercompania import es_compra_otra_compania, recibido_interno_por_item

    for po in pos_mat:
        if frappe.db.get_value("Purchase Order", po, "docstatus") != 1:
            continue
        # Comprada con otra razón social: el material es del proyecto hasta su recibo
        # INTERNO; mientras, todo lo pedido sigue «en tránsito» (aunque la otra
        # compañía ya lo haya recibido). Se reparte por material en orden de renglón.
        interno = dict(recibido_interno_por_item(po)) if es_compra_otra_compania(po) else None
        for r in frappe.get_all("Purchase Order Item", filters={"parent": po},
                                fields=["item_code", "stock_qty", "qty", "received_qty",
                                        "conversion_factor"], order_by="idx asc"):
            cf = flt(r.conversion_factor) or 1.0
            pedido = flt(r.stock_qty) or flt(r.qty) * cf
            if interno is not None:
                recibido = min(pedido, interno.get(r.item_code, 0.0))
                interno[r.item_code] = interno.get(r.item_code, 0.0) - recibido
            else:
                recibido = flt(r.received_qty) * cf
            pend = pedido - recibido
            if pend > 0.0001:
                _fila(r.item_code)["en_transito"] += pend

    if scos:
        for r in frappe.get_all("Subcontracting Order Supplied Item",
                                filters={"parent": ["in", scos]},
                                fields=["rm_item_code", "supplied_qty", "consumed_qty",
                                        "returned_qty"]):
            f = _fila(r.rm_item_code)
            f["enviado"] += flt(r.supplied_qty)
            f["consumido"] += flt(r.consumed_qty)
            f["devuelto"] += flt(r.returned_qty)

    out = []
    for code, f in sorted(datos.items()):
        # Solo materia prima de verdad: los estados intermedios de pieza
        # (FRENTE-C, PUNOS-CR...) también aparecen como "supplied item" de la etapa
        # siguiente, pero no se compran -- los produce el taller anterior.
        if f["demanda"] <= 0.0001:
            continue
        en_almacen = flt(frappe.db.get_value(
            "Bin", {"item_code": code, "warehouse": almacen}, "actual_qty") or 0) if almacen else 0.0
        del_costeo = f["recibido"] - f["enviado"] + f["devuelto"]
        disponible = max(0.0, min(del_costeo, en_almacen))
        en_talleres = max(0.0, f["enviado"] - f["consumido"] - f["devuelto"])
        # Lo cubierto nunca pasa de lo que este costeo recibió: si a un taller se le
        # mandó de más (el envío redondea a unidad), ese extra salió de existencia que
        # el plan ya había descontado de la demanda, y contarlo otra vez dejaba corta
        # la compra del lote siguiente (cinta: 527 en vez de 527.6 m).
        cubierto = min(f["consumido"] + en_talleres + disponible, f["recibido"])
        por_comprar = max(0.0, f["demanda"] - cubierto - f["en_transito"])
        out.append({
            **f,
            "en_almacen": round(en_almacen, 6),
            "disponible": round(disponible, 6),
            "en_talleres": round(en_talleres, 6),
            "por_comprar": round(por_comprar, 6),
        })
    return {"almacen": almacen, "materiales": out}


@frappe.whitelist()
def mr_generar_oc_lote(mr: str, lote_ref: str, supplier: str = None) -> dict:
    """Genera la Orden de Compra de UN lote específico, con la cantidad y fecha que
    ya se capturaron al definir el lote -- se dispara desde la pantalla de ese
    lote, no automáticamente. Si se indica `supplier`, sólo genera la OC de ESE
    proveedor (su propio botón, junto a los de Solicitud de cotización /
    Presupuesto), sin tocar los demás.

    Si la Solicitud SÍ se dividió en Lotes de entrega (mr_dividir_en_lotes), se usa
    solo lo asignado a `lote_ref`. Si NADIE la dividió (ningún renglón tiene
    lote_ref) es porque no se quiso dividir -- en ese caso este único lote toma
    TODA la Solicitud tal cual (filtrada solo por proveedor si se indicó), igual
    que si se hubiera "dividido" en un solo lote que es la Solicitud completa. La
    validación de saldo pendiente de mr_crear_oc sigue aplicando de todos modos, así
    que no hay riesgo de comprar de más si esto se llama más de una vez."""
    requiere_vista("materia")
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 1:
        frappe.throw(_("Valida la solicitud primero."))
    algun_lote_explicito = any(it.get("lote_ref") for it in doc.items)
    if algun_lote_explicito:
        rows = [it for it in doc.items if it.get("lote_ref") == lote_ref and (not supplier or it.get("supplier") == supplier)]
    else:
        rows = [it for it in doc.items if (not supplier or it.get("supplier") == supplier)]
    if not rows:
        frappe.throw(_("No hay materiales asignados a {0} en esta solicitud.").format(lote_ref))

    # Un proveedor que YA tiene su OC viva de este lote no se vuelve a generar: un
    # doble clic (o dos personas a la vez) creaba una segunda OC del mismo lote, que
    # el neteo dejaba pasar porque el total del costeo todavía alcanzaba -- y le
    # quitaba el material al lote siguiente. Se regresa la que ya existe.
    existentes = {}
    if frappe.db.has_column("Purchase Order", "lote_ref"):
        for po in frappe.get_all(
                "Purchase Order", filters={"lote_ref": lote_ref, "docstatus": ["<", 2], "is_subcontracted": 0},
                fields=["name", "supplier"], order_by="creation asc"):
            if frappe.db.exists("Purchase Order Item", {"parent": po.name, "material_request": mr}):
                existentes.setdefault(po.supplier, po.name)
    if existentes:
        rows = [r for r in rows if not (r.get("supplier") and r.get("supplier") in existentes)]
        if not rows:
            suyas = [existentes[s] for s in existentes if not supplier or s == supplier]
            return {"ok": True, "purchase_orders": suyas, "redondeos": [], "neteo": [], "ya_existia": True}

    # Neteo contra lo que este costeo YA tiene (MRP de libro: no se compra lo que
    # ya está en el almacén). Ver posicion_material_costeo. La OC se crea en
    # BORRADOR con la cantidad neta y se informa el ajuste: si el remanente no
    # sirve --en tela, por ejemplo, si es de otro lote de tintura-- la persona sube
    # la cantidad antes de validar.
    costeo = doc.get("costeo")
    por_comprar = {}
    if costeo:
        try:
            por_comprar = {m["item_code"]: flt(m["por_comprar"])
                           for m in posicion_material_costeo(costeo)["materiales"]}
        except Exception:
            por_comprar = {}

    items, neteo = [], []
    for r in rows:
        pedida = flt(r.qty)
        qty = pedida
        if r.item_code in por_comprar:
            # El tope es por MATERIAL; si aparece en varios renglones, cada uno
            # toma lo que quede para no descontar el mismo stock dos veces.
            # posicion_material_costeo da UNIDAD DE INVENTARIO (botones en piezas)
            # y el renglón viene en UNIDAD DE COMPRA (Mazo = 1,728 piezas): se
            # compara en piezas y se regresa a la unidad del renglón, sin partir
            # un paquete completo.
            cf = flt(r.get("conversion_factor")) or 1.0
            tope = por_comprar[r.item_code]
            qty_stock = max(0.0, min(pedida * cf, tope))
            por_comprar[r.item_code] = max(0.0, tope - qty_stock)
            qty = qty_stock / cf
            if _es_compra_por_paquete(r.item_code, r.get("uom")):
                qty = float(math.ceil(qty - 1e-6))
            if qty < pedida - 0.0001:
                neteo.append({"item_code": r.item_code, "solicitud": round(pedida, 3),
                              "comprar": round(qty, 3),
                              "ya_tienes": round(pedida - qty, 3),
                              "uom": r.get("uom") or r.get("stock_uom")})
        if qty > 0.0001:
            items.append({"item_code": r.item_code, "qty": qty})

    if not items:
        frappe.throw(_(
            "No hace falta comprar nada para {0}: lo que pide la solicitud ya está "
            "en el almacén o viene en camino."
        ).format(lote_ref))

    # Fecha requerida: la del lote. Si ya pasó (un lote capturado hace semanas que
    # apenas se va a comprar), ERPNext rechaza la OC con un "Please enter Reqd by
    # Date" que no dice nada; se usa hoy, que es la primera fecha válida, y queda
    # editable en la orden.
    schedule_date = next((str(r.schedule_date) for r in rows if r.schedule_date), None)
    fecha_ajustada = None
    if not schedule_date or getdate(schedule_date) < getdate(nowdate()):
        fecha_ajustada = schedule_date
        schedule_date = nowdate()

    res = mr_crear_oc(mr, items=json.dumps(items), schedule_date=schedule_date, lote_ref=lote_ref)
    res["neteo"] = neteo
    if fecha_ajustada is not None:
        res["fecha_ajustada"] = {"era": fecha_ajustada, "ahora": schedule_date}
    return res


@frappe.whitelist()
def oc_jalar_precios(po: str) -> dict:
    """Re-jala los precios de una OC en borrador (Presupuesto de Proveedor → precio
    oficial con ese proveedor → precio del costeo si la UDM no cambió → lista de
    precios), ver _precio_para_oc."""
    requiere_vista("materia")
    doc = frappe.get_doc("Purchase Order", po)
    if doc.docstatus != 0:
        frappe.throw(_("La OC ya está validada; no se puede editar."))
    _aplicar_precios_oc([po])
    frappe.db.commit()
    return {"ok": True}


@frappe.whitelist()
def get_recibos(plan: str) -> dict:
    """OC validadas (materia prima) ligadas al plan + sus recibos de compra.

    Filtra por 'sales_order' en la línea de la OC (no 'production_plan'): el mapeador
    nativo que crea la OC de materiales desde la Solicitud (ver
    costeo_yelke/overrides/material_request.py) copia sales_order/sales_order_item de
    la línea de la MR, pero NUNCA copia production_plan -- filtrar por production_plan
    aquí dejaría el panel de Recibos vacío siempre. Se resuelve la OV del plan (vía la
    tabla nativa Production Plan Sales Order) y se filtra por esa OV; si el plan no está
    ligado a ninguna OV (plan armado directo del costeo, sin OV), cae a costeo completo.

    También regresa `pct_recibido`: % de avance de materia prima recibida contra el
    total de LA SOLICITUD DE MATERIAL completa (todos los lotes), no solo las OC que
    ya existen -- ver el bloque de más abajo."""
    sales_order = frappe.db.get_value("Production Plan Sales Order", {"parent": plan}, "sales_order")
    costeo = frappe.db.get_value("Production Plan", plan, "costeo")
    if sales_order:
        po_names = list(dict.fromkeys(
            frappe.get_all("Purchase Order Item", filters={"sales_order": sales_order}, pluck="parent")
        ))
    elif costeo and frappe.db.has_column("Purchase Order", "costeo"):
        po_names = frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 0}, pluck="name")
    else:
        po_names = []
    ocs = []
    if po_names:
        rows = frappe.get_all(
            "Purchase Order",
            filters={"name": ["in", po_names], "is_subcontracted": 0, "docstatus": 1},
            fields=["name", "supplier", "supplier_name", "status", "per_received", "grand_total"],
            order_by="creation desc",
        )
        for o in rows:
            o["receipts"] = list(dict.fromkeys(
                frappe.get_all("Purchase Receipt Item", filters={"purchase_order": o.name}, pluck="parent")
            ))
            o["estado_recibos"] = estado_recibos_oc(o.name)
            ocs.append(o)

    # % de avance de materia prima recibida -- ponderado por el precio del COSTEO
    # (referencia estable), no por el precio real de cada OC. El total se saca de
    # TODAS las líneas de la Solicitud de Material (los 3 lotes, ya conocidos desde
    # que se validó, aunque sus OC individuales todavía no existan) -- antes se
    # ponderaba solo contra las OC que YA existían, así que en cuanto se recibía la
    # primera OC del lote 1, la barra saltaba a ~100% aunque faltaran 2 lotes más
    # (bug real, reportado en vivo: "apenas voy en mi lote 1 y ya se llenó").
    pct_recibido_mp = None
    mr_names = _mrs_activos_del_plan(plan)
    if mr_names:
        mri_rows = frappe.get_all(
            "Material Request Item", filters={"parent": ["in", mr_names]},
            fields=["item_code", "qty", "conversion_factor", "stock_qty"],
        )
        precio_cache = {}

        def _precio(item_code):
            if item_code not in precio_cache:
                precio, _uom = _precio_costeo_material(costeo, item_code)
                precio_cache[item_code] = flt(precio or 0)
            return precio_cache[item_code]

        valor_total = sum(
            (flt(r.stock_qty) or flt(r.qty) * (flt(r.conversion_factor) or 1)) * _precio(r.item_code)
            for r in mri_rows)
        if valor_total:
            recibido_rows = frappe.get_all(
                "Purchase Receipt Item",
                filters={"material_request": ["in", mr_names], "docstatus": 1},
                fields=["item_code", "stock_qty"],
            )
            valor_recibido = sum(flt(r.stock_qty) * _precio(r.item_code) for r in recibido_rows)
            pct_recibido_mp = round(min(valor_recibido / valor_total, 1.0) * 100)
        else:
            pct_recibido_mp = 0

    return {"ocs": ocs, "pct_recibido": pct_recibido_mp}


# ── Recibos parciales ────────────────────────────────────────────────────────
# Una OC (materia prima) o un encargo a taller (Subcontracting Order) se puede
# recibir en VARIAS entregas: el proveedor manda por partes. ERPNext ya lo soporta
# (cada recibo nuevo se arma solo con lo pendiente y lleva received_qty en la OC);
# la app lo controla con dos candados:
#   · un solo recibo en BORRADOR a la vez -- si hay uno abierto se regresa ese;
#   · con todo recibido ya no se crea otro (se avisa, no se duplica).
# "Recibido completo" -- y no "hay un recibo validado" -- es lo que marca el paso
# Recibo como hecho en toda la pantalla (receipt_validated en get_lotes_produccion).

_TOL_RECIBO = 1e-6


def _pendiente_por_recibir(items):
    """Cantidad total que falta por recibir de los renglones de una OC o encargo
    (qty contra received_qty, que ERPNext lleva solo con recibos VALIDADOS)."""
    return sum(max(flt(r.qty) - flt(r.received_qty), 0) for r in items)


def _recibos_de(doctype_recibo, campo, origen):
    """Recibos (no cancelados) de una OC o encargo, del más viejo al más nuevo:
    [{name, docstatus, posting_date, qty}]."""
    item_dt = doctype_recibo + " Item"
    padres = list(dict.fromkeys(frappe.get_all(item_dt, filters={campo: origen, "docstatus": ["<", 2]},
                                               pluck="parent", order_by="creation asc")))
    if not padres:
        return []
    filas = frappe.get_all(doctype_recibo, filters={"name": ["in", padres], "docstatus": ["<", 2]},
                           fields=["name", "docstatus", "posting_date", "total_qty"], order_by="creation asc")
    return [{"name": f.name, "docstatus": f.docstatus, "qty": flt(f.total_qty),
             "posting_date": str(f.posting_date) if f.posting_date else ""} for f in filas]


def _estado_recibos(recibos, pendiente):
    """Resumen para la pantalla. ``receipt`` es el que se abre al entrar al paso: el
    borrador si hay uno, si no el último validado."""
    borrador = next((r for r in recibos if r["docstatus"] == 0), None)
    validados = [r for r in recibos if r["docstatus"] == 1]
    completo = bool(validados) and pendiente <= _TOL_RECIBO and not borrador
    return {
        "receipts": recibos,
        "receipt": borrador or (validados[-1] if validados else None),
        "receipt_validated": completo,
        "recibido_completo": completo,
        "recibido_parcial": bool(validados) and not completo,
        "pendiente_recibir": round(pendiente, 6),
        "hay_recibo_validado": bool(validados),
        "ultimo_recibo_validado": validados[-1]["name"] if validados else None,
        "puede_nuevo_recibo": not borrador and pendiente > _TOL_RECIBO,
    }


def estado_recibos_oc(po):
    items = frappe.get_all("Purchase Order Item", filters={"parent": po}, fields=["qty", "received_qty"])
    # Tolerancia de ±5 % al recibir (contabilidad.validar_recepcion_contra_oc): un
    # renglón al que le falta 5 % o menos ya cuenta como recibido completo.
    from costeo_yelke.api.contabilidad import TOLERANCIA_RECEPCION_PCT

    hay_recibo = any(flt(i.received_qty) > 0 for i in items)
    pendiente = sum(max(flt(i.qty) - flt(i.received_qty), 0) for i in items
                    if not (hay_recibo and flt(i.received_qty) >= flt(i.qty) * (1 - TOLERANCIA_RECEPCION_PCT / 100.0) - 1e-6))
    return _estado_recibos(_recibos_de("Purchase Receipt", "purchase_order", po), pendiente)


def estado_recibos_sco(sco):
    items = frappe.get_all("Subcontracting Order Item", filters={"parent": sco}, fields=["qty", "received_qty"])
    return _estado_recibos(_recibos_de("Subcontracting Receipt", "subcontracting_order", sco),
                           _pendiente_por_recibir(items))


@frappe.whitelist()
def crear_recibo_oc(po: str, nuevo=0) -> dict:
    """Recibo de Compra de la OC (entrada a inventario), con el almacén de materias
    primas del costeo y los impuestos de compra (IVA).

    Sin ``nuevo`` (lo que se dispara solo al validar la OC y al abrir el paso) es
    idempotente: regresa el borrador abierto o el último recibo, y solo crea el
    primero. Con ``nuevo=1`` ("Registrar otro recibo") crea uno más por lo PENDIENTE,
    siempre que no haya un borrador abierto ni esté ya todo recibido."""
    requiere_vista("materia", "envios")
    po_doc = frappe.get_doc("Purchase Order", po)
    if po_doc.docstatus != 1:
        frappe.throw(_("Valida la orden de compra primero."))

    est = estado_recibos_oc(po)
    if est["receipt"] and est["receipt"]["docstatus"] == 0:
        return {"ok": True, "name": est["receipt"]["name"]}
    if est["receipts"] and not cint(nuevo):
        return {"ok": True, "name": est["receipt"]["name"]}
    if est["pendiente_recibir"] <= _TOL_RECIBO:
        frappe.throw(_("La orden {0} ya se recibió completa: no hay nada pendiente por recibir.").format(po))

    from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

    pr = make_purchase_receipt(po)  # solo trae lo pendiente de cada renglón
    if not pr.items:
        frappe.throw(_("La orden {0} ya no tiene nada pendiente por recibir.").format(po))
    costeo = po_doc.get("costeo")
    from costeo_yelke.api.compra_intercompania import ajustar_recibo_otra_compania, es_compra_otra_compania

    if es_compra_otra_compania(po_doc):
        # Comprada con otra razón social: entra al almacén de ESA compañía y todavía no
        # es material del proyecto (entra con el recibo interno).
        ajustar_recibo_otra_compania(pr, po_doc)
    else:
        wh = frappe.db.get_value("Costeo", costeo, "almacen_materias_primas") if costeo else None
        if wh:
            pr.set_warehouse = wh
            for it in pr.items:
                it.warehouse = wh
    _aplicar_impuestos_doc(pr)  # el PR normalmente hereda impuestos de la OC; aseguramos

    pr.flags.ignore_permissions = True
    pr.flags.ignore_mandatory = True
    pr.insert()
    return {"ok": True, "name": pr.name}


@frappe.whitelist()
def get_estado_recibos(doctype: str, name: str) -> dict:
    """Estado de recibos de una OC ("Purchase Order") o encargo ("Subcontracting Order")."""
    if doctype == "Subcontracting Order":
        return estado_recibos_sco(name)
    return estado_recibos_oc(name)


def _quitar_renglones_en_cero(doc):
    """En un recibo PARCIAL lo que no llegó se deja en 0: esos renglones se quitan
    (ERPNext no acepta renglones en cero). Si todos quedan en cero, se avisa."""
    quedan = [it for it in doc.items if flt(it.qty) > 0 or flt(it.get("rejected_qty")) > 0]
    if not quedan:
        frappe.throw(_("Captura la cantidad que llegó en al menos un renglón."))
    if len(quedan) != len(doc.items):
        doc.set("items", quedan)
        for i, it in enumerate(doc.items, 1):
            it.idx = i
    for it in doc.items:
        # recibido = aceptado + rechazado; si no se ajusta, ERPNext rechaza el recibo
        # al cambiar la cantidad aceptada.
        if it.meta.get_field("received_qty"):
            it.received_qty = flt(it.qty) + flt(it.get("rejected_qty"))


_OM_GENERAL = ["om_modelo", "om_tela", "om_color", "om_color_principal", "om_forro", "om_combinacion",
               "om_fecha_requerida", "om_ubicacion", "om_aberturas", "om_bordado", "om_estampado",
               "om_sublimado", "om_reflejante", "om_observaciones",
               "om_prendas_caballero_total", "om_prendas_dama_total"]
_OM_CAB = ["t28", "t30", "t32", "t34", "t36", "t40", "t42", "t44"]
_OM_DAMA = ["t5", "t7", "t9", "t11", "t13", "t15", "t17"]


def _om_decode_tables(doc):
    """Decodifica om_tablas_flexibles (formato meta/celda de ERPNext) a una
    estructura amigable para el SPA: [{name, unit, columns:[id], rows:[{id, cells:{col:val}}]}]."""
    grouped, order = {}, []
    for row in doc.get("om_tablas_flexibles") or []:
        tname = (row.tabla or "").strip() or "Tabla sin nombre"
        if tname not in grouped:
            grouped[tname] = {"name": tname, "unit": row.unidad or "", "columns": [], "rows": [], "row_map": {}, "layout": None}
            order.append(tname)
        b = grouped[tname]
        if not b["unit"] and row.unidad:
            b["unit"] = row.unidad
        if (row.fila or "") == "__meta__" and (row.columna or "") == "__layout__":
            try:
                b["layout"] = json.loads(row.valor or "{}") or {}
            except Exception:
                b["layout"] = {}
            if b["layout"].get("unidad") and not b["unit"]:
                b["unit"] = b["layout"]["unidad"]
            continue
        rid, cid = (row.fila or "").strip(), (row.columna or "").strip()
        if not rid or not cid:
            continue
        if rid not in b["row_map"]:
            b["row_map"][rid] = {"id": rid, "cells": {}}
            b["rows"].append(b["row_map"][rid])
        if cid not in b["columns"]:
            b["columns"].append(cid)
        b["row_map"][rid]["cells"][cid] = row.valor or ""

    out = []
    for tname in order:
        b = grouped[tname]
        layout = b["layout"] or {}
        lcols = [c for c in (layout.get("columnas") or []) if c]
        lrows = [r for r in (layout.get("filas") or []) if r]
        columns = lcols if lcols else list(b["columns"])
        if not columns:
            columns = ["c1"]
        ordered = []
        for rid in lrows:
            if rid not in ordered:
                ordered.append(rid)
        for r in b["rows"]:
            if r["id"] and r["id"] not in ordered:
                ordered.append(r["id"])
        rows = []
        for rid in ordered:
            rm = b["row_map"].get(rid) or {"id": rid, "cells": {}}
            cells = dict(rm["cells"])
            for c in columns:
                cells.setdefault(c, "")
            rows.append({"id": rid, "cells": cells})
        if not rows:
            rows = [{"id": "r1", "cells": {c: "" for c in columns}}]
        out.append({"name": b["name"], "unit": b["unit"] or "", "columns": columns, "rows": rows,
                    # A qué talleres va esta tabla (OM general; vacío = todos).
                    "proveedores": list(layout.get("proveedores") or [])})
    return out


def _om_encode_tables(doc, tables):
    """Vuelca la estructura amigable del SPA a om_tablas_flexibles con el formato
    meta/celda que consume ERPNext y el PDF."""
    doc.set("om_tablas_flexibles", [])
    for ti, table in enumerate(tables or []):
        tname = (str(table.get("name") or "").strip()) or f"Tabla {ti + 1}"
        unit = str(table.get("unit") or "")
        columns = [c for c in (table.get("columns") or []) if c] or ["c1"]
        rows = []
        for ri, r in enumerate(table.get("rows") or []):
            rid = (str(r.get("id") or "").strip()) or f"r{ri + 1}"
            rows.append({"id": rid, "cells": r.get("cells") or {}})
        if not rows:
            rows = [{"id": "r1", "cells": {}}]

        layout = {"columnas": columns, "filas": [r["id"] for r in rows], "unidad": unit}
        if table.get("proveedores"):
            layout["proveedores"] = [p for p in table.get("proveedores") if p]
        doc.append("om_tablas_flexibles", {
            "tabla": tname, "unidad": unit, "fila": "__meta__", "columna": "__layout__",
            "valor": json.dumps(layout),
        })
        for r in rows:
            for c in columns:
                val = r["cells"].get(c)
                val = "" if val is None else str(val)
                if not val:
                    continue
                doc.append("om_tablas_flexibles", {
                    "tabla": tname, "unidad": unit, "fila": r["id"], "columna": c, "valor": val,
                })


@frappe.whitelist()
def get_om(po: str) -> dict:
    """Campos de la Orden de Manufactura (instrucciones de confección) de una OC subcontratada."""
    doc = frappe.get_doc("Purchase Order", po)
    general = {}
    for f in _OM_GENERAL:
        v = doc.get(f)
        general[f] = str(v) if (f == "om_fecha_requerida" and v) else v

    def child(field, cols):
        out = []
        for r in doc.get(field) or []:
            row = {c: r.get(c) for c in cols}
            row["name"] = r.name
            out.append(row)
        return out

    return {
        "docstatus": doc.docstatus,
        # Editable desde CUALQUIER etapa del proyecto. Antes solo se permitía desde
        # la OC "maestra" (la primera creada), pero esa es una distinción interna:
        # la persona navega por taller, no por orden de creación, y se encontraba la
        # ficha bloqueada en 3 de las 4 etapas sin una razón que pudiera ver. Como la
        # ficha se replica a TODAS al guardar, editarla desde cualquiera es
        # exactamente equivalente -- la restricción solo estorbaba.
        "editable": doc.docstatus != 2,
        "general": general,
        "tallas_caballero": child("om_tallas_caballero", ["linea"] + _OM_CAB + ["total"]),
        "tallas_dama": child("om_tallas_dama", ["linea"] + _OM_DAMA + ["total"]),
        "procesos": child("om_procesos", ["proceso", "nombre_proceso", "ubicacion", "colores"]),
        "tablas": _om_decode_tables(doc),
        "archivos": [
            {"name": r.name, "archivo": r.archivo, "descripcion": r.descripcion}
            for r in (doc.get("om_archivos") or [])
        ],
    }


def _guardar_om_una(po: str, general=None, tallas_caballero=None, tallas_dama=None, procesos=None, tablas=None, archivos=None) -> str:
    """Guarda la Orden de Manufactura en UNA OC subcontratada. Uso interno -- ver
    guardar_om, que además la replica automáticamente al resto del proyecto (solo
    a las hermanas que sigan en borrador, ver ahí).

    Se permite en borrador O ya validada -- es una ficha técnica de proyecto, no
    parte de los términos comerciales de la OC, así que validar la OC no debe
    bloquearla (los campos om_* tienen allow_on_submit=1, ver patch v0_0_4). Solo
    se bloquea si la OC ya está CANCELADA (docstatus 2): esa ya no representa
    nada vigente."""
    doc = frappe.get_doc("Purchase Order", po)
    if doc.docstatus == 2:
        frappe.throw(_("La orden está cancelada; no se puede editar."))

    if general:
        g = json.loads(general) if isinstance(general, str) else general
        for f, v in g.items():
            if f in _OM_GENERAL and doc.meta.get_field(f):
                doc.set(f, v)

    def igual_que_hoy(field, filas):
        """Las tablas de la ficha se reescriben completas en cada guardado; si no
        cambió nada se dejan como están -- si no, cada guardado (también desde las otras
        órdenes del costeo) dejaba en la actividad "Agregó/Quitó renglón" sin cambio real."""
        def norm(r):
            return {k: (v if v not in ("", None) else None) for k, v in r.items()
                    if k not in ("name", "idx", "parent", "parentfield", "parenttype", "doctype", "owner",
                                 "creation", "modified", "modified_by", "docstatus")}
        actuales = [norm(r.as_dict()) for r in doc.get(field) or []]
        nuevas = [norm(r) for r in filas]
        return len(actuales) == len(nuevas) and all(
            all(a.get(k) == n.get(k) or (not a.get(k) and not n.get(k)) for k in n) for a, n in zip(actuales, nuevas))

    def set_tallas(field, rows_json, sizes, total_field):
        if rows_json is None:
            return
        rows = json.loads(rows_json) if isinstance(rows_json, str) else rows_json
        con_total = [{**{k: v for k, v in r.items() if k != "name"}, "total": sum(int(r.get(s) or 0) for s in sizes)} for r in rows]
        if igual_que_hoy(field, con_total):
            return
        doc.set(field, [])
        gran_total = 0
        for r in rows:
            row = {k: v for k, v in r.items() if k != "name"}
            total = sum(int(r.get(s) or 0) for s in sizes)
            row["total"] = total
            gran_total += total
            doc.append(field, row)
        if doc.meta.get_field(total_field):
            doc.set(total_field, gran_total)

    set_tallas("om_tallas_caballero", tallas_caballero, _OM_CAB, "om_prendas_caballero_total")
    set_tallas("om_tallas_dama", tallas_dama, _OM_DAMA, "om_prendas_dama_total")

    if procesos is not None:
        rows = json.loads(procesos) if isinstance(procesos, str) else procesos
        con_nombre = [{**{k: v for k, v in r.items() if k != "name"}, "proceso": r.get("proceso") or f"Proceso {i}"}
                      for i, r in enumerate(rows, 1)]
        if igual_que_hoy("om_procesos", con_nombre):
            rows = None
    if procesos is not None and rows is not None:
        doc.set("om_procesos", [])
        for i, r in enumerate(rows, 1):
            row = {k: v for k, v in r.items() if k != "name"}
            if not row.get("proceso"):
                row["proceso"] = f"Proceso {i}"
            doc.append("om_procesos", row)

    if tablas is not None:
        t = json.loads(tablas) if isinstance(tablas, str) else tablas
        _om_encode_tables(doc, t)

    if archivos is not None:
        a = json.loads(archivos) if isinstance(archivos, str) else archivos
        a = None if igual_que_hoy("om_archivos", [{"archivo": r.get("archivo"), "descripcion": r.get("descripcion")} for r in a]) else a
    if archivos is not None and a is not None:
        doc.set("om_archivos", [])
        for r in a:
            doc.append("om_archivos", {"archivo": r.get("archivo"), "descripcion": r.get("descripcion")})

    doc.flags.ignore_permissions = True
    doc.save()
    return doc.get("costeo")


@frappe.whitelist()
def guardar_om(po: str, general=None, tallas_caballero=None, tallas_dama=None, procesos=None, tablas=None, archivos=None) -> dict:
    """Guarda la Orden de Manufactura y la replica sola al resto de OC de
    subcontratación DEL MISMO COSTEO que sigan en borrador -- todas las etapas, todos
    los lotes (comparten la misma OC por etapa) y todas las OV/producciones del
    proyecto. Hay una sola ficha técnica por proyecto, no una por etapa: no hace falta
    volver a capturarla ni copiarla a mano en cada una.

    Se puede capturar desde CUALQUIER etapa: hay una sola ficha por proyecto y se
    replica a todas las demás, así que da igual desde cuál se edite. (Antes solo se
    aceptaba desde la primera OC creada -- una distinción interna que en la pantalla
    se veía como "no me deja editar nada" en 3 de las 4 etapas.)"""
    requiere_vista("preparacion")
    costeo = _guardar_om_una(po, general, tallas_caballero, tallas_dama, procesos, tablas, archivos)
    if costeo:
        origen = get_om(po)
        # VALIDADAS TAMBIÉN (docstatus < 2, o sea todo menos canceladas): la ficha
        # técnica es información del proyecto, no términos comerciales, y sus campos
        # tienen allow_on_submit -- _guardar_om_una ya lo permite explícitamente. Con
        # el filtro anterior (solo borrador) la ficha capturada en la maestra NUNCA
        # llegaba a las demás etapas, porque al abrir un lote las OC se crean y se
        # validan todas de un jalón: el taller de bordado abría su OC y encontraba la
        # ficha vacía y de solo lectura, sin forma de llenarla.
        hermanas = frappe.get_all(
            "Purchase Order",
            filters={"costeo": costeo, "is_subcontracted": 1,
                     "docstatus": ["<", 2], "name": ["!=", po]},
            pluck="name",
        )
        for p in hermanas:
            _guardar_om_una(
                p,
                general=json.dumps(origen["general"]),
                tallas_caballero=json.dumps(origen["tallas_caballero"]),
                tallas_dama=json.dumps(origen["tallas_dama"]),
                procesos=json.dumps(origen["procesos"]),
                tablas=json.dumps(origen["tablas"]),
                archivos=json.dumps(origen["archivos"]),
            )
    return {"ok": True}


@frappe.whitelist()
def get_subcontratos(plan: str) -> dict:
    """OC de subcontratación (maquila) ligadas al plan.

    Filtra por 'sales_order' en la línea de la OC (mismo criterio que get_recibos, para
    no tener dos campos distintos haciendo el mismo trabajo) -- si el costeo tiene
    varias OV con sus propios planes, cada plan solo ve SUS propias OC de maquila
    (ver plan_crear_subcontratacion, que las etiqueta al crearlas). Sin OV ligada al
    plan, cae a costeo completo."""
    sales_order = frappe.db.get_value("Production Plan Sales Order", {"parent": plan}, "sales_order")
    costeo = frappe.db.get_value("Production Plan", plan, "costeo")
    if sales_order:
        po_names = list(dict.fromkeys(
            frappe.get_all("Purchase Order Item", filters={"sales_order": sales_order}, pluck="parent")
        ))
    elif costeo and frappe.db.has_column("Purchase Order", "costeo"):
        po_names = frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1}, pluck="name")
    else:
        po_names = []
    pos = []
    if po_names:
        pos = frappe.get_all(
            "Purchase Order",
            filters={"name": ["in", po_names], "is_subcontracted": 1},
            fields=["name", "supplier", "supplier_name", "docstatus", "status", "grand_total", "per_received"]
                   + (["enviado_el"] if frappe.db.has_column("Purchase Order", "enviado_el") else []),
            order_by="creation asc",
        )
    return {"ocs": pos}


def _po_for_bom_item(bom_item, sales_order, costeo):
    """OC de subcontratación cuya línea de servicio produce `bom_item` (el
    sub-ensamblaje o producto terminado de una etapa) -- una etapa = una OC,
    etiquetada al crearse (fg_item) por _create_subcontracting_pos_from_stages."""
    names = []
    if sales_order:
        names = frappe.get_all(
            "Purchase Order Item", filters={"fg_item": bom_item, "sales_order": sales_order}, pluck="parent"
        )
    elif costeo and frappe.db.has_column("Purchase Order", "costeo"):
        costeo_pos = frappe.get_all(
            "Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1}, pluck="name"
        )
        if costeo_pos:
            names = frappe.get_all(
                "Purchase Order Item",
                filters={"fg_item": bom_item, "parent": ["in", costeo_pos]},
                pluck="parent",
            )
    names = list(dict.fromkeys(names))
    if not names:
        return None
    return frappe.db.get_value(
        "Purchase Order", {"name": ["in", names], "is_subcontracted": 1}, ["name", "docstatus"], as_dict=True
    )


def _lote_refs_del_costeo(costeo):
    """Todos los nombres de lote ya usados en un costeo, de cualquier OV: los
    declarados en la solicitud de material, los de las OC de material y los de los
    encargos a talleres. Sirve para que el siguiente lote nunca repita un nombre (ver
    get_lotes_produccion)."""
    refs = set()
    if frappe.db.has_column("Material Request Item", "lote_ref"):
        mrs = frappe.get_all("Material Request", filters={"costeo": costeo, "docstatus": ["<", 2]}, pluck="name")
        if mrs:
            refs |= set(frappe.get_all(
                "Material Request Item",
                filters={"parent": ["in", mrs], "lote_ref": ["not in", ["", None]]}, pluck="lote_ref"))
    pos = frappe.get_all("Purchase Order", filters={"costeo": costeo, "docstatus": ["<", 2]}, pluck="name") \
        if frappe.db.has_column("Purchase Order", "costeo") else []
    if pos and frappe.db.has_column("Purchase Order", "lote_ref"):
        refs |= set(frappe.get_all(
            "Purchase Order", filters={"name": ["in", pos], "lote_ref": ["not in", ["", None]]}, pluck="lote_ref"))
    if pos and frappe.db.has_column("Subcontracting Order", "lote_ref"):
        refs |= set(frappe.get_all(
            "Subcontracting Order",
            filters={"purchase_order": ["in", pos], "lote_ref": ["not in", ["", None]], "docstatus": ["<", 2]},
            pluck="lote_ref"))
    return sorted(r for r in refs if r)


def _ovs_del_costeo(costeo):
    """Órdenes de venta vivas (no canceladas) de un costeo."""
    if not costeo or not frappe.db.has_column("Sales Order", "costeo"):
        return []
    return frappe.get_all("Sales Order", filters={"costeo": costeo, "docstatus": ["<", 2]}, pluck="name")


def _ov_del_plan(plan):
    """La OV a la que está ligado un Production Plan (tabla hija nativa), o None."""
    return frappe.db.get_value("Production Plan Sales Order", {"parent": plan}, "sales_order") if plan else None


def _alcance_ov(costeo, sales_order=None, plan=None):
    """Qué documentos de producción pertenecen a UNA orden de venta del costeo.

    Un Costeo puede tener varias OV (réplicas de un pedido recurrente), cada una con
    su propio plan, su propia solicitud de material y sus propios lotes. Casi todos
    esos documentos se etiquetan solo con ``costeo``, así que sin este filtro la
    pantalla de la OV-B mostraba también los lotes, las órdenes de compra y las
    facturas de la OV-A.

    Devuelve ``None`` cuando no hace falta filtrar -- el costeo tiene UNA sola OV (el
    caso de siempre, y el de todos los datos viejos) o no se pudo resolver la OV -- y
    entonces todo se comporta exactamente igual que antes. Si no, un dict con los
    conjuntos de nombres en alcance.

    De dónde sale cada filtro (verificado contra los datos reales de sandbox):
    - Solicitudes de material: ``Material Request Item.production_plan``, que el
      propio plan llena al generarlas.
    - OC de MAQUILA: ``Purchase Order Item.production_plan``, que pone
      plan_crear_subcontratacion.
    - OC de MATERIA PRIMA: ``sales_order`` / ``material_request`` de la línea -- el
      mapeador nativo que las crea desde la Solicitud nunca copia production_plan
      (misma razón que se documenta en get_recibos).

    Las solicitudes de cotización, los presupuestos de proveedor, las remisiones y la
    tabla de lotes del costeo NO hacen falta aquí: todos se buscan por ``lote_ref``,
    que se mantiene único dentro del costeo (ver siguienteLoteLibre en el SPA)."""
    if not costeo:
        return None
    if plan and not sales_order:
        sales_order = _ov_del_plan(plan)
    if not sales_order:
        return None
    if len(_ovs_del_costeo(costeo)) <= 1:
        return None
    if not plan:
        plan = _get_plan_for_so(costeo, sales_order)

    mrs = set(frappe.get_all("Material Request", filters={"costeo": costeo, "docstatus": ["<", 2]}, pluck="name"))
    if plan:
        mrs &= set(frappe.get_all("Material Request Item", filters={"production_plan": plan}, pluck="parent"))
    else:
        mrs = set()

    pos = set(frappe.get_all("Purchase Order Item", filters={"sales_order": sales_order}, pluck="parent"))
    if plan:
        pos |= set(frappe.get_all("Purchase Order Item", filters={"production_plan": plan}, pluck="parent"))
    if mrs:
        pos |= set(frappe.get_all(
            "Purchase Order Item", filters={"material_request": ["in", list(mrs)]}, pluck="parent"))

    return {
        "sales_order": sales_order,
        "plan": plan,
        "material_requests": mrs,
        "purchase_orders": pos,
    }


@frappe.whitelist()
def get_lotes_produccion(plan: str) -> dict:
    """Vista por LOTE de la subcontratación. Cada lote se descompone en PARADAS (ver
    _lote_paradas): un paso del flujo en un taller = 1 o más Subcontracting Order (una
    por "ola" de entrega, ver parada_registrar_entrega) + su envío + su recibo. Un
    taller que maquila para varios productos en el mismo punto del flujo tiene UNA
    parada (con la cantidad de cada uno); uno que hace dos pasos NO adyacentes tiene
    DOS. Devuelve ``{productos: [...], lotes: [{lote_ref, productos, paradas,
    material_*}]}``; cada parada trae, además de su estado singular de siempre
    (`sco`/`transfer_done`/`receipt_validated`, de la PRIMERA entrega, por
    compatibilidad), `entregas` (lista completa, una por SCO) y `sub_ensamblajes`
    (checklist de las declaradas para ese producto que tocan esta parada, ver Costeo
    Sub Ensamblaje -- vacío si no declaró ninguna)."""
    costeo = frappe.db.get_value("Production Plan", plan, "costeo")
    if not costeo:
        return {"productos": [], "lotes": [], "lote_refs_costeo": []}

    # Solo lo de la OV de ESTE plan cuando el costeo tiene varias (ver _alcance_ov);
    # None = costeo de una sola OV, comportamiento idéntico al de siempre.
    alcance = _alcance_ov(costeo, plan=plan)
    pos_alcance = alcance["purchase_orders"] if alcance else None

    doc = frappe.get_doc("Costeo", costeo)
    pts_costeo = _productos_terminados_de_costeo(costeo)

    # {artículo de pieza: cuántas lleva UNA prenda} -- 2 para los puños, 1 para el
    # resto. Las cantidades que se guardan en las SCO son PIEZAS; todo lo que esta
    # función reporta hacia la pantalla va en PRENDAS, así que hace falta para
    # convertir. Un costeo sin piezas declaradas deja el mapa vacío y todo queda
    # en 1, igual que antes.
    por_prenda_fg = {}
    for _prod in {p.finished_item for p in doc.costeo_producto if p.finished_item}:
        _ps = _piece_states_de(doc, _prod)
        if not _ps.hay_piezas:
            continue
        for _est in _ps.estados:
            por_prenda_fg[_est.item] = flt(_est.cantidad) or 1.0

    # Materia prima: no está ligada a un producto específico (una Solicitud de
    # Material puede cubrir varios productos del mismo costeo), así que se agrupa
    # por lote_ref a nivel de COSTEO y se ofrece igual a todos los productos que
    # compartan ese lote_ref -- el usuario es quien decide, al capturar el lote de
    # entrega, con qué lote de subcontratación se corresponde.
    _f_mat = {"costeo": costeo, "is_subcontracted": 0, "lote_ref": ["not in", ["", None]], "docstatus": ["<", 2]}
    if pos_alcance is not None:
        _f_mat["name"] = ["in", list(pos_alcance) or [""]]
    material_pos = frappe.get_all(
        "Purchase Order",
        filters=_f_mat,
        fields=["name", "lote_ref", "docstatus", "supplier", "supplier_name", "per_received", "enviado_el", "company"],
        order_by="creation asc",
    ) if frappe.db.has_column("Purchase Order", "lote_ref") else []
    from costeo_yelke.api.compra_intercompania import estado_interno_oc

    for p in material_pos:
        # Puede tener VARIOS recibos (el proveedor entrega por partes, ver
        # estado_recibos_oc): receipt_validated = recibido COMPLETO.
        p.update(estado_recibos_oc(p["name"]))
        # Factura de compra de lo recibido (borrador o validada).
        # Facturación (api: crear_factura_compra, modo todos / recibo / anticipada).
        p["facturacion"] = facturacion_oc(p["name"])
        _fb = p["facturacion"]
        _f = next((f for f in _fb["facturas"] if f.docstatus == 0), None) or (_fb["facturas"][-1] if _fb["facturas"] else None)
        p["factura"] = {"name": _f.name, "docstatus": 1 if (_f.docstatus == 1 and _fb["completa"]) else 0} if _f else None
        # Comprada con otra razón social: sus pasos internos (remisión y recibo interno).
        p["interno"] = estado_interno_oc(p["name"])
    material_pos_by_lote = {}
    for p in material_pos:
        material_pos_by_lote.setdefault(p["lote_ref"], []).append(p)

    # Materiales ya divididos en lotes (Material Request Item.lote_ref) -- TODOS, ya
    # tengan OC o no: el orden de los proveedores en la pantalla del lote sale de esta
    # lista, así que debe ser estable (si sólo se listaran los que aún no tienen OC, el
    # proveedor que acaba de generar la suya desaparecería de aquí y su tarjeta
    # "saltaría" al final, reapareciendo sólo por material_pos). "Generar OC" se sigue
    # disparando a propósito desde la pantalla del lote, no automáticamente al validar
    # la solicitud (algo pudo cambiar entretanto: precio de un presupuesto, cantidad).
    mr_names = frappe.get_all("Material Request", filters={"costeo": costeo, "docstatus": 1}, pluck="name")
    if alcance is not None:
        mr_names = [m for m in mr_names if m in alcance["material_requests"]]
    has_sup = frappe.db.has_column("Material Request Item", "supplier")
    materiales_por_lote = {}
    # Fecha de cada lote -- para poder mostrarlos siempre en el orden en que de
    # verdad se van a entregar, sin importar en qué orden fueron llegando sus
    # documentos (SCO, OC de material...) a la base de datos. Se toma la más
    # antigua entre TODAS las fuentes que traigan fecha para ese lote_ref
    # (materia prima y maquila).
    fecha_por_lote = {}

    def _marcar_fecha(lote_ref, fecha):
        if lote_ref and fecha and (fecha_por_lote.get(lote_ref) is None or fecha < fecha_por_lote[lote_ref]):
            fecha_por_lote[lote_ref] = fecha

    if mr_names and frappe.db.has_column("Material Request Item", "lote_ref"):
        mri_rows = frappe.get_all(
            "Material Request Item",
            filters={"parent": ["in", mr_names], "lote_ref": ["not in", ["", None]]},
            fields=["parent", "item_code", "item_name", "qty", "uom", "lote_ref", "schedule_date"]
            + (["supplier"] if has_sup else []),
        )
        for r in mri_rows:
            _marcar_fecha(r["lote_ref"], r.get("schedule_date"))
            materiales_por_lote.setdefault(r["lote_ref"], {"mr": r["parent"], "items": []})
            materiales_por_lote[r["lote_ref"]]["items"].append({
                "item_code": r["item_code"], "item_name": r["item_name"],
                "qty": r["qty"], "uom": r["uom"], "supplier": (r.get("supplier") if has_sup else ""),
            })

    # RFQ / Presupuesto de proveedor ya generados por lote (uno por proveedor, se
    # disparan a mano desde la pantalla del lote) -- para mostrarlos como ya creados
    # en vez de volver a ofrecer el botón de generarlos.
    rfqs_por_lote, sqs_por_lote = {}, {}
    if frappe.db.has_column("Request for Quotation", "lote_ref"):
        for r in frappe.get_all(
            "Request for Quotation",
            filters={"costeo": costeo, "lote_ref": ["not in", ["", None]], "docstatus": ["<", 2]},
            fields=["name", "lote_ref", "docstatus"],
        ):
            sup = frappe.db.get_value("Request for Quotation Supplier", {"parent": r["name"]}, "supplier")
            rfqs_por_lote.setdefault(r["lote_ref"], []).append({"name": r["name"], "supplier": sup, "docstatus": r["docstatus"]})
    if frappe.db.has_column("Supplier Quotation", "lote_ref"):
        for r in frappe.get_all(
            "Supplier Quotation",
            filters={"costeo": costeo, "lote_ref": ["not in", ["", None]], "docstatus": ["<", 2]},
            fields=["name", "lote_ref", "supplier", "docstatus"],
        ):
            sqs_por_lote.setdefault(r["lote_ref"], []).append({"name": r["name"], "supplier": r["supplier"], "docstatus": r["docstatus"]})

    item_name_cache = {}

    def _inm(code):
        if code not in item_name_cache:
            item_name_cache[code] = frappe.db.get_value("Item", code, "item_name") or code
        return item_name_cache[code]

    img_cache = {}

    def _img(code):
        if code not in img_cache:
            img_cache[code] = frappe.db.get_value("Item", code, "image") or None
        return img_cache[code]

    def _bonito(code):
        """Nombre legible de un servicio: su item_name si difiere del código, si no
        el código con guiones/underscores como espacios y en formato título."""
        nombre = _inm(code)
        if nombre and nombre != code:
            return nombre
        return (code or "").replace("_", " ").replace("-", " ").strip().title()

    def _titulo_parada(parada):
        nombres = [_bonito(s) for s in parada.servicios]
        if len(nombres) == 1:
            return nombres[0]
        if not nombres:
            return parada.supplier
        return f"{nombres[0]} +{len(nombres) - 1}"

    # ---- SCO de maquila del costeo, con su estado (envío / recibo) ----
    _f_maq = {"costeo": costeo, "is_subcontracted": 1, "docstatus": ["<", 2]}
    if pos_alcance is not None:
        _f_maq["name"] = ["in", list(pos_alcance) or [""]]
    maquila_pos = frappe.get_all(
        "Purchase Order",
        filters=_f_maq,
        pluck="name",
    ) if frappe.db.has_column("Purchase Order", "costeo") else []
    scos_all = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": ["in", maquila_pos or [""]], "docstatus": ["<", 2]},
        fields=["name", "purchase_order", "lote_ref", "docstatus", "schedule_date", "creation"]
        + (["referencia_entrega"] if frappe.db.has_column("Subcontracting Order", "referencia_entrega") else []),
        order_by="creation asc",
    ) if maquila_pos else []
    factura_po_cache = {}
    for s in scos_all:
        s["items"] = frappe.get_all(
            "Subcontracting Order Item", filters={"parent": s["name"]}, fields=["item_code", "qty"]
        )
        s["transfer_done"] = bool(frappe.db.exists("Stock Entry", {
            "subcontracting_order": s["name"], "purpose": "Send to Subcontractor", "docstatus": 1,
        }))
        # Varios recibos por encargo (el taller entrega por partes, ver
        # estado_recibos_sco): receipt_validated = recibido COMPLETO.
        s.update(estado_recibos_sco(s["name"]))
        s["facturado"], s["factura"] = (_estado_factura_sco(s["name"], s["purchase_order"], factura_po_cache)
                                        if s["receipt_validated"] else (False, None))

    po_ds_cache = {}

    def _po_ds(po):
        if po not in po_ds_cache:
            po_ds_cache[po] = frappe.db.get_value("Purchase Order", po, "docstatus")
        return po_ds_cache[po]

    scos_by_lote = {}
    for s in scos_all:
        scos_by_lote.setdefault(s["lote_ref"] or "Sin lote", []).append(s)
        _marcar_fecha(s["lote_ref"], s.get("schedule_date"))

    lote_keys = list(dict.fromkeys(
        list(scos_by_lote.keys())
        + list(material_pos_by_lote.keys())
        + list(materiales_por_lote.keys())
    ))

    # Si nadie dividió la Solicitud en "Lotes de entrega" (mr_dividir_en_lotes) pero
    # solo existe UN lote de producción (el caso normal cuando no se quiere dividir),
    # no tiene caso exigir esa división manual: ese único lote absorbe TODA la
    # materia prima pendiente de la Solicitud tal cual, sin que nadie tenga que
    # repetir a mano la misma cantidad que ya está en la Solicitud. Con 2+ lotes de
    # producción SÍ hace falta dividir explícitamente (mr_dividir_en_lotes) -- ahí no
    # hay forma de adivinar sola qué material le toca a cada uno.
    if not materiales_por_lote and len(lote_keys) == 1 and mr_names:
        unico_lote = lote_keys[0]
        mri_rows_todos = frappe.get_all(
            "Material Request Item",
            filters={"parent": ["in", mr_names]},
            fields=["parent", "item_code", "item_name", "qty", "uom"] + (["supplier"] if has_sup else []),
        )
        if mri_rows_todos:
            materiales_por_lote[unico_lote] = {
                "mr": mri_rows_todos[0]["parent"],
                "items": [
                    {"item_code": r["item_code"], "item_name": r["item_name"], "qty": r["qty"], "uom": r["uom"],
                     "supplier": (r.get("supplier") if has_sup else "")}
                    for r in mri_rows_todos
                ],
            }

    todos_pts = [p.finished_item for p in doc.costeo_producto if p.finished_item]

    # Estructura de referencia del costeo (sin lote): para cada producto, la OC de
    # maquila de su primera parada -- la usa "Nuevo lote" para sugerir cantidades.
    estructura_ref, _fref = _lote_paradas(doc, {p: 1 for p in todos_pts})
    root_po_de_prod = {}
    for parada in estructura_ref:
        if parada.nivel == 0:
            for pr in parada.productos:
                root_po_de_prod.setdefault(pr, parada.po)

    lotes_out = []
    for lote_ref in lote_keys:
        scos_lote = scos_by_lote.get(lote_ref, [])
        materiales = materiales_por_lote.get(lote_ref)
        material_pos_lote = material_pos_by_lote.get(lote_ref, [])

        # Cantidad real por producto en el lote: se prefiere el fg TERMINAL (el que
        # coincide exactamente con el producto -- op.is_terminal hace
        # op.output_item = producto_terminado, ver _resolve_production_operations),
        # que es la única cifra que de verdad representa "piezas terminadas del
        # lote". Los demás fg (de etapas intermedias) son contadores propios de esa
        # etapa que pueden ACUMULAR de más con varias entregas/"olas" (ver
        # parada_registrar_entrega) sin que eso signifique que el lote creció -- de
        # ahí que ya NO se pueda usar el máximo entre todos los fg como antes (eso
        # mostraría, ej., 3000 en vez de las 1000 piezas reales del lote en cuanto
        # una etapa intermedia recibe 3 olas). Solo si el fg terminal todavía no
        # tiene ninguna SCO (parada aún no abierta) se cae al máximo de las
        # intermedias, nada más para no dejar la tarjeta en blanco.
        qty_por_fg = {}
        for s in scos_lote:
            for it in s["items"]:
                qty_por_fg[it["item_code"]] = qty_por_fg.get(it["item_code"], 0) + flt(it["qty"])
        qty_por_prod, qty_por_prod_fallback = {}, {}
        for fg, q in qty_por_fg.items():
            pr = _producto_de_fg(fg, pts_costeo)
            if not pr:
                continue
            if fg == pr:
                qty_por_prod[pr] = round(q)
            else:
                # De PIEZAS a PRENDAS: cada pieza representa las mismas prendas, solo
                # que contadas en su propia unidad (40 puños son 20 prendas). Se
                # divide entre las que lleva una prenda y se toma el máximo, no la
                # suma: sumarlas daba 7x la cantidad del lote (20 prendas se leían
                # como 140) y de ahí salía una explosión de materia prima siete veces
                # mayor.
                qty_por_prod_fallback[pr] = max(
                    qty_por_prod_fallback.get(pr, 0),
                    round(q / (por_prenda_fg.get(fg) or 1.0)))
        for pr, q in qty_por_prod_fallback.items():
            qty_por_prod.setdefault(pr, q)

        # Cantidad DECLARADA del lote (Costeo Lote): es lo que la persona capturó al
        # dividir la Solicitud por piezas. Manda sobre cualquier derivación cuando
        # todavía no hay una Subcontracting Order de la etapa terminal -- sin esto,
        # un lote recién nacido del lado de materia prima aparecía "sin cantidad" y
        # la pantalla volvía a pedir un número que ya estaba capturado.
        for row in (doc.get("tabla_lotes_costeo") or []):
            if row.lote_ref != lote_ref or flt(row.piezas) <= 0:
                continue
            qty_por_prod.setdefault(row.producto_terminado, round(flt(row.piezas)))

        # Estructura de paradas: si aún no hay SCO (lote de material), todos los
        # productos del costeo (cantidad 0) para mostrar qué talleres hará falta.
        estructura = qty_por_prod or {p: 0 for p in todos_pts}
        paradas, _faltan = _lote_paradas(doc, {p: (q or 1) for p, q in estructura.items()})

        paradas_out = []
        for parada in paradas:
            fgset = set(parada.fg_items)
            # Una parada puede tener VARIAS entregas (SCO) -- una por "ola" de
            # sub-ensamblaje, ver parada_registrar_entrega -- no solo la primera.
            scos_parada = [
                s for s in scos_lote
                if s["purchase_order"] == parada.po
                and any(it["item_code"] in fgset for it in s["items"])
            ]
            sco = scos_parada[0] if scos_parada else None
            entregas = [{
                "sco": s["name"],
                "referencia_entrega": s.get("referencia_entrega") or "",
                "cantidad": _prendas_de_encargo(s["items"], fgset, por_prenda_fg),
                "schedule_date": s.get("schedule_date"),
                "sco_docstatus": s["docstatus"],
                "transfer_done": s["transfer_done"],
                "receipt": s["receipt"],
                "receipt_validated": s["receipt_validated"],
                "receipts": s.get("receipts") or [],
                "recibido_parcial": s.get("recibido_parcial", False),
                "pendiente_recibir": s.get("pendiente_recibir", 0),
            } for s in scos_parada]

            productos_parada = []
            for pr in parada.productos:
                # En PRENDAS, igual que qty_por_prod: cada renglón de la SCO es una
                # pieza contada en su propia unidad, así que se divide entre las que
                # lleva una prenda y se toma el máximo. Sumarlas contaba la misma
                # prenda una vez por pieza.
                q = 0
                if sco:
                    q = round(max((
                        flt(it["qty"]) / (por_prenda_fg.get(it["item_code"]) or 1.0)
                        for it in sco["items"]
                        if it["item_code"] in fgset
                        and _producto_de_fg(it["item_code"], pts_costeo) == pr
                    ), default=0))
                productos_parada.append({"finished_item": pr, "item_name": _inm(pr), "qty": q})

            # Checklist de sub-ensamblajes declarados que tocan esta parada (ver
            # Costeo Sub Ensamblaje) -- vacío si el producto no declaró ninguno,
            # y SIEMPRE vacío en la parada terminal: ahí solo se entrega un tipo
            # de cosa (la prenda ya armada), sin importar cuántos
            # sub-ensamblajes distintos se juntaron para llegar a ella (ver
            # _multiplicador_por_operacion -- la terminal es 1x siempre).
            # Lo registrado de cada pieza se mide sobre los RENGLONES reales de las
            # SCO, no sobre el texto de `referencia_entrega`. Con el texto, una
            # entrega que cubría varias piezas de un jalón (del corte salen las 6 de
            # un mismo tendido) no marcaba ninguna y la parada se quedaba
            # "pendiente" para siempre.
            sub_ensamblajes_out = []
            for s in _parada_subensamblajes(doc, parada):
                suyos = set(s.fg_items)
                registrado = round(sum(
                    flt(it["qty"]) for sc in scos_parada for it in sc["items"]
                    if it["item_code"] in suyos
                ))
                sub_ensamblajes_out.append({
                    "nombre": s.nombre,
                    "registrado": registrado,
                    "pendiente": registrado <= 0,
                })

            paradas_out.append({
                "parada_id": parada.parada_id,
                "supplier": parada.supplier,
                "titulo": _titulo_parada(parada),
                "servicios": parada.servicios,
                "fg_items": parada.fg_items,
                "productos": productos_parada,
                "recibe_de": sorted(parada.recibe_de),
                "es_terminal": parada.es_terminal,
                "orden": parada.orden,
                "nivel": parada.nivel,
                "po": parada.po,
                "po_docstatus": _po_ds(parada.po),
                "sco": sco["name"] if sco else None,
                "sco_docstatus": sco["docstatus"] if sco else None,
                "transfer_done": sco["transfer_done"] if sco else False,
                "receipt": sco["receipt"] if sco else None,
                "receipt_validated": sco["receipt_validated"] if sco else False,
                "entregas": entregas,
                "sub_ensamblajes": sub_ensamblajes_out,
                # Lo que ya entregó este taller (todos sus lotes) y aún no se le factura.
                "maquila_pendiente": _maquila_pendiente_de_facturar(parada.po) if parada.po else 0,
                # La factura de maquila de lo que ya entregó en esta parada, si existe
                # (``{name, docstatus}``). Se usa para llegar a ella desde un enlace.
                "factura": next((s["factura"] for s in scos_parada if s.get("factura")), None),
            })

        ramas, terminal_rama, etapas_rama, cadena_rama = _ramas_por_pieza(
            doc, paradas, paradas_out, scos_lote, por_prenda_fg)

        done_maquila = bool(paradas_out) and all(p["receipt_validated"] for p in paradas_out)
        done_material = all(mp.get("receipt_validated") for mp in material_pos_lote)
        # Entrega al cliente: lo que el lote ya produjo y falta remisionar. Se puede
        # remisionar en cuanto termina TODA su maquila (último taller recibido).
        entrega = _entrega_de_lote(costeo, lote_ref)
        entrega["producido"] = sum(d["producido"] for d in entrega["productos"].values())
        entrega["pendiente"] = sum(d["pendiente"] for d in entrega["productos"].values())
        entrega["lista"] = done_maquila and entrega["pendiente"] > 0
        lotes_out.append({
            "lote_ref": lote_ref,
            "schedule_date": fecha_por_lote.get(lote_ref) or (scos_lote[0]["schedule_date"] if scos_lote else None),
            "done": done_maquila and done_material,
            "productos": [
                {"finished_item": p, "item_name": _inm(p), "qty": q, "image": _img(p)}
                for p, q in sorted(qty_por_prod.items())
            ],
            "paradas": paradas_out,
            "ramas": ramas,
            "rama_etapas": etapas_rama,
            "rama_terminal": terminal_rama,
            "rama_cadena": cadena_rama,
            "entrega": entrega,
            "material_pos": material_pos_lote,
            "material_mr": materiales["mr"] if materiales else None,
            "material_items": materiales["items"] if materiales else [],
            "material_rfqs": rfqs_por_lote.get(lote_ref, []),
            "material_sqs": sqs_por_lote.get(lote_ref, []),
        })

    # Siempre en el orden en que de verdad se van a entregar (por fecha), no en
    # el orden incidental en que sus documentos fueron llegando a la base de
    # datos -- un lote sin ninguna fecha capturada todavía se manda al final,
    # no se queda al azar entre los que sí tienen.
    # Con la misma fecha, por número de lote: el Lote 2 antes que el 3 (Python
    # conserva el orden de llegada en un empate, y ese salía 3, 2).
    def _num_lote(ref):
        m = re.search(r"(\d+)\s*$", ref or "")
        return (0, int(m.group(1)), ref) if m else (1, 0, ref or "")

    lotes_out.sort(key=lambda lote: (lote["schedule_date"] is None, lote["schedule_date"] or "",
                                     _num_lote(lote["lote_ref"])))

    return {
        "productos": [
            {
                "finished_item": p.finished_item,
                "item_name": _inm(p.finished_item),
                "root_po": root_po_de_prod.get(p.finished_item),
                "root_po_docstatus": _po_ds(root_po_de_prod[p.finished_item])
                if root_po_de_prod.get(p.finished_item) else None,
            }
            for p in doc.costeo_producto if p.finished_item
        ],
        "lotes": lotes_out,
        # TODOS los lote_ref del costeo, también los de las otras OV. El nombre del
        # lote ("Lote 3") es la llave con la que se buscan la tabla de lotes del
        # costeo, las remisiones, las solicitudes de cotización y los presupuestos,
        # que son del COSTEO y no de la OV: si dos OV abrieran cada una su "Lote 1",
        # se pisarían. Por eso la numeración sigue corrida entre OV (ver
        # siguienteLoteLibre en el SPA), aunque cada una solo vea los suyos.
        "lote_refs_costeo": _lote_refs_del_costeo(costeo),
    }


# =============================================================================
# FLUJO DE SUBCONTRATACIÓN (nuevo): OC → Subcontracting Order → Transferencia → Recibo
# =============================================================================

def _party_links(doctype, party, link_doctype="Supplier"):
    """Direcciones/contactos ligados a un proveedor o cliente (Dynamic Link)."""
    if not party:
        return []
    names = frappe.get_all(
        "Dynamic Link",
        filters={"link_doctype": link_doctype, "link_name": party, "parenttype": doctype},
        pluck="parent",
    )
    label_field = "address_title" if doctype == "Address" else "name"
    out = []
    for n in dict.fromkeys(names):
        label = frappe.db.get_value(doctype, n, label_field) or n
        out.append({"value": n, "label": label})
    return out


def _producto_de_fg(fg_item, productos_terminados):
    """Producto terminado al que pertenece un ``fg_item`` de OC/SCO de maquila.

    ``fg_item`` es o el código del producto terminado tal cual (operación terminal)
    o un sintético ``"<PT> · <slug>"`` (sub-ensamblaje de una operación intermedia,
    ver _resolve_production_operations). ``productos_terminados`` debe venir
    ordenado de más largo a más corto para que un PT que sea prefijo de otro no
    gane primero."""
    if not fg_item:
        return None
    for pt in productos_terminados:
        if fg_item == pt or fg_item.startswith(pt + " · "):
            return pt
    return None


def _productos_terminados_de_costeo(costeo):
    """Códigos de producto terminado de un costeo, ordenados de más largo a más
    corto (ver _producto_de_fg)."""
    if not costeo:
        return []
    pts = frappe.get_all("Costeo Producto", filters={"parent": costeo}, pluck="finished_item")
    return sorted({p for p in pts if p}, key=len, reverse=True)


def _po_subcontratacion_lineas(po_doc, productos=None) -> list:
    """Detalle por línea (una por Purchase Order Item) del avance de subcontratación
    de una OC -- puede agrupar varias etapas del mismo proveedor en renglones
    separados (ver _create_subcontracting_pos_from_stages -- ej. 3 servicios de
    bordado distintos, mismo bordador, en una sola OC). qty_subcontratada suma
    TODAS las Subcontracting Order (borrador + validadas, docstatus<2) vinculadas
    por 'purchase_order_item' (campo NATIVO de Subcontracting Order Item que
    apunta a la fila exacta de origen), así que el avance de cada línea nunca se
    mezcla con el de las demás aunque compartan la misma OC. Con una sola línea
    (el caso de siempre hasta ahora) esto se comporta idéntico a antes.

    Cada línea trae ``producto`` (el PT al que pertenece su fg_item) -- una OC de un
    proveedor que maquila para VARIOS productos del costeo tiene líneas de cada uno,
    y el saldo pendiente / los lotes se calculan por producto, no mezclados.
    ``productos`` (iterable), si se pasa, filtra a solo las líneas de esos PT."""
    pts = _productos_terminados_de_costeo(po_doc.get("costeo"))
    items = po_doc.items or []
    sco_names = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": po_doc.name, "docstatus": ["<", 2]},
        pluck="name",
        order_by="creation asc",
    )
    qty_por_po_item = {}
    if sco_names:
        for r in frappe.get_all(
            "Subcontracting Order Item",
            filters={"parent": ["in", sco_names]},
            fields=["purchase_order_item", "qty"],
        ):
            qty_por_po_item[r.purchase_order_item] = qty_por_po_item.get(r.purchase_order_item, 0) + flt(r.qty)

    # Los renglones de OC que comparten fg_item son UNA sola pieza repartida entre
    # varios servicios del mismo proveedor (ver _resolve_production_operations): se
    # colapsan sumando sus porciones para que la pieza cuente como una. Renglones con
    # fg_item DISTINTO son piezas distintas y se dejan por separado (el llamador toma
    # el mínimo entre ellas -- un lote combinado no puede pasar de la más corta).
    por_fg = {}
    orden = []
    for it in items:
        # En PIEZAS (fg_item_qty), que es la unidad de Subcontracting Order Item.qty
        # -- it.qty (de la OC) está en unidades de SERVICIO, no siempre 1:1 con piezas.
        qty_total_linea = flt(it.get("fg_item_qty")) or flt(it.qty)
        qty_sub_linea = qty_por_po_item.get(it.name, 0)
        key = it.get("fg_item") or it.name
        if key not in por_fg:
            por_fg[key] = {
                "purchase_order_item": it.name,
                "purchase_order_items": [],
                "fg_item": it.get("fg_item"),
                "producto": _producto_de_fg(it.get("fg_item") or "", pts),
                "servicios": [],
                "qty_total": 0.0,
                "qty_subcontratada": 0.0,
            }
            orden.append(key)
        d = por_fg[key]
        d["purchase_order_items"].append(it.name)
        d["servicios"].append(it.item_code)
        d["qty_total"] += qty_total_linea
        d["qty_subcontratada"] += qty_sub_linea

    lineas = []
    for key in orden:
        d = por_fg[key]
        d["servicio"] = " + ".join(dict.fromkeys(d["servicios"]))
        # Las prendas se subcontratan en piezas enteras -- la suma de porciones
        # fraccionarias (5000/3 x 3) puede quedar en 5000.001 por redondeo de campo.
        d["qty_total"] = round(d["qty_total"], 3)
        if abs(d["qty_total"] - round(d["qty_total"])) < 0.01:
            d["qty_total"] = float(round(d["qty_total"]))
        d["qty_subcontratada"] = round(d["qty_subcontratada"], 3)
        d["qty_pendiente"] = round(d["qty_total"] - d["qty_subcontratada"], 3)
        # Mismo criterio de pieza entera: un pendiente de ±0.01 es polvo de
        # redondeo del reparto entre servicios (1000/3 en varias tandas), no un
        # saldo real -- se aplana a entero para no ofrecer un lote de "0.002 pz".
        if abs(d["qty_pendiente"] - round(d["qty_pendiente"])) < 0.01:
            d["qty_pendiente"] = float(round(d["qty_pendiente"]))
        lineas.append(d)

    if productos is not None:
        productos = set(productos)
        lineas = [l for l in lineas if l.get("producto") in productos]
    return lineas


def _po_saldo_por_producto(po_doc) -> dict:
    """{producto: saldo_pendiente} de una OC de maquila -- el saldo de cada producto
    es el MÍNIMO entre sus propias líneas (un lote combinado no puede prometer más
    piezas que el servicio más corto de ese producto), calculado de forma
    independiente por producto para no mezclar dos prendas del mismo proveedor."""
    saldos = {}
    for l in _po_subcontratacion_lineas(po_doc):
        prod = l.get("producto")
        if prod is None:
            continue
        pend = flt(l["qty_pendiente"])
        saldos[prod] = pend if prod not in saldos else min(saldos[prod], pend)
    return saldos


def _po_saldo_por_fg(po_doc) -> dict:
    """{fg_item: saldo_pendiente} de una OC de maquila -- _po_subcontratacion_lineas
    ya colapsa por fg_item (los k servicios que comparten pieza son una línea), así
    que hay una entrada por sub-ensamblaje. Sirve para el saldo de UNA parada (un
    taller que hace varios pasos del flujo tiene un fg_item por paso)."""
    return {
        l["fg_item"]: flt(l["qty_pendiente"])
        for l in _po_subcontratacion_lineas(po_doc)
        if l.get("fg_item")
    }


@frappe.whitelist()
def sub_get_flujo(po: str) -> dict:
    """Estado del flujo de subcontratación de una OC: validada → Subcontracting Order(s)
    → transferencia de material (Stock Entry) → Subcontracting Receipt.

    Una OC puede tener VARIAS Subcontracting Order parciales (lotes escalonados en
    fechas distintas); cada una trae su propio avance de transferencia y recibo.

    'lineas' (ver _po_subcontratacion_lineas) trae el detalle por renglón cuando la
    OC agrupa varias etapas del mismo proveedor; los escalares
    qty_total/qty_subcontratada/qty_pendiente siguen existiendo para no romper al
    llamador, pero ahora son el MÍNIMO entre líneas -- un lote combinado (una sola
    Subcontracting Order que cubre todas a la vez) nunca puede prometer más piezas
    que el renglón más corto. Con una sola línea el mínimo es exactamente ese
    valor, cero cambio de comportamiento."""
    po_doc = frappe.get_doc("Purchase Order", po)
    lineas = _po_subcontratacion_lineas(po_doc)

    # OJO: qty_pendiente NO es qty_total - qty_subcontratada (esos dos mínimos
    # pueden venir de líneas DISTINTAS y restarlos entre sí puede dar un saldo mayor
    # al real -- ej. línea A 250 total/100 hecho = 150 pendiente, línea B 250/50 =
    # 200 pendiente; min(total)-min(subcontratada) = 250-50 = 200, pero un lote de
    # 200 más rebasaría el total de la línea A). Cada escalar es el mínimo de SU
    # PROPIA columna entre líneas, de forma independiente.
    qty_total = min((l["qty_total"] for l in lineas), default=0)
    qty_subcontratada = min((l["qty_subcontratada"] for l in lineas), default=0)
    qty_pendiente = min((l["qty_pendiente"] for l in lineas), default=0)

    out = {
        "po_validated": po_doc.docstatus == 1,
        "supplier": po_doc.supplier,
        "lineas": lineas,
        "qty_total": qty_total,
        "qty_subcontratada": qty_subcontratada,
        "qty_pendiente": qty_pendiente,
        "scos": [],
        "warehouses": frappe.get_all(
            "Warehouse",
            filters={"company": po_doc.company, "is_group": 0, "disabled": 0},
            fields=["name", "warehouse_name"],
            order_by="name asc",
        ),
        "address_options": _party_links("Address", po_doc.supplier),
        "contact_options": _party_links("Contact", po_doc.supplier),
    }
    sco_names = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": po, "docstatus": ["<", 2]},
        pluck="name",
        order_by="creation asc",
    )
    # De qué almacén sale cada cosa que se le manda al taller: MISMA regla que la
    # transferencia (_aplicar_almacenes_origen_por_material) -- piezas de la etapa
    # anterior de Trabajo en Proceso, materia prima de Materia Prima. Para mostrar
    # en pantalla qué se manda, de dónde y si alcanza, antes de enviar.
    mp_wh, wip_wh, semi_terminados = _stage_material_warehouses(po) if sco_names else (None, None, set())
    nombres_item = {}

    def _nombre(code):
        if code not in nombres_item:
            nombres_item[code] = frappe.db.get_value("Item", code, "item_name") or code
        return nombres_item[code]

    def _sale_de(code):
        return (wip_wh if code in semi_terminados else mp_wh) or mp_wh or wip_wh

    # Lo que se le manda se cuenta en la UDM en que se compró (ver _uom_envio).
    cache_uom = {}

    def _envio(code):
        uom, factor, entero = _uom_envio(code, po_doc.get("costeo"), cache_uom)
        return {"uom_envio": uom, "factor_envio": flt(factor) or 1.0, "envio_entero": 1 if entero else 0}

    for sco_name in sco_names:
        sco = frappe.get_doc("Subcontracting Order", sco_name)
        from costeo_yelke.api.envio_extra import info_envio as _ie
        _info_envio = _ie(sco)
        entry = {
            "name": sco.name,
            "docstatus": sco.docstatus,
            "status": sco.status,
            "schedule_date": sco.schedule_date,
            "supplier": sco.supplier,
            "supplier_warehouse": sco.supplier_warehouse,
            "set_warehouse": sco.set_warehouse,
            "supplier_address": sco.supplier_address,
            "contact_person": sco.contact_person,
            "shipping_address": sco.shipping_address,
            "distribute_additional_costs_based_on": sco.distribute_additional_costs_based_on or "Qty",
            "total_additional_costs": sco.total_additional_costs,
            "per_received": sco.per_received,
            "additional_costs": [
                {"name": r.name, "description": r.description, "amount": flt(r.get("flete_importe_capturado")) or r.amount, "expense_account": r.expense_account,
                 "proveedor_flete": r.get("proveedor_flete"), "poliza_flete": r.get("poliza_flete"),
                 "flete_incluye_iva": cint(r.get("flete_incluye_iva")), "factura_flete": r.get("factura_flete"),
                 "base": flt(r.get("amount"))}
                for r in (sco.additional_costs or [])
            ],
            "supplied_items": [
                {
                    "rm_item_code": r.rm_item_code,
                    "item_name": _nombre(r.rm_item_code),
                    "required_qty": r.required_qty,
                    "supplied_qty": r.supplied_qty,
                    "reserve_warehouse": getattr(r, "reserve_warehouse", None),
                    "stock_uom": r.stock_uom,
                    "sale_de": _sale_de(r.rm_item_code),
                    "disponible": flt(frappe.db.get_value(
                        "Bin", {"item_code": r.rm_item_code, "warehouse": _sale_de(r.rm_item_code)},
                        "actual_qty")) if _sale_de(r.rm_item_code) else None,
                    **_envio(r.rm_item_code),
                    # Mandar de más, hasta lo del proyecto (api/envio_extra.py).
                    **_info_envio.get(r.rm_item_code, {}),
                }
                for r in (sco.supplied_items or [])
            ],
            "service_items": [
                {"item_code": r.item_code, "item_name": _nombre(r.item_code), "qty": r.qty, "rate": r.rate,
                 "amount": r.amount, "fg_item": r.fg_item, "fg_item_qty": r.fg_item_qty}
                for r in (sco.service_items or [])
            ],
            # Lo que el taller va a ENTREGAR (las piezas resultantes del encargo).
            "items": [
                {"item_code": r.item_code, "item_name": _nombre(r.item_code), "qty": r.qty,
                 "received_qty": r.received_qty, "stock_uom": r.stock_uom, "warehouse": r.warehouse}
                for r in (sco.items or [])
            ],
            "transfer": {"done": False, "entries": []},
            "receipts": [],
        }

        ses = frappe.get_all(
            "Stock Entry",
            filters={"subcontracting_order": sco.name, "purpose": "Send to Subcontractor"},
            fields=["name", "docstatus"],
            order_by="creation asc",
        )
        entry["transfer"]["entries"] = ses
        entry["transfer"]["done"] = any(s.docstatus == 1 for s in ses)

        scr_parents = list(dict.fromkeys(frappe.get_all(
            "Subcontracting Receipt Item",
            filters={"subcontracting_order": sco.name, "docstatus": ["<", 2]},
            pluck="parent",
        )))
        entry["receipts"] = [
            dict(zip(("name", "docstatus", "status"),
                     frappe.db.get_value("Subcontracting Receipt", p, ["name", "docstatus", "status"])))
            for p in scr_parents
        ]
        entry["estado_recibos"] = estado_recibos_sco(sco.name)
        out["scos"].append(entry)

    return out


def _sub_qty_disponible_info(po: str, producto: str = None) -> dict:
    """Cuántas unidades del servicio se pueden subcontratar YA, según la materia prima
    que hay en stock ahora mismo -- para sugerir (y limitar) la cantidad de un lote de
    subcontratación sin necesidad de crear la SCO a ciegas y descubrir hasta la
    transferencia que faltaba material (o, peor, tomar de una vez el 100% del saldo de
    la OC sin fijarse en el stock real). Uso interno -- ver sub_qty_disponible (misma
    info por API) y sub_crear_sco (que la usa para no dejar crear un lote más grande
    de lo que el stock real soporta).

    ``producto``, si se pasa, restringe el cálculo a las líneas de ESE producto
    terminado -- para una OC de un proveedor que maquila para varios productos del
    costeo, cada uno con su propio saldo y su propio consumo de materia prima.

    'supplied_items' (la explosión de materia prima por BOM) sólo la calcula ERPNext
    en el ciclo completo de validate() de la Subcontracting Order -- reconstruirlo a
    mano aquí duplicaría esa lógica y se desincroniza fácil con factores de
    conversión/UOM. Así que se crea una SCO real EN BORRADOR (para que corra el
    cálculo nativo tal cual), se lee, y se borra de inmediato -- nunca se valida ni se
    deja rastro, es puro cómputo."""
    from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order

    po_doc = frappe.get_doc("Purchase Order", po)
    if po_doc.docstatus != 1:
        frappe.throw(_("Valida la orden de compra primero."))

    sco_draft = make_subcontracting_order(po)
    sco_draft = frappe.get_doc(sco_draft) if isinstance(sco_draft, dict) else sco_draft
    if producto:
        # Recorte ANTES de insert() para que la explosión de materia prima
        # (supplied_items, la calcula el validate() nativo) sea solo la de este producto.
        pts = _productos_terminados_de_costeo(po_doc.get("costeo"))
        sco_draft.set("items", [
            it for it in (sco_draft.get("items") or [])
            if _producto_de_fg(it.item_code, pts) == producto
        ])
        sco_draft.set("service_items", [
            si for si in (sco_draft.get("service_items") or [])
            if _producto_de_fg(si.get("fg_item"), pts) == producto
        ])
        if not sco_draft.get("items"):
            return {"saldo_pendiente": 0, "sugerido": 0, "limitado_por_stock": False, "materiales": []}
    sco_draft.flags.ignore_permissions = True
    sco_draft.flags.ignore_mandatory = True
    sco_draft.insert()
    frappe.delete_doc("Subcontracting Order", sco_draft.name, force=True, ignore_permissions=True)

    # En PIEZAS (items), no en unidades de servicio (service_items): required_qty de la
    # materia prima está calculado para las piezas, así que dividir entre el servicio
    # daría un consumo por unidad inflado (x3 en una etapa de 3 salidas) y el chequeo
    # de stock rechazaría lotes que sí alcanzan.
    #
    # Las filas de sco_draft.items que comparten item_code (el FG producido) son la
    # MISMA pieza repartida entre varios servicios del mismo proveedor (ver
    # _resolve_production_operations): se SUMAN sus porciones para reconstruir la
    # pieza. El mínimo se toma entre piezas DISTINTAS -- un lote combinado no puede
    # pasar de la pieza con menos saldo.
    por_fg = {}
    for r in (sco_draft.items or []):
        por_fg[r.item_code] = por_fg.get(r.item_code, 0) + flt(r.qty)
    saldo_pendiente = min(por_fg.values(), default=0)
    # ±0.01 = polvo de redondeo del reparto entre servicios (ver
    # _po_subcontratacion_lineas), no un saldo real -- las prendas son piezas enteras.
    if abs(saldo_pendiente - round(saldo_pendiente)) < 0.01:
        saldo_pendiente = float(round(saldo_pendiente))
    mp, wip, semi_terminados = _stage_material_warehouses(po)

    materiales = []
    limite = None
    for r in (sco_draft.supplied_items or []):
        # Contra la cantidad de SU PROPIA pieza (main_item_code), no contra el mínimo
        # global: en una OC que maquila para varios productos del costeo, dividir la
        # materia prima del producto grande entre la cantidad del chico daba un
        # consumo por unidad disparatado y una sugerencia absurda (ej. 51 en vez de
        # 3,861 -- 10,866 m de tela del producto de 7,494 divididos entre las 100
        # piezas del otro).
        qty_de_su_pieza = flt(por_fg.get(r.get("main_item_code"))) or saldo_pendiente
        consumo_por_unidad = (flt(r.required_qty) / qty_de_su_pieza) if qty_de_su_pieza else 0
        # OJO: NO usar r.reserve_warehouse -- es un default nativo de ERPNext (pensado
        # para su flujo de "Reserve Stock" en la propia SCO) que no tiene relación con
        # el almacén real que usa este costeo por etapa; usarlo hacía que el chequeo
        # revisara el stock de un almacén equivocado (a veces con más existencia de la
        # real) y dejara pasar cantidades que el almacén verdadero no soportaba.
        #
        # Por MATERIAL, no por etapa completa: una etapa "no raíz" (que recibe el
        # semiterminado de otra) puede seguir necesitando avíos propios comprados
        # directo (ej. botones que se cosen hasta Confección) -- esos SIEMPRE viven en
        # materia prima, aunque el semiterminado de la etapa anterior viva en trabajo
        # en proceso. Ver _stage_material_warehouses.
        warehouse = wip if r.rm_item_code in semi_terminados else mp
        warehouse = warehouse or mp or wip
        disponible = flt(frappe.db.get_value(
            "Bin", {"item_code": r.rm_item_code, "warehouse": warehouse}, "actual_qty"
        )) if warehouse else 0.0
        soportado = (disponible / consumo_por_unidad) if consumo_por_unidad > 0 else None
        materiales.append({
            "item_code": r.rm_item_code,
            "item_name": frappe.db.get_value("Item", r.rm_item_code, "item_name"),
            "warehouse": warehouse, "requerido_total": flt(r.required_qty),
            "disponible": disponible, "unidades_soportadas": soportado,
        })
        if soportado is not None:
            limite = soportado if limite is None else min(limite, soportado)

    sugerido = saldo_pendiente if limite is None else min(saldo_pendiente, limite)
    sugerido = max(0, math.floor(sugerido + 1e-6))
    return {
        "saldo_pendiente": saldo_pendiente, "sugerido": sugerido,
        "limitado_por_stock": sugerido < saldo_pendiente, "materiales": materiales,
    }


@frappe.whitelist()
def sub_qty_disponible(po: str, producto: str = None) -> dict:
    """Ver _sub_qty_disponible_info -- expuesta tal cual por API para la sugerencia
    de cantidad que muestra el formulario de "Nuevo lote". ``producto`` restringe la
    sugerencia a ese producto terminado (OC compartida entre varios productos)."""
    return _sub_qty_disponible_info(po, producto=producto)


def _prendas_de_encargo(items, fgset, por_prenda_fg):
    """PRENDAS de un encargo, no piezas: el corte de las 6 piezas de 7,505 camisolas
    son 52,535 piezas (los puños van 2) pero 7,505 prendas. Por producto se toma la
    pieza que más prendas cubre (qty / piezas por prenda) y se suman los productos."""
    por_producto = {}
    for it in items:
        if it["item_code"] not in fgset:
            continue
        producto = it["item_code"].split(" · ")[0]
        prendas = flt(it["qty"]) / (flt(por_prenda_fg.get(it["item_code"])) or 1.0)
        por_producto[producto] = max(por_producto.get(producto, 0.0), prendas)
    return round(sum(por_producto.values()))


def _piezas_por_prenda_de_po(po_doc):
    """``{fg_item: piezas que lleva UNA prenda}`` leído de la propia orden de compra.

    La OC de maquila guarda en cada renglón la cantidad de piezas (`fg_item_qty`) y
    las prendas que representan (`prendas`, patch v0_2_41); su cociente es cuántas
    de esa pieza lleva una prenda -- 2 para los puños, 1 para todo lo demás. Se lee
    del documento y no del costeo a propósito: la OC es lo que de verdad se
    comprometió con el taller, aunque el costeo haya cambiado después.

    Una OC sin `prendas` (compra normal, o un costeo sin piezas declaradas) devuelve
    el mapa vacío y todo queda en 1 -- el comportamiento de siempre.

    Una pieza con VARIOS servicios en la misma tarjeta (corte y fusionado del
    cuello) viene en varios renglones, cada uno con una PORCIÓN de las piezas y las
    mismas `prendas` (ver _build_stage_subcontracting_rows): se SUMAN las porciones.
    Con el máximo daba 0.5 cuellos por prenda.
    """
    piezas_de, prendas_de = {}, {}
    for it in po_doc.get("items") or []:
        fg = it.get("fg_item")
        prendas = flt(it.get("prendas"))
        piezas = flt(it.get("fg_item_qty"))
        if not fg or prendas <= 0 or piezas <= 0:
            continue
        piezas_de[fg] = piezas_de.get(fg, 0.0) + piezas
        prendas_de[fg] = max(prendas_de.get(fg, 0.0), prendas)
    return {fg: piezas_de[fg] / prendas_de[fg] for fg in piezas_de}


def _repartir_qty_en_filas(filas, q):
    """Reparte ``q`` piezas entre ``filas`` que comparten item_code (la misma pieza
    dividida entre varios servicios del mismo proveedor, ver
    _resolve_production_operations). ERPNext recalcula service_items.qty =
    items.qty x conversion_factor al validar, así que cada servicio termina
    facturando el lote completo. Con una sola fila (el caso normal) queda
    ``it.qty = min(q, disponible)``.

    Cada fila ya viene con ``it.qty`` = su CUPO restante (fg_item_qty menos lo ya
    subcontratado en esa fila -- lo pone populate_items_table nativo). El reparto
    respeta ese cupo fila por fila (para que en lotes sucesivos de un total que no
    divide exacto -- ej. 1000/3 en 3 tandas -- ninguna fila rebase su fg_item_qty), y
    garantiza que la SUMA sea exactamente ``min(q, cupo total)``: si al repartir en
    partes iguales una fila topa con su cupo, el faltante se redistribuye a las filas
    que aún tengan espacio -- así el lote no pierde ni gana piezas por arrastre de
    redondeo. Si ``q`` es entero (las prendas no se maquilan "a medias") el reparto es
    entero -> la explosión de materia prima del BOM también cuadra exacta."""
    prec = frappe.get_precision("Subcontracting Order Item", "qty") or 3
    cupos = [flt(it.qty) for it in filas]
    total = min(flt(q), sum(cupos))
    k = len(filas)
    entero = abs(total - round(total)) < 1e-9
    base = float(int(round(total)) // k) if entero else flt(total / k, prec)

    asign = [0.0] * k
    restante = total
    for i in range(k):
        asign[i] = min(base, cupos[i])
        restante -= asign[i]
    for i in range(k):
        if restante <= 1e-9:
            break
        add = min(cupos[i] - asign[i], restante)
        asign[i] = flt(asign[i] + add, prec)
        restante -= add
    for it, a in zip(filas, asign):
        it.qty = flt(a, prec)


def _precios_de_la_oc(sco):
    """Cada servicio del encargo con EXACTAMENTE el precio de su renglón de la OC.

    ERPNext rellena con el precio estándar del servicio cualquier renglón que venga en
    $0 (fetch_from en Subcontracting Order Service Item.rate, apagado en el patch
    v0_2_46). El modelo por pieza deja en $0 a propósito las piezas que no cargan el
    precio --el servicio se cobra completo en la pieza portadora--, así que ese relleno
    inflaba la valuación de la maquila (fusionado de los puños a $3: $9,162 de más en
    la chamarra). Esto lo deja como dice la OC aunque el relleno se reactive."""
    po_rates = {}
    for si in sco.get("service_items") or []:
        poi = si.get("purchase_order_item")
        if poi and poi not in po_rates:
            po_rates[poi] = flt(frappe.db.get_value("Purchase Order Item", poi, "rate"))
        if poi:
            si.rate = po_rates[poi]
            si.amount = flt(si.qty) * si.rate


@frappe.whitelist()
def sub_crear_sco(po: str, qty: float = None, schedule_date: str = None, lote_ref: str = None,
                  validar_stock: bool = True, cantidades=None, fg_items=None) -> dict:
    """Crea una Subcontracting Order (borrador) a partir de la OC validada.

    Sin `qty` ni `cantidades`, mapea todo el saldo pendiente por subcontratar de la OC
    (comportamiento nativo). Con `qty`/`schedule_date`, crea un LOTE parcial con esa
    cantidad y fecha de entrega — se puede llamar varias veces mientras quede saldo,
    para escalonar la producción en tandas (ERPNext ya soporta varias SCO parciales
    contra una misma OC). Si la OC ya está completamente subcontratada, lanza error.

    `cantidades` = ``{producto: qty}``: para OC de un proveedor que maquila para VARIOS
    productos del costeo (líneas de servicio de cada uno en la misma OC). La SCO se
    recorta a solo las líneas de esos productos y la cantidad de cada uno se reparte
    entre sus propios servicios. Un producto sin saldo pendiente se omite en silencio
    (así, en el 2º lote de un producto que ya terminó, ese producto simplemente no
    aparece -- no arrastra un pendiente inexistente). Cuando se pasa `cantidades`, se
    ignora `qty`.

    `fg_items` (lista de sub-ensamblajes), si se pasa junto con `cantidades`, recorta
    ADEMÁS a solo esas piezas -- es una PARADA: un paso del flujo en un taller (ver
    _lote_paradas). Un taller que hace corte al inicio y un acabado al final tiene 2
    paradas contra la MISMA OC, cada una su propia SCO.

    `lote_ref` correlaciona esta SCO con las de OTRAS paradas (otras OC, u otra parada
    del mismo taller) que pertenecen al mismo lote de producción -- ver
    get_lotes_produccion."""
    requiere_vista("talleres")
    from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order

    if isinstance(cantidades, str):
        cantidades = frappe.parse_json(cantidades) if cantidades else None
    if isinstance(fg_items, str):
        fg_items = frappe.parse_json(fg_items) if fg_items else None
    fg_items = set(fg_items) if fg_items else None

    # Siempre en piezas enteras -- una prenda no se subcontrata "a medias", y sin
    # esto una sugerencia o captura con decimales (p. ej. arrastrado de otro cálculo)
    # se colaba tal cual a la SCO.
    if qty:
        qty = round(flt(qty))

    if frappe.db.get_value("Purchase Order", po, "docstatus") != 1:
        frappe.throw(_("Valida la orden de compra primero."))

    po_doc = frappe.get_doc("Purchase Order", po)
    pts = _productos_terminados_de_costeo(po_doc.get("costeo"))

    # ------------------------------------------------------------------ #
    # Modo multi-producto: cantidades = {producto: qty}
    # ------------------------------------------------------------------ #
    if cantidades is not None:
        cantidades = {p: round(flt(q)) for p, q in cantidades.items() if flt(q) > 0}
        if not cantidades:
            frappe.throw(_("Indica la cantidad de al menos un producto para el lote."))

        if fg_items:
            # Saldo de la PARADA: por producto, el mínimo pendiente entre SUS piezas
            # de esta parada (no entre todas las del taller). En PRENDAS, que es la
            # unidad de `cantidades`: el saldo de los puños son piezas y hay 2 por
            # prenda, así que 14,988 puños pendientes son 7,494 prendas.
            saldo_fg = _po_saldo_por_fg(po_doc)
            por_prenda_saldo = _piezas_por_prenda_de_po(po_doc)
            saldos = {}
            for fg in fg_items:
                pr = _producto_de_fg(fg, pts)
                if pr is None:
                    continue
                s = flt(saldo_fg.get(fg, 0)) / (por_prenda_saldo.get(fg) or 1.0)
                saldos[pr] = s if pr not in saldos else min(saldos[pr], s)
        else:
            saldos = _po_saldo_por_producto(po_doc)
        # Productos que ya no tienen pendiente en esta OC: se omiten sin error (2º
        # lote de un producto que ya terminó -- ver docstring).
        cantidades = {p: q for p, q in cantidades.items() if flt(saldos.get(p, 0)) > 0.001}
        if not cantidades:
            frappe.throw(_("Los productos indicados ya están completamente subcontratados en esta OC."))

        excesos = [
            _("{0}: pediste {1}, pendiente {2}").format(p, q, round(flt(saldos.get(p, 0)), 3))
            for p, q in cantidades.items()
            if flt(q) > flt(saldos.get(p, 0)) + 0.001
        ]
        if excesos:
            frappe.throw(_(
                "La cantidad de algún producto excede su saldo pendiente de subcontratar -- {0}."
            ).format("; ".join(excesos)))

        if validar_stock:
            for p, q in cantidades.items():
                info = _sub_qty_disponible_info(po, producto=p)
                if flt(q) > info["sugerido"] + 0.001:
                    frappe.throw(_(
                        "No hay materia prima suficiente en stock para {0} unidades de {1} -- "
                        "ahora mismo alcanza para {2}."
                    ).format(q, p, info["sugerido"]))

        sco = make_subcontracting_order(po)
        sco = frappe.get_doc(sco) if isinstance(sco, dict) else sco

        def _incluir(fg):
            return _producto_de_fg(fg, pts) in cantidades and (fg_items is None or fg in fg_items)

        # Recorte a solo las líneas de los productos pedidos (y, si es una parada,
        # solo esas piezas del taller).
        sco.set("items", [it for it in (sco.get("items") or []) if _incluir(it.item_code)])
        sco.set("service_items", [si for si in (sco.get("service_items") or []) if _incluir(si.get("fg_item"))])
        if not sco.get("items"):
            frappe.throw(_("La OC no tiene líneas de maquila para lo indicado en este lote."))
        # Reparto por (producto, pieza): la cantidad de cada producto se divide entre
        # sus servicios para producir 1 pieza, no k (ver _repartir_qty_en_filas).
        #
        # `cantidades` viene en PRENDAS -- es lo que la persona captura en todo el
        # flujo de lotes. Cada pieza se escala por las que lleva una prenda: los
        # puños van 2, así que 7,494 prendas son 14,988 puños. Sin esto una entrega
        # de la parada de corte encargaba la mitad de los puños.
        por_prenda = _piezas_por_prenda_de_po(po_doc)
        grupos = {}
        for it in sco.get("items") or []:
            prod = _producto_de_fg(it.item_code, pts)
            grupos.setdefault((prod, it.item_code), []).append(it)
        for (prod, _ic), filas in grupos.items():
            _repartir_qty_en_filas(filas, cantidades[prod] * por_prenda.get(_ic, 1.0))

        if schedule_date:
            sco.schedule_date = schedule_date
            for it in sco.get("items") or []:
                it.schedule_date = schedule_date
        if lote_ref and sco.meta.get_field("lote_ref"):
            sco.lote_ref = lote_ref
        _precios_de_la_oc(sco)
        sco.flags.ignore_permissions = True
        sco.flags.ignore_mandatory = True
        sco.insert()
        return {"ok": True, "sco": sco.name, "cantidades": cantidades,
                "fg_items": sorted(fg_items) if fg_items else None}

    # ------------------------------------------------------------------ #
    # Modo clásico: qty único (OC de un solo producto) -- comportamiento previo
    # ------------------------------------------------------------------ #
    existing_scos = frappe.get_all(
        "Subcontracting Order", filters={"purchase_order": po, "docstatus": ["<", 2]}, pluck="name"
    )
    if not qty and existing_scos:
        # Ya hay al menos una SCO (borrador o validada): a partir de la segunda SIEMPRE hay
        # que indicar cantidad -- si no, ERPNext podría mapear otra vez el saldo completo
        # porque subcontracted_quantity solo se actualiza al VALIDAR, no con drafts.
        frappe.throw(_("Ya existe una orden de subcontratación para esta OC. Indica la cantidad del nuevo lote."))

    # Saldo pendiente REAL de la OC completa -- si agrupa varias etapas del mismo
    # proveedor (ver _create_subcontracting_pos_from_stages), un lote combinado no
    # puede prometer más piezas que el renglón más corto (ver
    # _po_subcontratacion_lineas / sub_get_flujo, mismo criterio ahí). Con una sola
    # línea (el caso de siempre) esto da exactamente lo mismo que antes.
    lineas = _po_subcontratacion_lineas(po_doc)
    saldo_pendiente = min((l["qty_pendiente"] for l in lineas), default=0)
    # Cantidad que de verdad se va a mapear: la indicada, o -- si no se indicó -- todo
    # el saldo pendiente (comportamiento nativo de ERPNext sin `qty`). OJO: `qty=0` NO
    # cuenta como "indicada" (es lo que llega cuando un lote nace del lado de materia
    # prima y todavía no tiene ninguna SCO de ninguna etapa -- lote.qty vale 0 hasta
    # que se crea la primera) -- si se dejara pasar de largo aquí, se mapearía el
    # saldo COMPLETO sin ningún chequeo de stock, que es justo el bug que se repitió.
    qty_efectiva = flt(qty) if qty else saldo_pendiente

    if qty and flt(qty) > saldo_pendiente + 0.001:
        frappe.throw(_(
            "La cantidad del lote ({0}) excede el saldo pendiente de subcontratar ({1})."
        ).format(qty, saldo_pendiente))
    if saldo_pendiente <= 0.001:
        frappe.throw(_("Esta orden de compra ya está completamente subcontratada."))

    # No dejar pedir (ni mapear por default) más de lo que la materia prima EN STOCK
    # ahora mismo soporta -- si no, la SCO se crea "completa" y hasta la transferencia
    # (mucho después) se descubre que faltaba material.
    #
    # `validar_stock=False` lo salta a propósito para abrir un lote COMPLETO de golpe
    # (ver lote_abrir): ahí las etapas 2+ todavía no pueden tener su insumo -- lo
    # produce la etapa anterior, que ni siquiera ha empezado -- así que exigir stock
    # al comprometerse con el taller es pedir algo imposible. Una SCO es el encargo
    # ("te pido esto"), no el movimiento de material; quien sí debe exigir existencias
    # es la TRANSFERENCIA, y ahí el candado lo pone ERPNext solo (stock negativo) al
    # validar el Stock Entry. De paso se ahorra el cálculo, que es caro: crea y borra
    # una SCO borrador en cada llamada.
    info = _sub_qty_disponible_info(po) if validar_stock else None
    if info and qty_efectiva > info["sugerido"] + 0.001:
        faltantes = [
            m for m in info["materiales"]
            if m["unidades_soportadas"] is not None and m["unidades_soportadas"] + 0.001 < qty_efectiva
        ]
        detalle = "; ".join(
            _("{0}: hay {1}, alcanza para {2}").format(
                m["item_name"] or m["item_code"], m["disponible"], math.floor(m["unidades_soportadas"])
            ) for m in faltantes
        )
        frappe.throw(_(
            "No hay materia prima suficiente en stock para {0} unidades -- ahora mismo alcanza para {1}. {2}"
        ).format(qty_efectiva, info["sugerido"], detalle))

    sco = make_subcontracting_order(po)
    if qty:
        # Las filas que comparten item_code (el FG producido) son una sola pieza
        # repartida entre varios servicios del mismo proveedor -- el qty del lote se
        # reparte entre ellas para que produzcan UNA pieza, no k.
        grupos_fg = {}
        for it in sco.get("items") or []:
            grupos_fg.setdefault(it.item_code, []).append(it)
        for filas in grupos_fg.values():
            _repartir_qty_en_filas(filas, qty)
    if schedule_date:
        sco.schedule_date = schedule_date
        for it in sco.get("items") or []:
            it.schedule_date = schedule_date
    if lote_ref and sco.meta.get_field("lote_ref"):
        sco.lote_ref = lote_ref
    _precios_de_la_oc(sco)

    sco.flags.ignore_permissions = True
    sco.flags.ignore_mandatory = True
    sco.insert()
    # 'supplied_items' (la materia prima requerida, proporcional al qty de la prenda por
    # explosión de BOM) queda fraccionaria (p. ej. 182.6 metros) -- ERPNext la recalcula
    # desde el BOM en CADA validate()/save() (create_raw_materials_supplied, nativo de
    # SubcontractingController), así que redondearla aquí mismo no serviría de nada (se
    # pisa sola al guardar). El redondeo hacia arriba se hace en su lugar vía el hook
    # redondear_materia_prima_sco (ver hooks.py doc_events -- corre DESPUÉS del
    # validate() nativo, en cada guardado, incluido el insert() de aquí arriba).
    return {"ok": True, "sco": sco.name}


def _redondear_arriba_por_material(filas, key, leer, escribir, paso=None):
    """Redondea hacia arriba el TOTAL de cada material, no cada renglón suelto.

    Lo que físicamente se le entrega al taller es un montón por material -- 29 metros
    de gabardina--, no un corte por cada pieza que los va a usar. Con el modelo por
    pieza un mismo material aparece en varios renglones (uno por frente, espalda,
    manga...), y redondear cada uno inflaba el total: el corte de 20 prendas pedía
    6 renglones de 4.143 m que, redondeados uno por uno, daban 34 m en vez de 29.
    Ese 17% de más se queda varado en el almacén del taller (ver la nota de
    sobrantes). Redondeando el total queda en 29 m exactos.

    ``paso(material)`` = de cuánto en cuánto se redondea (1 por omisión). Con un
    paquete que no se divide es su factor: 4,259 m de cinta en Rollo de 100 m
    quedan en 4,300 (ver _paso_paquete).

    El sobrante del redondeo se carga al renglón más grande, para que ninguno quede
    por DEBAJO de lo que su BOM pide. Con un solo renglón por material --el caso de
    siempre, un costeo sin piezas declaradas-- esto hace exactamente lo mismo que
    antes: ceil de ese renglón.
    """
    grupos = {}
    for f in filas:
        grupos.setdefault(key(f), []).append(f)

    cambio = False
    for _mat, rows in grupos.items():
        exacto = sum(flt(leer(r)) for r in rows)
        # Cada renglón ya viene guardado a la precisión del campo (3 decimales), así
        # que la suma arrastra hasta medio dígito de ruido por renglón: 1.45 m x 20
        # prendas repartido en 6 piezas da 29.001 en vez de 29, y sin tolerancia el
        # techo lo subía a 30 -- un metro regalado por puro redondeo de captura.
        tol = len(rows) * 0.5 * (10 ** -3)
        step = flt(paso(_mat)) if paso else 1.0
        step = step if step > 1 else 1.0
        objetivo = math.ceil(round((exacto - tol) / step, 4)) * step
        sobra = objetivo - exacto
        if abs(sobra) < 1e-9:
            continue
        mayor = max(rows, key=lambda r: flt(leer(r)))
        for r in rows:
            nuevo = flt(leer(r)) + (sobra if r is mayor else 0.0)
            if abs(nuevo - flt(leer(r))) > 1e-9:
                escribir(r, round(nuevo, 6))
                cambio = True
    return cambio


def redondear_materia_prima_sco(doc, method=None):
    """Hook 'validate' de Subcontracting Order (ver hooks.py, doc_events) -- la materia
    prima requerida por ítem (supplied_items) sale fraccionaria de la explosión nativa
    de BOM; se redondea hacia arriba POR MATERIAL (ver
    _redondear_arriba_por_material), igual que la transferencia
    (sub_transferir_material/_redondear_qty_arriba). Las dos tienen que redondear con
    el mismo criterio: si la transferencia pidiera más de lo que la propia SCO cree
    que se necesita, ERPNext lo bloquea nativamente con "no puede transferirse más
    que X contra Subcontracting Order Y"."""
    _redondear_arriba_por_material(
        doc.get("supplied_items") or [],
        key=lambda r: r.rm_item_code,
        leer=lambda r: r.required_qty,
        escribir=lambda r, v: setattr(r, "required_qty", v),
        paso=_paso_paquete(_costeo_de_sco(doc)),
    )


def _costeo_de_sco(sco_doc):
    po = sco_doc.get("purchase_order")
    return frappe.db.get_value("Purchase Order", po, "costeo") if po else None


def _paso_paquete(costeo):
    """``paso(material)`` para _redondear_arriba_por_material: el factor de su UDM de
    compra cuando esa UDM no se divide (Rollo de 100 m -> 100), si no 1. Mismo
    criterio que el envío (_redondear_a_paquete_envio): el encargo tiene que admitir
    lo que el envío manda, o ERPNext lo bloquea al validar ("no puede transferirse
    más que X contra Subcontracting Order")."""
    cache = {}

    def paso(code):
        _uom, factor, entero = _uom_envio(code, costeo, cache)
        return flt(factor) if entero else 1.0
    return paso


def _requerido_sco_a_paquetes(sco):
    """Encargo YA validado (el hook de arriba no vuelve a correr): sube su requerido a
    paquetes completos, igual que si se hubiera creado con esta regla. Solo sube,
    nunca baja; el consumo del taller no cambia (se concilia contra el BOM) y el pico
    queda como sobrante del taller (_descontar_lo_que_ya_tiene_el_taller)."""
    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus != 1:
        return
    antes = {r.name: flt(r.required_qty) for r in doc.supplied_items}
    redondear_materia_prima_sco(doc)
    for r in doc.supplied_items:
        if flt(r.required_qty) > antes[r.name] + 1e-9:
            frappe.db.set_value("Subcontracting Order Supplied Item", r.name, "required_qty",
                                r.required_qty, update_modified=False)


def _cuenta_diferencia_envio(se):
    """El envío al taller es un traspaso entre almacenes: la cuenta de diferencia no
    genera asiento, pero ERPNext toma la de gasto del artículo (Costo sobre ventas en
    avíos) y avisa en naranja en cada renglón. Se usa la de ajuste de existencias,
    la misma que ya traen las piezas."""
    cuenta = frappe.get_cached_value("Company", se.company, "stock_adjustment_account")
    if cuenta:
        for it in se.items:
            it.expense_account = cuenta


def ajustar_consumo_a_existencia_taller(doc, method=None):
    """Hook 'validate' de Subcontracting Receipt (ver hooks.py): si lo que el recibo
    va a consumir de un material excede lo que hay en el almacén del taller SOLO por
    el redondeo a 3 decimales de cada renglón, se recorta ese excedente.

    Con el modelo por pieza el BOM reparte la tela de una prenda entre sus piezas
    (1.45 m / 7 = 0.207142857 m) y ERPNext calcula el consumo de cada renglón por
    separado, guardándolo a 3 decimales: 20 prendas dan 4.143 m por pieza en vez de
    4.142857. Sumando renglones el recibo pide ~1 mm más de lo que se compró y se
    envió, y ERPNext lo rechaza por existencia negativa en el taller -- aunque el
    taller tiene exactamente la tela que necesita.

    Solo actúa dentro de esa holgura (medio dígito por renglón); un faltante real
    sigue dando error. El excedente se quita del renglón más grande. Con consumo
    por BOM, ERPNext compara el requerido de cada renglón contra el TOTAL consumido
    del material, así que el recorte no rompe esa validación."""
    # docstatus ya vale 1 en el validate de la validación (submit) -- es justo
    # cuando más importa; solo se excluye la cancelación.
    if doc.get("is_return") or doc.docstatus == 2 or not doc.get("supplier_warehouse"):
        return
    filas_por_mat = {}
    for r in doc.get("supplied_items") or []:
        if flt(r.consumed_qty) > 0:
            filas_por_mat.setdefault(r.rm_item_code, []).append(r)
    if not filas_por_mat:
        return
    prec = frappe.get_precision("Subcontracting Receipt Supplied Item", "consumed_qty") or 3
    cambio = False
    for mat, filas in filas_por_mat.items():
        consume = sum(flt(r.consumed_qty) for r in filas)
        hay = flt(frappe.db.get_value(
            "Bin", {"item_code": mat, "warehouse": doc.supplier_warehouse}, "actual_qty") or 0)
        hueco = consume - hay
        if hueco <= 1e-9 or hueco > len(filas) * 0.5 * (10 ** -prec) + 1e-9:
            continue
        mayor = max(filas, key=lambda r: flt(r.consumed_qty))
        mayor.consumed_qty = flt(flt(mayor.consumed_qty) - hueco, prec)
        cambio = True
    if cambio:
        doc.calculate_items_qty_and_amount()


def _default_landed_cost_account(company):
    """Cuenta por defecto para costos que se CAPITALIZAN al valor del inventario
    (fletes/maniobras de entrada, costos adicionales en SCO/transferencia/recibo de
    subcontratación) -- el tipo de cuenta 'Expenses Included In Valuation' es el que
    ERPNext espera para esto (no la cuenta de gasto genérica de la compañía, que en este
    caso es Costo de Ventas y mezclaría el flete con el COGS del período)."""
    return (
        frappe.get_cached_value("Company", company, "expenses_included_in_valuation")
        or frappe.get_cached_value("Company", company, "default_expense_account")
    )


def _landed_cost_row(company, description, amount, expense_account=None, proveedor_flete=None, incluye_iva=0):
    """Arma una fila de 'Landed Cost Taxes and Charges' (additional_costs de SCO/Stock
    Entry/Subcontracting Receipt) con account_currency/base_amount ya resueltos -- en el
    escritorio de ERPNext esos dos campos los llena JS al capturar la fila; como aquí se
    guarda por API sin pasar por ese JS, hay que fijarlos a mano o el monto se posterga a
    0 en el asiento contable (base_amount queda vacío) y el documento truena al validar
    con 'Debit and Credit not equal'."""
    from costeo_yelke.api.fletes import base_sin_iva

    capturado = flt(amount)
    # Al inventario va la BASE sin IVA: el IVA acreditable no es costo (ver api/fletes.py).
    amount = base_sin_iva(capturado, cint(incluye_iva))
    currency = frappe.get_cached_value("Company", company, "default_currency")
    row = {
        "expense_account": expense_account or _default_landed_cost_account(company),
        "description": description,
        "amount": amount,
        "account_currency": currency,
        "exchange_rate": 1,
        "base_amount": amount,
        # A quién se le paga el flete -- con esto se genera su FACTURA (borrador, con IVA
        # y retención) al validar (ver api/fletes.py). Campo de patch v0_2_44.
        "proveedor_flete": proveedor_flete or None,
    }
    if frappe.db.has_column("Landed Cost Taxes and Charges", "flete_incluye_iva"):
        row["flete_incluye_iva"] = 1 if cint(incluye_iva) else 0
        row["flete_importe_capturado"] = capturado
    return row


@frappe.whitelist()
def sub_guardar_sco(sco: str, campos=None, costos=None) -> dict:
    """Guarda almacenes, dirección/contacto y costos adicionales en la SCO en borrador."""
    requiere_vista("talleres")
    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus != 0:
        frappe.throw(_("La orden de subcontratación ya está validada."))

    if campos:
        c = json.loads(campos) if isinstance(campos, str) else campos
        for f in ("supplier_warehouse", "set_warehouse", "supplier_address", "contact_person",
                  "shipping_address", "distribute_additional_costs_based_on"):
            if f in c and doc.meta.get_field(f):
                doc.set(f, c.get(f) or None)
        # `set_warehouse` es solo el default para el selector -- el almacén que de verdad
        # usa ERPNext para recibir cada línea es Item.warehouse (a nivel de renglón), que
        # el cliente Desk propaga automáticamente al cambiar el header pero que aquí, al
        # guardar por API, se queda con lo que trajera `make_subcontracting_order` (a
        # veces un almacén viejo/no relacionado) si no lo igualamos a mano.
        if "set_warehouse" in c and c.get("set_warehouse"):
            for it in doc.items:
                it.warehouse = c["set_warehouse"]

    if costos is not None:
        rows = json.loads(costos) if isinstance(costos, str) else costos
        doc.set("additional_costs", [])
        for r in rows:
            amount = flt(r.get("amount"))
            if not (r.get("description") and amount):
                continue
            doc.append("additional_costs", _landed_cost_row(doc.company, r.get("description"), amount, r.get("expense_account"), r.get("proveedor_flete"), r.get("flete_incluye_iva")))

    doc.flags.ignore_permissions = True
    doc.save()
    return {"ok": True}


@frappe.whitelist()
def sub_validar_sco(sco: str) -> dict:
    """Valida (submit) la orden de subcontratación."""
    requiere_vista("talleres")
    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus == 0:
        doc.flags.ignore_permissions = True
        doc.submit()
    return {"ok": True}


def _etapas_rows_for_po(po: str):
    """Operaciones que corresponden a esta OC de subcontratación -- inversa de
    _create_subcontracting_pos_from_stages: usa los mismos fg_item (ver
    _fg_items_de_operacion: un fg_item por pieza cuando el producto declara piezas)
    con los que se etiquetó cada línea de servicio. Una OC agrupa TODAS las etapas
    del mismo proveedor y varios servicios pueden compartir un fg_item, así que
    regresa una entrada por fg_item ÚNICO de la OC:
    [{"op": op, "is_root": bool, "fg_item": str}, ...]. is_root=True si la operación
    NO recibe de ninguna otra (consume materia prima directa)."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _fg_items_de_operacion,
        _resolve_production_operations,
    )

    costeo = frappe.db.get_value("Purchase Order", po, "costeo")
    if not costeo:
        return []
    fg_items = frappe.get_all("Purchase Order Item", filters={"parent": po}, pluck="fg_item")
    fg_items = [f for f in dict.fromkeys(fg_items) if f]
    if not fg_items:
        return []
    doc = frappe.get_doc("Costeo", costeo)
    etapas_por_producto = {}
    for row in doc.tabla_etapas_costeo:
        etapas_por_producto.setdefault(row.producto_terminado, []).append(row)

    op_por_fg = {}
    for producto, etapas in etapas_por_producto.items():
        ops_prod = _resolve_production_operations(etapas, producto)
        ps_prod = _piece_states_de(doc, producto, ops_prod)
        for op in ops_prod:
            # Mismas claves con las que se etiquetaron los renglones de la OC: una
            # por pieza -- ver _fg_items_de_operacion.
            for fg in _fg_items_de_operacion(op, ps_prod):
                if fg and fg not in op_por_fg:
                    op_por_fg[fg] = {"op": op, "is_root": not op.upstream_keys, "fg_item": fg}

    return [op_por_fg[f] for f in fg_items if f in op_por_fg]


def _stage_material_warehouses(po: str):
    """Devuelve (mp, wip, semi_terminados) para las etapas de esta OC de
    subcontratación -- puede ser más de una (ver _etapas_rows_for_po: una OC agrupa
    todas las etapas del mismo proveedor). 'semi_terminados' es la UNIÓN, sobre
    TODOS los productos representados en la OC, de los item codes que son la SALIDA
    de alguna etapa de su propio producto (subensamblaje o producto terminado) --
    son los únicos materiales que de verdad llegan vía SCO/Recibo de una etapa
    anterior y por lo tanto viven en 'wip'. Cualquier OTRO material del BOM de la
    etapa (telas, hilos, botones…) es materia prima genuina comprada directo y vive
    en 'mp', SIN IMPORTAR si la etapa en sí es raíz o no -- una etapa "no raíz" (que
    recibe el semiterminado de otra) puede perfectamente seguir necesitando avíos
    propios (ej. botones que se cosen hasta la etapa de Confección, no antes)."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    costeo = frappe.db.get_value("Purchase Order", po, "costeo")
    if not costeo:
        return None, None, set()
    mp, wip = frappe.db.get_value("Costeo", costeo, ["almacen_materias_primas", "almacen_trabajo_en_proceso"]) or (None, None)
    etapas_info = _etapas_rows_for_po(po)
    semi_terminados = set()
    if etapas_info:
        productos = {info["op"].producto_terminado for info in etapas_info}
        doc = frappe.get_doc("Costeo", costeo)
        for producto in productos:
            # Con piezas declaradas los artículos internos son los ESTADOS DE PIEZA
            # y los kit, no un output_item por operación -- _items_intermedios
            # devuelve exactamente eso (y el output_item de siempre cuando no hay
            # piezas). El producto terminado también vive en WIP hasta que se
            # entrega, así que entra en la lista.
            semi_terminados |= set(_items_intermedios(_piece_states_de(doc, producto)))
            semi_terminados.add(producto)
    return mp, wip, semi_terminados


def _stage_source_warehouse_for_po(po: str):
    """Almacén de origen recomendado (UN solo valor, para el botón 'usar recomendado
    por etapa' -- la transferencia real ya se prellena por material, ver
    _aplicar_almacenes_origen_por_material) según la etapa: las etapas RAÍZ (sin
    'recibe_de' -- consumen materia prima directa; puede haber MÁS DE UNA en
    paralelo, p. ej. "Bordado de Mangas" + "Confección de Cuello" que luego
    convergen en "Confección") usan el almacén de materia prima; las que
    dependen del semi-terminado de otra etapa usan el de trabajo en proceso. Antes
    esto se decidía por "¿es la OC de subcontratación creada primero?", que sólo es
    correcto en cadenas lineales -- con ramas en paralelo, la segunda raíz caía mal
    clasificada como "depende de otra etapa" sólo por haberse creado después.

    Una OC puede agrupar varias etapas del mismo proveedor (ver
    _etapas_rows_for_po) que no necesariamente son todas raíz o todas no-raíz --
    aquí solo se decide el default del botón/cabecera (por mayoría); el detalle
    correcto por renglón lo sigue poniendo _aplicar_almacenes_origen_por_material."""
    if not po:
        return None
    costeo = frappe.db.get_value("Purchase Order", po, "costeo")
    if not costeo:
        return None
    mp, wip = frappe.db.get_value("Costeo", costeo, ["almacen_materias_primas", "almacen_trabajo_en_proceso"]) or (None, None)
    etapas_info = _etapas_rows_for_po(po)
    if etapas_info:
        raices = sum(1 for info in etapas_info if info["is_root"])
        es_mayoria_raiz = raices * 2 >= len(etapas_info)
        return (mp if es_mayoria_raiz else wip) or mp or wip
    # No se pudo resolver la etapa (dato viejo/incompleto) -- cae al criterio anterior.
    sub_pos = frappe.get_all(
        "Purchase Order",
        filters={"costeo": costeo, "is_subcontracted": 1},
        order_by="creation asc",
        pluck="name",
    )
    is_first = bool(sub_pos) and sub_pos[0] == po
    return (mp if is_first else wip) or mp or wip


def _stage_source_warehouse(sco_name: str):
    po = frappe.db.get_value("Subcontracting Order", sco_name, "purchase_order")
    return _stage_source_warehouse_for_po(po)


def _aplicar_almacenes_origen_por_material(se, po):
    """Fija el almacén de origen POR RENGLÓN del Stock Entry -- una etapa puede necesitar
    a la vez semiterminado (de trabajo en proceso) Y avíos propios (de materia prima),
    así que cada línea del Stock Entry se manda a buscar a su almacén correcto (ver
    _stage_material_warehouses), en vez de forzar un único almacén para todo el
    documento. La cabecera (from_warehouse, solo un valor visual/default) se deja en
    el almacén que use la MAYORÍA de las líneas."""
    mp, wip, semi_terminados = _stage_material_warehouses(po)
    if not mp and not wip:
        return
    conteo = {"mp": 0, "wip": 0}
    for it in se.items:
        wh = wip if it.item_code in semi_terminados else mp
        wh = wh or mp or wip
        it.s_warehouse = wh
        conteo["wip" if wh == wip else "mp"] += 1
    se.from_warehouse = wip if conteo["wip"] > conteo["mp"] else mp


def _redondear_qty_arriba(se, save=True):
    """Redondea hacia arriba (nunca hacia abajo) la transferencia al taller -- la
    materia prima llega fraccionaria por la explosión de BOM (p. ej. 182.6 metros) y
    en el taller no se mide/transfiere así; de quedarse corto el taller no tendría
    material suficiente para la cantidad completa del lote.

    El redondeo es por MATERIAL y no por renglón (ver
    _redondear_arriba_por_material): lo que se entrega es un montón de gabardina, no
    un corte por cada pieza que la va a usar. Mismo criterio que
    redondear_materia_prima_sco, que es lo que mantiene a la transferencia dentro de
    lo que la SCO dice que se necesita."""
    cambio = _redondear_arriba_por_material(
        se.items,
        key=lambda it: it.item_code,
        leer=lambda it: it.qty,
        escribir=lambda it, v: setattr(it, "qty", v),
    )
    if cambio and save and se.docstatus == 0:
        se.flags.ignore_permissions = True
        se.save()


@frappe.whitelist()
def sub_transferir_material(sco: str) -> dict:
    """Crea el Stock Entry 'Send to Subcontractor' EN BORRADOR (igual que el botón nativo
    'Transferencia → Materiales al proveedor' de ERPNext). No lo valida: el usuario revisa
    almacenes y cantidades y lo valida aparte (así no fuerza stock negativo).
    El almacén de origen se pre-llena según la etapa (materia prima / trabajo en proceso)."""
    requiere_vista("talleres", "envios")
    from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus != 1:
        frappe.throw(_("Valida la orden de subcontratación primero."))

    # Reutiliza un borrador existente si ya se generó uno -- de paso, sanea sus
    # cantidades por si quedó de antes de que esto redondeara hacia arriba (o si el
    # required_qty de la SCO que lo originó todavía traía decimales).
    existing = frappe.db.get_value(
        "Stock Entry",
        {"subcontracting_order": sco, "purpose": "Send to Subcontractor", "docstatus": 0},
        "name",
    )
    _requerido_sco_a_paquetes(sco)
    if existing:
        se_existing = frappe.get_doc("Stock Entry", existing)
        _redondear_qty_arriba(se_existing, save=False)
        _redondear_a_paquete_envio(se_existing)
        _cuenta_diferencia_envio(se_existing)
        ajustado = _ajustar_a_existencia(se_existing, sco)
        from costeo_yelke.api.envio_extra import aplicar_ajustes

        aplicar_ajustes(se_existing, sco)  # mandar de más, lo elegido en el encargo
        se_existing.flags.ignore_permissions = True
        se_existing.save()
        return {"ok": True, "stock_entry": existing, "docstatus": 0,
                "ajustado_a_existencia": ajustado}

    se = make_rm_stock_entry(sco, order_doctype="Subcontracting Order")
    se = frappe.get_doc(se) if isinstance(se, dict) else se
    po = frappe.db.get_value("Subcontracting Order", sco, "purchase_order")
    _aplicar_almacenes_origen_por_material(se, po)
    _redondear_qty_arriba(se, save=False)
    descontado = _descontar_lo_que_ya_tiene_el_taller(se, sco)
    _redondear_a_paquete_envio(se)
    _cuenta_diferencia_envio(se)
    ajustado = _ajustar_a_existencia(se, sco, ya_en_taller=descontado)
    from costeo_yelke.api.envio_extra import aplicar_ajustes

    aplicar_ajustes(se, sco)  # mandar de más, lo elegido en el encargo
    se.flags.ignore_permissions = True
    try:
        se.insert()
    except frappe.ValidationError:
        # Una pieza que nunca ha tenido entradas truena aquí mismo ("Valuation Rate
        # ... is required"); si es por falta de existencia, se dice así.
        _exigir_existencia_envio(se)
        raise
    return {"ok": True, "stock_entry": se.name, "docstatus": se.docstatus,
            "descontado": descontado, "ajustado_a_existencia": ajustado}


def _costeo_de_envio(se):
    sco = se.get("subcontracting_order")
    po = frappe.db.get_value("Subcontracting Order", sco, "purchase_order") if sco else None
    return frappe.db.get_value("Purchase Order", po, "costeo") if po else None


def _uom_envio(item_code, costeo=None, _cache=None):
    """``(uom, factor, entero)`` en que se le manda el material al taller: la UDM en que
    se COMPRÓ. Primero la última compra de este costeo (la tela llegó en Rollo de
    100 m, sale en Rollo); si el material sale de existencias sin compra en este
    costeo, la última compra de ese material en cualquier proyecto; solo si nunca se
    ha comprado, la de compra por defecto (_uom_compra_por_defecto). El costeo va en
    la UDM base y no cuenta. ``entero`` = esa UDM no se divide
    (_es_compra_por_paquete). El documento sigue en la UDM base; esto es solo cómo
    se cuenta y se redondea. ``(None, 1.0, False)`` si es la base."""
    if _cache is not None and item_code in _cache:
        return _cache[item_code]
    stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
    compra = None
    tiene_costeo = frappe.db.has_column("Purchase Order", "costeo")
    for filtro, valores in ((("and po.costeo = %s", (costeo,)) if costeo and tiene_costeo else (None, None)),
                            ("", ())):
        if filtro is None:
            continue
        fila = frappe.db.sql(f"""
            select poi.uom, poi.conversion_factor from `tabPurchase Order Item` poi
            join `tabPurchase Order` po on po.name = poi.parent
            where po.docstatus = 1 and ifnull(po.is_subcontracted, 0) = 0
              and poi.item_code = %s {filtro}
            order by po.transaction_date desc, po.creation desc limit 1""",
            (item_code, *valores), as_dict=True)
        if fila:
            compra = fila[0]
            break
    if compra:
        # La última compra fue en la base (Metro): se manda en la base.
        uom, factor = (compra.uom, flt(compra.conversion_factor)) if compra.uom != stock_uom else (None, None)
    else:
        costeo_doc = frappe.get_cached_doc("Costeo", costeo) if costeo else None
        uom, factor = _uom_compra_por_defecto(item_code, costeo_doc=costeo_doc)
    out = (uom, factor, _es_compra_por_paquete(item_code, uom)) if uom and flt(factor) > 0 else (None, 1.0, False)
    if _cache is not None:
        _cache[item_code] = out
    return out


def _redondear_a_paquete_envio(se):
    """Sube el total de cada material a paquetes completos cuando se compró en una UDM
    que no se divide: 3,633 m de gabardina comprada en Rollo de 100 m salen como 37
    rollos (3,700 m) -- el almacén no corta un rollo para mandarlo. Va después de
    descontar lo que el taller ya tiene y antes de _ajustar_a_existencia (si en el
    almacén queda un rollo empezado, se manda lo que hay). El pico se queda con el
    taller como sobrante, igual que el redondeo a metro entero. Mismo reparto que
    _redondear_arriba_por_material: el excedente va al renglón más grande; ERPNext
    concilia el consumo contra el BOM, no contra lo transferido por renglón."""
    costeo = _costeo_de_envio(se)
    cache = {}
    grupos = {}
    for it in se.items:
        grupos.setdefault(it.item_code, []).append(it)
    for code, rows in grupos.items():
        _uom, factor, entero = _uom_envio(code, costeo, cache)
        if not entero or flt(factor) <= 1:
            continue
        total = sum(flt(r.qty) for r in rows)
        objetivo = math.ceil(round(total / factor, 6) - 1e-6) * factor
        sobra = objetivo - total
        if sobra > 1e-9:
            mayor = max(rows, key=lambda r: flt(r.qty))
            mayor.qty = round(flt(mayor.qty) + sobra, 6)


def _necesidad_exacta_sco(sco):
    """``{material: cantidad que pide el BOM}``, SIN el redondeo hacia arriba.

    Es la misma explosión que hace ERPNext para llenar supplied_items, pero antes
    de que redondear_materia_prima_sco la suba a unidades enteras. Sirve de piso
    duro: por debajo de esto el taller sí se queda corto.
    """
    doc = frappe.get_doc("Subcontracting Order", sco)
    out = {}
    for it in doc.items:
        bom = frappe.db.get_value(
            "BOM", {"item": it.item_code, "is_active": 1, "is_default": 1},
            ["name", "quantity"], as_dict=True)
        if not bom:
            return {}  # sin BOM no se puede afirmar nada: mejor no ajustar
        for b in frappe.get_all("BOM Item", filters={"parent": bom.name},
                                fields=["item_code", "stock_qty"]):
            por_unidad = flt(b.stock_qty) / (flt(bom.quantity) or 1.0)
            out[b.item_code] = out.get(b.item_code, 0.0) + por_unidad * flt(it.qty)
    return out


def _ajustar_a_existencia(se, sco=None, ya_en_taller=None):
    """Baja a la existencia real lo que solo se pasa por el redondeo hacia arriba.

    La transferencia se redondea hacia arriba por material (el taller no mide
    4.143 m), pero la compra se hizo por la cantidad exacta. Cuando el redondeo es
    lo ÚNICO que sobrepasa la existencia, pedir la cantidad redondeada bloquea el
    envío por un faltante que no existe: 11,038 pedidos contra 11,037.999 en
    almacén -- un milímetro de tela, con 0.7 m de sobrante real.

    El piso NO es una tolerancia a ojo sino la necesidad exacta del BOM
    (_necesidad_exacta_sco): se recorta sólo si después del recorte el taller
    sigue recibiendo al menos lo que su BOM pide. Un faltante de verdad --no
    recibiste el material, otro proyecto se lo llevó, la etapa anterior no ha
    entregado-- deja la existencia POR DEBAJO de esa necesidad y sigue dando
    error, por chico que sea. Importa para los materiales empacados: 0.9 Mazo de
    botones son cientos de piezas, y no se pueden dejar pasar como "redondeo".

    Si no se puede calcular la necesidad exacta (una pieza sin BOM), no se ajusta
    nada -- antes de adivinar, que falle y lo revise una persona.

    ``ya_en_taller`` = ``{material: cantidad}`` que ya se descontó de esta
    transferencia porque el taller la tiene libre (_descontar_lo_que_ya_tiene_el_taller).
    Esa parte de la necesidad ya está cubierta allá, así que el piso que tiene que
    salir de ESTE almacén es la necesidad exacta MENOS eso. Sin restarlo, con
    encargos por pieza (cada uno redondea a metro entero) el último encargo del
    lote pedía 20.714 m de piso contra 19.857 m en almacén + 0.857 m ya en el
    taller -- material justo, y aun así no se podía enviar.

    Devuelve ``{material: cantidad recortada}`` para poder decirlo en pantalla.
    """
    exacto = _necesidad_exacta_sco(sco or se.get("subcontracting_order")) if (
        sco or se.get("subcontracting_order")) else {}
    if not exacto:
        return {}

    por_grupo = {}
    for it in se.items:
        por_grupo.setdefault((it.item_code, it.s_warehouse), []).append(it)

    ajustes = {}
    for (code, warehouse), filas in por_grupo.items():
        if not warehouse:
            continue
        pide = sum(flt(f.qty) for f in filas)
        hay = flt(frappe.db.get_value(
            "Bin", {"item_code": code, "warehouse": warehouse}, "actual_qty") or 0)
        hueco = pide - hay
        if hueco <= 1e-9:
            continue
        # El recorte solo procede si lo que queda sigue cubriendo el BOM.
        piso = flt(exacto.get(code, 0))
        if not piso:
            continue
        piso = max(0.0, piso - flt((ya_en_taller or {}).get(code, 0)))
        # Holgura = el ruido de guardar cada renglón a 3 decimales (medio dígito por
        # renglón, mismo criterio que _redondear_arriba_por_material): 20 prendas x
        # 0.207142857 m se guarda 4.143 por pieza, y lo ya enviado/consumido arrastra
        # esas fracciones de milímetro. Un faltante real es mucho mayor que esto.
        prec = frappe.get_precision("Stock Entry Detail", "qty") or 3
        if hay < piso - len(filas) * 0.5 * (10 ** -prec) - 1e-9:
            continue
        # Reparte la existencia entre las filas conservando su proporción -- es
        # cuánto consume cada pieza, y ERPNext concilia contra eso.
        #
        # El reparto va a la PRECISIÓN DEL CAMPO (3 decimales), no a 6: ERPNext
        # guarda cada renglón redondeado, y con 12 renglones ese redondeo volvía a
        # subir la suma por encima de la existencia -- seguía faltando el milímetro
        # que se estaba corrigiendo. Se calcula el último renglón como el resto,
        # así la suma GUARDADA da exacta.
        objetivo = flt(hay, prec)
        acum, mayor = 0.0, max(filas, key=lambda f: flt(f.qty))
        for f in filas:
            if f is mayor:
                continue
            v = flt(flt(f.qty) * objetivo / pide, prec)
            f.qty = v
            acum += v
        mayor.qty = flt(objetivo - acum, prec)
        ajustes[code] = round(hueco, 6)
    return ajustes


def _descontar_lo_que_ya_tiene_el_taller(se, sco):
    """Baja de la transferencia el material que el taller YA tiene libre.

    Regla de Yelke (2026-10-01): mientras queden prendas por hacer, el sobrante del
    redondeo se queda con el taller y se usa; solo al final se devuelve. Mandarle
    material que ya tiene lo acumula sin razón -- el corte de 20 prendas le dejó 5 m
    de gabardina, y la siguiente tanda se los volvía a mandar.

    Se aplica al crear el borrador, que sigue siendo editable: si el sobrante está
    inservible, la persona sube la cantidad antes de validar. Devuelve
    ``{material: cantidad descontada}`` para poder decirlo en pantalla.
    """
    po = frappe.db.get_value("Subcontracting Order", sco, "purchase_order")
    costeo = frappe.db.get_value("Purchase Order", po, "costeo") if po else None
    if not costeo:
        return {}
    try:
        saldo = sub_saldo_talleres(costeo)
    except Exception:
        # Es una mejora, no un requisito: si el cálculo falla, la transferencia se
        # crea completa (el comportamiento de siempre) en vez de romperse.
        return {}

    destino = se.get("to_warehouse") or next(
        (r.t_warehouse for r in (se.items or []) if r.t_warehouse), None)
    taller = next((t for t in saldo["talleres"] if t["warehouse"] == destino), None)
    if not taller:
        return {}

    libre = {m["item_code"]: flt(m["libre"]) for m in taller["materiales"]}
    por_fila = _repartir_lo_que_ya_tiene(se.items, libre, lambda r: r.qty)
    descontado = {}
    for idx, r in enumerate(se.items):
        baja = flt(por_fila[idx])
        if baja <= 0.0001:
            continue
        r.qty = round(flt(r.qty) - baja, 6)
        descontado[r.item_code] = round(descontado.get(r.item_code, 0.0) + baja, 6)
    # Un renglón que quedó en cero no se manda (ERPNext rechaza qty 0).
    se.set("items", [r for r in se.items if flt(r.qty) > 0.0001])
    return descontado


def _comprometido_en_talleres(costeo):
    """{(proveedor, material): qty} que YA está en el almacén de un taller pero
    todavía le pertenece a un encargo abierto -- se le mandó y aún no lo consume.

    Restarlo es lo que distingue "material libre" de "material en uso": si mandaste
    tela para un corte que el taller todavía no entrega, esa tela aparece en su
    almacén pero NO se puede descontar de la siguiente transferencia ni pedirla de
    vuelta. ERPNext ya lleva la cuenta por renglón (supplied/consumed/returned)."""
    pos = frappe.get_all(
        "Purchase Order",
        filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": 1}, pluck="name",
    ) if frappe.db.has_column("Purchase Order", "costeo") else []
    if not pos:
        return {}
    scos = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": ["in", pos], "docstatus": 1},
        fields=["name", "supplier", "status"],
    )
    abiertas = [s for s in scos if s.status not in ("Completed", "Closed")]
    out = {}
    for s in abiertas:
        for r in frappe.get_all(
            "Subcontracting Order Supplied Item", filters={"parent": s.name},
            fields=["rm_item_code", "supplied_qty", "consumed_qty", "returned_qty"],
        ):
            pend = flt(r.supplied_qty) - flt(r.consumed_qty) - flt(r.returned_qty)
            if pend > 0.0001:
                clave = (s.supplier, r.rm_item_code)
                out[clave] = out.get(clave, 0.0) + pend
    return out


def _repartir_lo_que_ya_tiene(filas, libre_por_item, leer_qty):
    """Lista paralela a ``filas``: cuánto de SU material ya está en el taller.

    Devuelve una LISTA y no un diccionario por nombre de fila a propósito: cuando se
    llama sobre un documento que todavía no se guarda, las filas hijas no tienen
    ``name`` todavía (son todas None) y el diccionario colapsaba en una sola entrada
    -- el descuento quedaba en cero y no se aplicaba nada.

    El saldo libre es UNO por material, pero con el modelo por pieza el mismo
    material aparece en varios renglones de la transferencia (uno por pieza que lo
    consume). Poner el saldo completo en cada renglón hacía que descontarlo restara
    el sobrante tantas veces como renglones hubiera -- 4.999 m repetidos en 12
    renglones son 60 m que el taller nunca recibiría.

    Se reparte en cascada: el primer renglón absorbe lo que pueda hasta su propia
    cantidad, el siguiente lo que quede, y así. La suma nunca pasa del saldo libre
    ni deja un renglón en negativo.
    """
    restante = {k: flt(v) for k, v in libre_por_item.items()}
    out = []
    for f in filas:
        disponible = restante.get(f.item_code, 0.0)
        if disponible <= 0.0001:
            out.append(0.0)
            continue
        toma = min(disponible, flt(leer_qty(f)))
        out.append(round(toma, 6))
        restante[f.item_code] = disponible - toma
    return out


@frappe.whitelist()
def sub_saldo_talleres(costeo: str) -> dict:
    """Material que quedó en los almacenes de los talleres de este costeo.

    Sale del redondeo hacia arriba de cada transferencia (ver
    redondear_materia_prima_sco): se manda un poco de más y el recibo consume la
    cantidad exacta del BOM, así que el pico se queda allá. Dos salidas legítimas,
    y por eso esto solo informa en vez de decidir solo: el taller se lo queda (y se
    descuenta de la siguiente transferencia) o lo regresa (y vuelve al inventario
    con sub_devolver_material).

    Solo cuenta el saldo LIBRE -- lo que está comprometido por un encargo abierto no
    se puede ni descontar ni pedir de vuelta (ver _comprometido_en_talleres)."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _get_supplier_warehouse

    company = frappe.db.get_value("Costeo", costeo, "compañia")
    mp = frappe.db.get_value("Costeo", costeo, "almacen_materias_primas")
    comprometido = _comprometido_en_talleres(costeo)

    proveedores = list(dict.fromkeys(frappe.get_all(
        "Purchase Order",
        filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": ["<", 2]},
        pluck="supplier",
    ))) if frappe.db.has_column("Purchase Order", "costeo") else []

    talleres = []
    for supplier in proveedores:
        wh = _get_supplier_warehouse(company, supplier)
        if not wh:
            continue
        materiales = []
        for b in frappe.get_all("Bin", filters={"warehouse": wh},
                                fields=["item_code", "actual_qty"]):
            hay = flt(b.actual_qty)
            if hay <= 0.0001:
                continue
            comp = flt(comprometido.get((supplier, b.item_code), 0))
            libre = hay - comp
            if libre <= 0.0001:
                continue
            materiales.append({
                "item_code": b.item_code,
                "item_name": frappe.db.get_value("Item", b.item_code, "item_name") or b.item_code,
                "uom": frappe.db.get_value("Item", b.item_code, "stock_uom"),
                "hay": round(hay, 6),
                "comprometido": round(comp, 6),
                "libre": round(libre, 6),
            })
        if materiales:
            talleres.append({"supplier": supplier, "warehouse": wh,
                             "materiales": sorted(materiales, key=lambda m: m["item_code"])})
    return {"talleres": talleres, "almacen_materia_prima": mp}


@frappe.whitelist()
def sub_devolver_material(costeo: str, warehouse: str, items=None, destino: str = None) -> dict:
    """Registra la DEVOLUCIÓN de material que un taller regresa al almacén de materia
    prima. Quedan EN BORRADOR para que la persona revise y valide.

    Se usa la devolución NATIVA de cada encargo (Stock Entry con
    ``subcontracting_order`` + ``is_return``, la misma que el botón "Return Components"
    de ERPNext): así cada encargo registra lo devuelto (returned_qty) y su saldo
    "enviado - consumido - devuelto" queda en cero. Lo libre del taller se reparte entre
    los encargos de ese taller que tienen residuo, del más antiguo al más nuevo; lo que
    no se pueda atribuir a ningún encargo (p. ej. sobrante que se usó de un encargo en
    otro) va en un traspaso simple como antes.

    ``items`` = [{item_code, qty}]; sin ellos se devuelve TODO el saldo libre de ese
    almacén (ver sub_saldo_talleres). Nunca deja devolver más de lo libre: lo que
    está comprometido por un encargo abierto sigue siendo del taller."""
    requiere_vista("envios", "talleres")
    if isinstance(items, str):
        items = frappe.parse_json(items) if items else None

    saldo = sub_saldo_talleres(costeo)
    taller = next((t for t in saldo["talleres"] if t["warehouse"] == warehouse), None)
    if not taller:
        frappe.throw(_("Ese almacén de taller no tiene material libre por devolver."))
    libre_por_item = {m["item_code"]: flt(m["libre"]) for m in taller["materiales"]}

    pedidos = items or [{"item_code": m["item_code"], "qty": m["libre"]}
                        for m in taller["materiales"]]
    destino = destino or saldo["almacen_materia_prima"]
    if not destino:
        frappe.throw(_("El costeo no tiene almacén de materia prima configurado."))
    company = frappe.db.get_value("Costeo", costeo, "compañia")

    por_devolver = {}
    for it in pedidos:
        code = it.get("item_code")
        qty = flt(it.get("qty"))
        libre = libre_por_item.get(code, 0)
        if qty <= 0 or libre <= 0:
            continue
        if qty > libre + 0.0001:
            frappe.throw(_(
                "{0}: quieres devolver {1} pero solo hay {2} libres en ese taller "
                "(el resto está comprometido en un encargo abierto)."
            ).format(code, qty, round(libre, 3)))
        por_devolver[code] = por_devolver.get(code, 0) + qty
    if not por_devolver:
        frappe.throw(_("No hay nada que devolver."))

    # Residuo por encargo de ESTE taller (más antiguo primero).
    pos = frappe.get_all("Purchase Order", filters={"costeo": costeo, "is_subcontracted": 1, "docstatus": 1},
                         pluck="name") if frappe.db.has_column("Purchase Order", "costeo") else []
    scos = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": ["in", pos or [""]], "supplier_warehouse": warehouse, "docstatus": 1},
        pluck="name", order_by="creation asc",
    )
    from erpnext.controllers.subcontracting_controller import get_materials_from_supplier

    creados = []
    for sco in scos:
        filas = frappe.get_all(
            "Subcontracting Order Supplied Item", filters={"parent": sco},
            fields=["name", "rm_item_code", "supplied_qty", "consumed_qty", "returned_qty"],
        )
        asignado = {}
        for f in filas:
            pendiente = por_devolver.get(f.rm_item_code, 0)
            residuo = flt(f.supplied_qty) - flt(f.consumed_qty) - flt(f.returned_qty)
            if pendiente <= 0.0001 or residuo <= 0.0001:
                continue
            q = min(pendiente, residuo)
            asignado[f.rm_item_code] = asignado.get(f.rm_item_code, 0) + q
            por_devolver[f.rm_item_code] = pendiente - q
        if not asignado:
            continue
        try:
            se = get_materials_from_supplier(sco, [f.name for f in filas])
        except Exception:
            # ERPNext no ve material disponible en este encargo: lo asignado vuelve a la bolsa.
            for code, q in asignado.items():
                por_devolver[code] = por_devolver.get(code, 0) + q
            continue
        restante = dict(asignado)
        conservar = []
        for row in se.items:
            q = min(flt(row.qty), restante.get(row.item_code, 0))
            if q <= 0.0001:
                continue
            row.qty = q
            row.transfer_qty = q * flt(row.conversion_factor or 1)
            row.t_warehouse = destino
            restante[row.item_code] -= q
            conservar.append(row)
        for code, q in restante.items():  # lo que el mapeo nativo no cubrió
            por_devolver[code] = por_devolver.get(code, 0) + q
        if not conservar:
            continue
        se.set("items", conservar)
        se.remarks = _("Devolución de sobrante del taller {0} -- costeo {1}").format(taller["supplier"], costeo)
        if se.meta.get_field("costeo"):
            se.costeo = costeo
        se.flags.ignore_permissions = True
        se.insert()
        creados.append(se.name)

    # Lo que no se pudo atribuir a ningún encargo: traspaso simple.
    sueltos = {c: q for c, q in por_devolver.items() if q > 0.0001}
    if sueltos:
        se = frappe.new_doc("Stock Entry")
        se.stock_entry_type = "Material Transfer"
        se.purpose = "Material Transfer"
        se.company = company
        se.from_warehouse = warehouse
        se.to_warehouse = destino
        se.remarks = _("Devolución de material del taller {0} -- costeo {1}").format(taller["supplier"], costeo)
        if se.meta.get_field("costeo"):
            se.costeo = costeo
        for code, qty in sueltos.items():
            uom = frappe.db.get_value("Item", code, "stock_uom") or "Pieza"
            se.append("items", {
                "item_code": code, "qty": round(qty, 6),
                "s_warehouse": warehouse, "t_warehouse": destino,
                "uom": uom, "stock_uom": uom, "conversion_factor": 1,
            })
        se.flags.ignore_permissions = True
        se.insert()
        creados.append(se.name)

    frappe.db.commit()
    return {"ok": True, "stock_entries": creados, "stock_entry": creados[0] if creados else None, "docstatus": 0}


@frappe.whitelist()
def sub_get_transferencia(stock_entry: str) -> dict:
    """Detalle del Stock Entry de transferencia (almacenes + materiales + disponibilidad)."""
    doc = frappe.get_doc("Stock Entry", stock_entry)

    # Material que el taller YA tiene libre de una tanda anterior (sobrante de
    # redondeo). Se informa por renglón para poder descontarlo antes de validar, en
    # vez de mandarle de más -- ver sub_saldo_talleres.
    ya_en_taller = {}
    if doc.docstatus == 0 and doc.get("subcontracting_order"):
        po = frappe.db.get_value("Subcontracting Order", doc.subcontracting_order, "purchase_order")
        costeo = frappe.db.get_value("Purchase Order", po, "costeo") if po else None
        if costeo:
            try:
                saldo = sub_saldo_talleres(costeo)
                destino = doc.to_warehouse or next(
                    (r.t_warehouse for r in (doc.items or []) if r.t_warehouse), None)
                taller = next((t for t in saldo["talleres"] if t["warehouse"] == destino), None)
                if taller:
                    ya_en_taller = {m["item_code"]: flt(m["libre"]) for m in taller["materiales"]}
            except Exception:
                # Es solo una ayuda: si falla el cálculo, la pantalla sigue sirviendo.
                ya_en_taller = {}

    # El saldo libre es uno por MATERIAL; se reparte entre los renglones que lo
    # consumen para que descontarlo no reste el mismo sobrante varias veces.
    ya_por_fila = _repartir_lo_que_ya_tiene(
        doc.items or [], ya_en_taller, lambda r: r.qty)

    costeo_envio = _costeo_de_envio(doc)
    cache_uom = {}
    items = []
    for idx, r in enumerate(doc.items or []):
        uom_envio, factor_envio, envio_entero = _uom_envio(r.item_code, costeo_envio, cache_uom)
        avail = None
        if r.s_warehouse:
            avail = flt(frappe.db.get_value("Bin", {"item_code": r.item_code, "warehouse": r.s_warehouse}, "actual_qty"))
        items.append({
            "name": r.name,
            "item_code": r.item_code,
            "item_name": r.item_name,
            "qty": r.qty,
            "s_warehouse": r.s_warehouse,
            "t_warehouse": r.t_warehouse,
            "uom": r.uom,
            "available": avail,
            "ya_en_taller": round(flt(ya_por_fila[idx]), 6),
            "uom_envio": uom_envio,
            "factor_envio": flt(factor_envio) or 1.0,
            "envio_entero": 1 if envio_entero else 0,
        })
    recommended = None
    if doc.subcontracting_order:
        recommended = _stage_source_warehouse(doc.subcontracting_order)
    return {
        "name": doc.name,
        "docstatus": doc.docstatus,
        "from_warehouse": doc.from_warehouse,
        "to_warehouse": doc.to_warehouse,
        "recommended_source": recommended,
        "items": items,
        "distribute_additional_costs_based_on": doc.get("distribute_additional_costs_based_on") or "Qty",
        "total_additional_costs": doc.get("total_additional_costs"),
        "additional_costs": [
            {"name": r.name, "description": r.description, "amount": flt(r.get("flete_importe_capturado")) or r.amount, "expense_account": r.expense_account,
                 "proveedor_flete": r.get("proveedor_flete"), "poliza_flete": r.get("poliza_flete"),
                 "flete_incluye_iva": cint(r.get("flete_incluye_iva")), "factura_flete": r.get("factura_flete"),
                 "base": flt(r.get("amount"))}
            for r in (doc.get("additional_costs") or [])
        ],
    }


@frappe.whitelist()
def get_stock_disponible(item_code: str, warehouse: str) -> dict:
    """Existencia real (Bin) de un artículo en un almacén -- para refrescar "Disponible"
    al vuelo cuando el usuario cambia el almacén de origen de una fila de la
    transferencia (cada material puede necesitar salir de un almacén distinto, ver
    _stage_material_warehouses)."""
    if not item_code or not warehouse:
        return {"available": None}
    return {"available": flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"))}


@frappe.whitelist()
def sub_guardar_transferencia(stock_entry: str, from_warehouse=None, to_warehouse=None, items=None,
                               costos=None, distribute_additional_costs_based_on=None) -> dict:
    """Guarda almacenes de origen/destino, cantidades y costos adicionales (flete al enviar
    materia prima al taller) del Stock Entry en borrador -- se capitalizan al valor del
    material recibido en el almacén del proveedor, igual que en la SCO."""
    requiere_vista("talleres", "envios")
    doc = frappe.get_doc("Stock Entry", stock_entry)
    if doc.docstatus != 0:
        frappe.throw(_("La transferencia ya está validada."))

    # El `items` que manda el SPA es la última copia cargada del documento -- si el
    # usuario acaba de cambiar el almacén de origen/destino en el header, esa copia
    # todavía trae el almacén VIEJO en cada fila. Por eso `items` (cantidades y
    # cualquier ajuste fila-por-fila) se aplica primero, y el from_warehouse/
    # to_warehouse del header se aplica AL FINAL para que gane siempre sobre datos
    # obsoletos -- si no, la fila se queda con el almacén anterior aunque el header
    # ya muestre el nuevo.
    if items is not None:
        rows = json.loads(items) if isinstance(items, str) else items
        by_name = {r.get("name"): r for r in rows}
        for it in doc.items:
            r = by_name.get(it.name)
            if not r:
                continue
            if r.get("qty") is not None and abs(flt(r.get("qty")) - flt(it.qty)) > 1e-6:
                # Igual que al crear la transferencia: la materia prima siempre se
                # redondea hacia arriba, nunca hacia abajo. Solo lo que la persona
                # cambió: re-redondear todo deshacía el ajuste a la existencia
                # (877.5 m recibidos volvían a 878 y el envío ya no se podía validar).
                it.qty = math.ceil(round(flt(r.get("qty")), 4) - 1e-6)
            if r.get("s_warehouse"):
                it.s_warehouse = r.get("s_warehouse")
            if r.get("t_warehouse"):
                it.t_warehouse = r.get("t_warehouse")

    if from_warehouse:
        doc.from_warehouse = from_warehouse
        for it in doc.items:
            it.s_warehouse = from_warehouse
    if to_warehouse:
        doc.to_warehouse = to_warehouse
        for it in doc.items:
            it.t_warehouse = to_warehouse

    if distribute_additional_costs_based_on and doc.meta.get_field("distribute_additional_costs_based_on"):
        doc.distribute_additional_costs_based_on = distribute_additional_costs_based_on

    if costos is not None:
        rows = json.loads(costos) if isinstance(costos, str) else costos
        doc.set("additional_costs", [])
        for r in rows:
            amount = flt(r.get("amount"))
            if not (r.get("description") and amount):
                continue
            doc.append("additional_costs", _landed_cost_row(doc.company, r.get("description"), amount, r.get("expense_account"), r.get("proveedor_flete"), r.get("flete_incluye_iva")))

    # El mismo ajuste que al crearla: lo que solo sobrepasa la existencia por el
    # redondeo hacia arriba baja a lo que hay, mientras cubra lo que pide el BOM.
    if doc.get("subcontracting_order"):
        _ajustar_a_existencia(doc, doc.subcontracting_order)
    if doc.purpose == "Send to Subcontractor":
        _cuenta_diferencia_envio(doc)
    doc.flags.ignore_permissions = True
    doc.save()
    return {"ok": True}


@frappe.whitelist()
def sub_validar_transferencia(stock_entry: str) -> dict:
    """Valida (submit) el Stock Entry de transferencia. Puede lanzar NegativeStockError si la
    materia prima aún no está en el almacén de origen (hay que comprarla/recibirla primero)."""
    requiere_vista("talleres", "envios")
    doc = frappe.get_doc("Stock Entry", stock_entry)
    if doc.docstatus == 0:
        _exigir_existencia_envio(doc)
        if doc.get("subcontracting_order"):
            _requerido_sco_a_paquetes(doc.subcontracting_order)
        if doc.purpose == "Send to Subcontractor":
            _cuenta_diferencia_envio(doc)
        doc.flags.ignore_permissions = True
        doc.submit()
    return {"ok": True}


def _exigir_existencia_envio(se):
    """Antes de validar un envío al taller: si falta existencia de algo, lo dice claro.

    Sin esto, mandar a confección las piezas que la etapa anterior todavía no entrega
    tronaba con el "Valuation Rate ... is required" de ERPNext (la pieza nunca ha
    tenido entradas), que no le dice nada a quien está en la pantalla. Con existencia
    negativa permitida no se toca nada: ahí ERPNext deja pasar el envío a propósito."""
    if cint(frappe.db.get_single_value("Stock Settings", "allow_negative_stock")):
        return
    pide = {}
    for it in se.get("items") or []:
        if it.s_warehouse and flt(it.transfer_qty or it.qty) > 0:
            k = (it.item_code, it.s_warehouse)
            pide[k] = pide.get(k, 0.0) + flt(it.transfer_qty or it.qty)
    faltan = []
    for (code, wh), qty in pide.items():
        hay = flt(frappe.db.get_value("Bin", {"item_code": code, "warehouse": wh}, "actual_qty"))
        if qty - hay > 1e-6:
            faltan.append(_("{0}: se envían {1} y en {2} hay {3}").format(
                frappe.bold(code), round(qty, 3), wh, round(hay, 3)))
    if faltan:
        frappe.local.message_log = []  # el aviso de ERPNext que trajo aquí ya no aporta
        frappe.throw(
            _("No hay existencia suficiente para enviar al taller:") + "<br>" + "<br>".join(faltan)
            + "<br><br>" + _("Si son piezas de una etapa anterior, primero recibe lo que entregó ese taller; "
                             "si es materia prima, recibe su compra."),
            title=_("Falta material"))


@frappe.whitelist()
def sub_crear_recibo(sco: str, nuevo=0) -> dict:
    """Subcontracting Receipt (borrador) para recibir lo que entregó el taller. Igual
    que crear_recibo_oc: sin ``nuevo`` regresa el borrador o el último recibo (y solo
    crea el primero); con ``nuevo=1`` crea otro por lo PENDIENTE del encargo -- el
    taller entrega por partes -- mientras no haya borrador abierto ni esté todo
    recibido."""
    requiere_vista("talleres", "envios")
    from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import make_subcontracting_receipt

    if frappe.db.get_value("Subcontracting Order", sco, "docstatus") != 1:
        frappe.throw(_("Valida la orden de subcontratación primero."))
    est = estado_recibos_sco(sco)
    if est["receipt"] and est["receipt"]["docstatus"] == 0:
        return {"ok": True, "scr": est["receipt"]["name"]}
    if est["receipts"] and not cint(nuevo):
        return {"ok": True, "scr": est["receipt"]["name"]}
    if est["pendiente_recibir"] <= _TOL_RECIBO:
        frappe.throw(_("El encargo {0} ya se recibió completo: no hay nada pendiente por recibir.").format(sco))

    scr = make_subcontracting_receipt(sco)  # solo trae lo pendiente
    if not scr.items:
        frappe.throw(_("El encargo {0} ya no tiene nada pendiente por recibir.").format(sco))
    scr.flags.ignore_permissions = True
    scr.flags.ignore_mandatory = True
    scr.insert()
    return {"ok": True, "scr": scr.name}


def _transitive_upstream(ops_by_key):
    """{op_key: set(TODOS los op_key aguas arriba, transitivos)} sobre el grafo de
    operaciones completo (varios productos)."""
    memo = {}

    def up(k, visitando):
        if k in memo:
            return memo[k]
        if k in visitando:
            return set()
        visitando.add(k)
        acc = set()
        for u in ops_by_key[k].upstream_keys:
            if u in ops_by_key:
                acc.add(u)
                acc |= up(u, visitando)
        visitando.discard(k)
        memo[k] = acc
        return acc

    return {k: up(k, set()) for k in ops_by_key}


def _lote_paradas(doc, cantidades):
    """Descompone el trabajo de maquila de un lote (``cantidades`` = {producto: qty})
    en PARADAS. Una parada es un paso del flujo en un taller que se encarga de un
    jalón -- se traduce en 1 Subcontracting Order + 1 envío + 1 recibo.

    - Operaciones del MISMO taller sin relación de ancestro entre sí (paralelas,
      aunque sean de productos distintos) -> MISMA parada.
    - Operaciones del mismo taller donde una es ancestro (transitivo) de otra ->
      paradas DISTINTAS, en secuencia (2 SCO contra la misma OC).
    - Talleres distintos -> paradas distintas.

    Devuelve ``(paradas, faltan_oc)`` donde cada parada es un ``frappe._dict`` con
    parada_id, supplier, po, fg_items (ordenado), op_keys (set), productos
    ({producto: qty}), servicios (lista de service_item), es_terminal, recibe_de
    (set de parada_id), orden (int topológico). ``faltan_oc`` = sub-ensamblajes sin
    OC de maquila validada."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _fg_items_de_operacion,
        _resolve_production_operations,
    )

    costeo = doc.name

    ops_by_key = {}
    for prod in cantidades:
        etapas = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == prod]
        ops_prod = _resolve_production_operations(etapas, prod)
        ps_prod = _piece_states_de(doc, prod, ops_prod)
        for op in ops_prod:
            if not op.output_item or not op.supplier or not op.servicios:
                continue
            op.producto = prod
            # Artículos con los que de verdad quedaron etiquetados los renglones de
            # la OC: uno por PIEZA (ver _fg_items_de_operacion, mismo criterio que usó
            # _build_stage_subcontracting_rows al crearlos). Buscar por output_item
            # dejaba la parada sin encontrar su OC, y la pantalla de Producción se
            # quedaba en "aún no has creado las órdenes de subcontrato".
            op.fg_items_oc = _fg_items_de_operacion(op, ps_prod)
            ops_by_key[op.op_key] = op

    trans_up = _transitive_upstream(ops_by_key)

    # OC validadas de ESTE costeo. La búsqueda por fg_item de abajo tiene que
    # acotarse a ellas: dos costeos con el mismo producto terminado generan los
    # MISMOS fg_item ("CAMISOLA-PRUEBA-YP", "CAMISOLA-PRUEBA-YP · CUELLO-C"...), así
    # que basta con duplicar un costeo o partir de una plantilla -- que es el flujo
    # normal -- para que haya dos OC con el mismo fg_item.
    #
    # Antes se buscaba SIN filtro y solo se comprobaba el costeo después; si no
    # coincidía se daba por perdida la operación en vez de seguir buscando. Ganaba
    # la OC del costeo más reciente y el otro se quedaba sin paradas, sin ramas y
    # sin root_po: su pantalla de Producción aparecía vacía, como si nunca se
    # hubieran creado las órdenes a talleres.
    pos_costeo = frappe.get_all(
        "Purchase Order", filters={"costeo": costeo, "docstatus": 1}, pluck="name",
    ) if frappe.db.has_column("Purchase Order", "costeo") else []

    po_de_key, faltan = {}, []
    for k, op in ops_by_key.items():
        po = None
        for fg in op.fg_items_oc:
            # `parent in pos_costeo` hace el filtro DENTRO de la consulta, así cada
            # costeo encuentra la suya. La lista vacía no puede caer en "sin filtro".
            po = frappe.db.get_value(
                "Purchase Order Item",
                {"fg_item": fg, "docstatus": 1, "parent": ["in", pos_costeo or [""]]},
                "parent")
            if po:
                break
        if not po:
            faltan += list(op.fg_items_oc)
            continue
        po_de_key[k] = po

    por_supplier = {}
    for k, op in ops_by_key.items():
        if k in po_de_key:
            por_supplier.setdefault(op.supplier, []).append(k)

    paradas, parada_de_op = [], {}
    for supplier, keys in por_supplier.items():
        keyset = set(keys)
        nivel = {}

        def _niv(k, _keyset=keyset):
            if k in nivel:
                return nivel[k]
            ancestros = trans_up[k] & _keyset
            nivel[k] = 1 + max((_niv(a, _keyset) for a in ancestros), default=-1)
            return nivel[k]

        olas = {}
        for k in keys:
            olas.setdefault(_niv(k), []).append(k)

        for niv in sorted(olas):
            op_keys = olas[niv]
            fg_items = sorted({fg for k in op_keys for fg in ops_by_key[k].fg_items_oc})
            productos = {ops_by_key[k].producto: round(flt(cantidades[ops_by_key[k].producto]))
                        for k in op_keys}
            servicios = []
            for k in op_keys:
                for s in ops_by_key[k].servicios:
                    si = s.get("service_item")
                    if si and si not in servicios:
                        servicios.append(si)
            pid = hashlib.md5((supplier + "|" + "|".join(fg_items)).encode()).hexdigest()[:12]
            paradas.append(frappe._dict(
                parada_id=pid,
                supplier=supplier,
                po=po_de_key[op_keys[0]],
                op_keys=set(op_keys),
                fg_items=fg_items,
                productos=productos,
                servicios=servicios,
                es_terminal=any(ops_by_key[k].is_terminal for k in op_keys),
                recibe_de=set(),
            ))
            for k in op_keys:
                parada_de_op[k] = pid

    by_pid = {p.parada_id: p for p in paradas}
    for parada in paradas:
        for k in parada.op_keys:
            for u in ops_by_key[k].upstream_keys:
                upid = parada_de_op.get(u)
                if upid and upid != parada.parada_id:
                    parada.recibe_de.add(upid)

    # Orden topológico (Kahn) sobre recibe_de.
    indeg = {p.parada_id: len(p.recibe_de) for p in paradas}
    cola = sorted([pid for pid, d in indeg.items() if d == 0])
    orden, i = {}, 0
    hijos = {p.parada_id: [] for p in paradas}
    for p in paradas:
        for up in p.recibe_de:
            hijos.setdefault(up, []).append(p.parada_id)
    while cola:
        pid = cola.pop(0)
        i += 1
        orden[pid] = i
        for h in sorted(hijos.get(pid, [])):
            indeg[h] -= 1
            if indeg[h] == 0:
                cola.append(h)
        cola.sort()

    # nivel = distancia más larga desde una parada raíz -- las paradas del mismo
    # nivel corren en paralelo (columna en la UI); niveles crecientes = secuencia.
    nivel = {}

    def _pnivel(pid):
        if pid in nivel:
            return nivel[pid]
        nivel[pid] = 0
        nivel[pid] = 1 + max((_pnivel(u) for u in by_pid[pid].recibe_de), default=-1)
        return nivel[pid]

    for p in paradas:
        p.orden = orden.get(p.parada_id, 999)
        p.nivel = _pnivel(p.parada_id)
    paradas.sort(key=lambda p: (p.nivel, p.orden, p.supplier))

    return paradas, list(dict.fromkeys(faltan))


@frappe.whitelist()
def lote_abrir(plan: str, lote_ref: str, cantidades=None, schedule_date: str = None,
               qty: float = None, producto: str = None) -> dict:
    """Abre un lote de producción de un jalón: crea y valida la Subcontracting Order
    de CADA PARADA del lote (ver _lote_paradas) -- un paso del flujo en un taller,
    con la cantidad de cada producto que entra en el lote.

    ``cantidades`` = ``{producto: qty}``. Un taller que maquila para VARIOS productos
    en el mismo punto del flujo recibe UNA sola SCO (con la cantidad de cada uno). Un
    taller que hace dos pasos NO adyacentes del flujo recibe DOS SCO (una por parada).
    Un producto sin saldo pendiente se omite en silencio. Una talla que necesita
    material distinto es, desde ese punto de vista, otro producto más (su propia
    'Variante de talla', ver Costeo Producto.variante_talla_de) -- entra aquí igual
    que cualquier otro renglón de `costeo_producto`, con su propio saldo/lote.

    Compat: `qty` (+ `producto`) -- firma anterior -- se traduce a ``cantidades``.

    NO exige materia prima en stock (validar_stock=False): las paradas 2+ reciben su
    insumo de la anterior, que todavía no ha producido nada. El candado de existencias
    vive en la TRANSFERENCIA.

    Las paradas que ya tengan su SCO en este lote se saltan -- seguro reintentar."""
    requiere_vista("preparacion")
    if not lote_ref:
        frappe.throw(_("Indica la referencia del lote."))
    if isinstance(cantidades, str):
        cantidades = frappe.parse_json(cantidades) if cantidades else None

    costeo = frappe.db.get_value("Production Plan", plan, "costeo")
    if not costeo:
        frappe.throw(_("El plan no está ligado a ningún costeo."))
    doc = frappe.get_doc("Costeo", costeo)
    pts_costeo = [p.finished_item for p in doc.costeo_producto if p.finished_item]

    if cantidades is None:
        if not qty or flt(qty) <= 0:
            frappe.throw(_("Indica la cantidad del lote."))
        objetivo = [producto] if producto else pts_costeo
        cantidades = {p: flt(qty) for p in objetivo}

    cantidades = {p: round(flt(q)) for p, q in cantidades.items() if p in pts_costeo and flt(q) > 0}
    if not cantidades:
        frappe.throw(_("Indica la cantidad de al menos un producto para el lote."))

    paradas, faltan = _lote_paradas(doc, cantidades)
    creadas, saltadas, pendientes_nombre = [], [], []
    errores = [_("{0}: su orden de compra de maquila no está validada.").format(fg) for fg in faltan]

    for parada in paradas:
        # Parada con varias piezas entregables por separado (ver
        # _parada_subensamblajes): NO se encarga todo de un jalón aquí. Cada pieza
        # tiene su propio renglón en la OC, y una SCO que las cubriera todas
        # consumiría de golpe el saldo de las que aún no se encargan, además de
        # dejar la parada "atorada" en pendiente para siempre (get_lotes_produccion
        # toma la PRIMERA SCO como estado representativo de la parada). El usuario
        # registra cada pieza desde el mismo lugar, indicando cuál es.
        if _parada_subensamblajes(doc, parada):
            pendientes_nombre.append(parada.parada_id)
            continue
        # ¿Ya hay una SCO de este lote que cubra las piezas de esta parada?
        scos_lote = frappe.get_all(
            "Subcontracting Order",
            filters={"purchase_order": parada.po, "lote_ref": lote_ref, "docstatus": ["<", 2]},
            pluck="name",
        )
        cubierto = set()
        for s in scos_lote:
            cubierto |= set(frappe.get_all(
                "Subcontracting Order Item", filters={"parent": s}, pluck="item_code"
            ))
        if set(parada.fg_items) <= cubierto:
            saltadas.append(parada.parada_id)
            continue
        try:
            r = sub_crear_sco(
                parada.po, cantidades=parada.productos, fg_items=parada.fg_items,
                schedule_date=schedule_date, lote_ref=lote_ref, validar_stock=False,
            )
            sub_validar_sco(r["sco"])
            creadas.append({"parada_id": parada.parada_id, "supplier": parada.supplier,
                            "sco": r["sco"], "cantidades": r.get("cantidades")})
        except Exception as exc:
            errores.append(f"{parada.supplier}: {exc}")

    frappe.db.commit()
    return {"ok": not errores, "creadas": creadas, "saltadas": saltadas,
            "pendientes_nombre": pendientes_nombre, "errores": errores}


def _parada_entregas_registradas(po, lote_ref, fg_items):
    """Entregas (SCO Item) ya registradas de esta parada -- mismo `po` + `lote_ref`,
    filtradas a los `fg_items` de la parada -- ordenadas de más antigua a más
    reciente. Cada elemento: {"item_code", "qty", "creation", "sco",
    "referencia_entrega"}."""
    scos = frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": po, "lote_ref": lote_ref, "docstatus": ["<", 2]},
        fields=["name", "creation", "referencia_entrega"], order_by="creation asc",
    ) if frappe.db.has_column("Subcontracting Order", "referencia_entrega") else frappe.get_all(
        "Subcontracting Order",
        filters={"purchase_order": po, "lote_ref": lote_ref, "docstatus": ["<", 2]},
        fields=["name", "creation"], order_by="creation asc",
    )
    if not scos:
        return []
    info_por_sco = {s.name: s for s in scos}
    items = frappe.get_all(
        "Subcontracting Order Item",
        filters={"parent": ["in", [s.name for s in scos]], "item_code": ["in", fg_items]},
        fields=["parent", "item_code", "qty"],
    )
    for it in items:
        it["sco"] = it.pop("parent")
        info = info_por_sco[it["sco"]]
        it["creation"] = info["creation"]
        it["referencia_entrega"] = info.get("referencia_entrega") or ""
    items.sort(key=lambda it: it["creation"])
    return items


def _productos_del_lote(doc, lote_ref):
    """``{producto: prendas}`` de un lote, con el MISMO conjunto de productos que usa
    get_lotes_produccion para armar sus paradas.

    Importa que coincida: el parada_id es un hash del proveedor y de sus piezas, y
    las piezas salen de los productos que entran al lote. Si aquí se resolviera con
    todos los productos del costeo y el lote lleva uno solo, los ids no coincidirían
    con los que la pantalla ya tiene en mano.

    Sale de Costeo Lote (lo que la persona capturó al dividir la Solicitud de
    Material) más cualquier producto que ya tenga encargo con ese lote_ref. Si el
    lote no declaró nada, se cae a todos los productos del costeo, que es el
    comportamiento de siempre.
    """
    out = {}
    for row in (doc.get("tabla_lotes_costeo") or []):
        if row.lote_ref == lote_ref and row.producto_terminado and flt(row.piezas) > 0:
            out[row.producto_terminado] = flt(row.piezas)

    pts = _productos_terminados_de_costeo(doc.name)
    for sco in frappe.get_all("Subcontracting Order",
                              filters={"lote_ref": lote_ref, "docstatus": ["<", 2]},
                              pluck="name"):
        for it in frappe.get_all("Subcontracting Order Item",
                                 filters={"parent": sco}, pluck="item_code"):
            pr = _producto_de_fg(it, pts)
            if pr:
                out.setdefault(pr, 1.0)

    return out or {p.finished_item: (flt(p.qty) or 1)
                   for p in doc.costeo_producto if p.finished_item}


def _parada_subensamblajes(doc, parada):
    """Piezas que esta parada puede entregar POR SEPARADO, en el orden de la OC.

    Con el modelo por pieza cada entrega separable es un RENGLÓN PROPIO de la orden
    de compra (ver _fg_items_de_operacion), no una etiqueta de texto: un taller que
    hace 3 bordados sobre 3 piezas distintas tiene 3 renglones y puede entregar cada
    uno por su cuenta, con su propio saldo controlado por ERPNext.

    Va vacía --y la UI cae al flujo simple de "encargar todo"-- cuando no hay nada
    que elegir:
      - parada terminal (solo entrega la prenda armada),
      - un solo renglón, que es el caso de una operación con KIT: el kit ES el juego
        completo de una prenda, así que no se entrega "medio kit",
      - producto sin piezas declaradas.

    Cada fila trae ``nombre`` (lo que ve el usuario) y ``fg_items`` (los artículos
    reales contra los que se crea la Subcontracting Order).

    Los nombres se AGRUPAN: una parada que maquila para varios productos del costeo
    (la camisola y su variante de talla) tiene un artículo por producto para la misma
    pieza física, pero "Frente" es UNA sola opción para la persona -- registrar esa
    entrega cubre el frente de todos los productos de la parada, igual que la
    cantidad ya se reparte entre ellos. Sin agrupar, el desplegable mostraba
    "Frente" repetido y elegir uno era ambiguo."""
    if parada.es_terminal or len(parada.fg_items or []) < 2:
        return []

    nombre_de_item = {}
    for prod in parada.productos:
        ps = _piece_states_de(doc, prod)
        if not ps.hay_piezas:
            continue
        for est in ps.estados:
            if est.pieza:
                nombre_de_item[est.item] = est.pieza

    agrupado = {}
    for fg in parada.fg_items:
        nombre = nombre_de_item.get(fg)
        if not nombre:
            continue
        agrupado.setdefault(nombre, []).append(fg)
    return [frappe._dict(nombre=n, fg_items=items) for n, items in agrupado.items()]


def _ramas_por_pieza(doc, paradas, paradas_out, scos_lote, por_prenda_fg):
    """Una RAMA por pieza: solo los pasos por los que esa pieza pasa, en orden, con
    el estado de cada uno.

    La vista por producto mostraba las mismas cuatro tarjetas para todas las piezas,
    aunque la espalda solo pase por el corte y el frente por tres etapas. Aquí cada
    pieza trae su propio recorrido -- es la ruta que ya resuelve _piece_states_de,
    leída desde las paradas del lote.

    Estado de un paso, de más avanzado a menos:
      recibido   el taller ya entregó esa pieza (recibo validado)
      enviado    se le mandó el material, falta que entregue
      encargado  hay orden, todavía sin enviar material
      listo      sin orden, y el paso anterior ya está recibido -> se puede encargar
      bloqueado  sin orden, y el paso anterior todavía no entrega

    Devuelve ``(ramas, terminal, etapas, cadena)``. ``cadena`` son las tarjetas que
    van DESPUÉS de las ramas, en orden: el paso donde se arma la prenda (si se arma
    antes del final), los que trabajan la prenda armada y el final. Sin ensamble
    intermedio es solo la tarjeta final, igual que ``terminal``. Un producto sin
    piezas declaradas da ramas vacías y la pantalla cae a la vista por producto de
    siempre.
    """
    out_por_parada = {p["parada_id"]: p for p in paradas_out}

    # Pasos que trabajan la prenda YA ARMADA (ver costeo._ops_prenda_armada): no son
    # de ninguna pieza, así que no van en la matriz de ramas sino en la cadena final.
    items_armada = set()
    for _prod in {p.finished_item for p in doc.costeo_producto if p.finished_item}:
        items_armada |= set(_piece_states_de(doc, _prod).get("items_armada") or ())
    paradas_armada = sorted(
        (p for p in paradas if not p.es_terminal and p.fg_items and set(p.fg_items) <= items_armada),
        key=lambda p: p.orden)
    ids_armada = {p.parada_id for p in paradas_armada}
    orden_paradas = sorted((p for p in paradas if not p.es_terminal and p.parada_id not in ids_armada),
                           key=lambda p: p.orden)

    # Servicio y precio de cada (operación, pieza) -- el servicio SÍ es por pieza
    # (manga der = Grupo México, manga izq = Bandera de México), y hay que leerlo
    # de aquí y no del primer renglón de la orden del proveedor, que mezcla los
    # tres bordados. El precio puede venir en 0: cuando una etapa cubre varias
    # piezas con un solo cobro, viaja completo en una pieza portadora (ver
    # _resolve_piece_states).
    linea_de = {}
    for _prod in {p.finished_item for p in doc.costeo_producto if p.finished_item}:
        _ps = _piece_states_de(doc, _prod)
        for _opk, _lineas in (_ps.lineas_por_op or {}).items():
            for _ln in _lineas:
                linea_de.setdefault((_opk, _ln.pieza), _ln)

    pasos_por_pieza = {}
    cantidad_por_pieza = {}
    for parada in orden_paradas:
        for s in _parada_subensamblajes(doc, parada):
            suyos = set(s.fg_items)
            scos_pieza = [
                sc for sc in scos_lote
                if sc["purchase_order"] == parada.po
                and any(it["item_code"] in suyos for it in sc["items"])
            ]
            # Un encargo en borrador cuenta como encargado, pero falta revisarlo y
            # validarlo (la celda dice "Por revisar" y abre en el paso Encargo).
            borrador = any(sc.get("docstatus") == 0 for sc in scos_pieza)
            if scos_pieza:
                if all(sc["receipt_validated"] for sc in scos_pieza):
                    estado = "recibido"
                elif any(sc["transfer_done"] for sc in scos_pieza):
                    estado = "enviado"
                else:
                    estado = "encargado"
            else:
                estado = None  # se resuelve abajo, depende del paso anterior

            prendas = round(sum(
                flt(it["qty"]) / (por_prenda_fg.get(it["item_code"]) or 1.0)
                for sc in scos_pieza for it in sc["items"] if it["item_code"] in suyos
            ))
            po_out = out_por_parada.get(parada.parada_id) or {}
            por_prenda = max((flt(por_prenda_fg.get(fg) or 1.0) for fg in suyos), default=1.0)
            cantidad_por_pieza[s.nombre] = max(
                cantidad_por_pieza.get(s.nombre, 0.0), por_prenda)
            ln = next((linea_de[(ok, s.nombre)] for ok in parada.op_keys
                       if (ok, s.nombre) in linea_de), None)
            precio = flt(ln.precio_unitario) if ln else 0.0
            pasos_por_pieza.setdefault(s.nombre, []).append({
                "parada_id": parada.parada_id,
                "titulo": po_out.get("titulo") or parada.supplier,
                "supplier": parada.supplier,
                "orden": parada.orden,
                "estado": estado,
                "prendas": prendas,
                "scos": [sc["name"] for sc in scos_pieza],
                "borrador": borrador,
                "facturado": bool(scos_pieza) and all(sc.get("facturado") for sc in scos_pieza),
                "po_docstatus": po_out.get("po_docstatus"),
                # Servicio real de ESTA pieza, no el de la orden del proveedor.
                "servicio": (ln.service_item if ln else ""),
                # Solo para sumar el precio por prenda de la etapa (encabezado de
                # columna). NO se muestra por celda: cuando una etapa cubre varias
                # piezas con un solo cobro, el precio viaja completo en una pieza
                # portadora y las demás saldrían en $0, que parece un error.
                "importe_prenda": round(precio * por_prenda, 6),
            })

    # "listo" es el primer paso sin orden cuyo anterior ya entregó; de ahí para
    # adelante, bloqueado -- no se puede bordar una manga que el corte no soltó.
    ramas = []
    for pieza in sorted(pasos_por_pieza):
        pasos = pasos_por_pieza[pieza]
        anterior_ok = True
        for paso in pasos:
            if paso["estado"] is None:
                paso["estado"] = "listo" if anterior_ok else "bloqueado"
            anterior_ok = paso["estado"] == "recibido"
        ramas.append({
            "pieza": pieza,
            "por_prenda": cantidad_por_pieza.get(pieza, 1.0),
            "pasos": pasos,
            "lista": bool(pasos) and pasos[-1]["estado"] == "recibido",
        })

    # Columnas de la matriz: TODAS las etapas, en orden. Una pieza que se brinca
    # una etapa deja su celda vacía ("no aplica") en vez de recorrer las demás a
    # la izquierda -- así se comparan las piezas entre sí de un vistazo.
    etapas = []
    for parada in orden_paradas:
        po_out = out_por_parada.get(parada.parada_id) or {}
        pasos_aqui = [p for ps in pasos_por_pieza.values() for p in ps
                      if p["parada_id"] == parada.parada_id]
        # Precio por prenda de la etapa = la suma de lo que cobran sus piezas.
        etapas.append({
            "parada_id": parada.parada_id,
            "titulo": po_out.get("titulo") or parada.supplier,
            "supplier": parada.supplier,
            "orden": parada.orden,
            "precio_prenda": round(sum(flt(p["importe_prenda"]) for p in pasos_aqui), 4),
            "listas": sum(1 for p in pasos_aqui if p["estado"] == "listo"),
        })

    terminal, cadena = None, []
    pt = next((p for p in paradas if p.es_terminal), None)
    if pt and ramas:
        # Cada tarjeta se puede encargar cuando la anterior ya entregó; la primera,
        # cuando todas las piezas están listas.
        anterior_ok = all(r["lista"] for r in ramas)
        for i, parada in enumerate(paradas_armada + [pt]):
            po_out = out_por_parada.get(parada.parada_id) or {}
            tarjeta = {
                "parada_id": parada.parada_id,
                "titulo": po_out.get("titulo") or parada.supplier,
                "supplier": parada.supplier,
                "estado": ("recibido" if po_out.get("receipt_validated")
                           else "enviado" if po_out.get("transfer_done")
                           else "encargado" if po_out.get("sco")
                           else "listo" if anterior_ok
                           else "bloqueado"),
                "piezas_listas": sum(1 for r in ramas if r["lista"]),
                "piezas_total": len(ramas),
                # Sus encargos, igual que cualquier otra celda: la pantalla los usa
                # para marcar el paso como hecho y para abrir el documento correcto.
                # Sin esto, la tarjeta de confección nunca se pintaba de verde en la
                # orden de subcontratación aunque ya estuviera validada.
                "scos": [sc["name"] for sc in scos_lote
                         if sc["purchase_order"] == parada.po],
                "facturado": bool([sc for sc in scos_lote if sc["purchase_order"] == parada.po]) and all(
                    sc.get("facturado") for sc in scos_lote if sc["purchase_order"] == parada.po),
                "servicio": ", ".join(parada.servicios or []),
                # Aquí se unen las piezas (la primera tarjeta, sea intermedia o final).
                "arma_prenda": i == 0,
                "es_terminal": parada is pt,
            }
            anterior_ok = tarjeta["estado"] == "recibido"
            cadena.append(tarjeta)
        terminal = cadena[-1]
    return ramas, terminal, etapas, cadena


def _parada_stage_ids(doc, parada):
    """stage_id (Etapas Costeo) que caen dentro de las operaciones de esta
    parada -- para saber si un sub-ensamblaje declarado (Costeo Sub
    Ensamblaje.stage_ids) de verdad pasa por aquí (ver
    parada_registrar_entrega)."""
    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import _resolve_production_operations

    out = set()
    for prod in parada.productos:
        etapas_prod = [e for e in doc.tabla_etapas_costeo if e.producto_terminado == prod]
        for op in _resolve_production_operations(etapas_prod, prod):
            if op.op_key in parada.op_keys:
                out |= op.member_stage_keys
    return out


@frappe.whitelist()
def deshacer_encargo(sco: str) -> dict:
    """Deshace un encargo a taller (Subcontracting Order) hecho por error -- p. ej. se
    encargó el corte de una sola pieza cuando convenía encargarlas todas juntas. Sus
    piezas vuelven a quedar "Por encargar" en el tablero (get_lotes_produccion solo
    cuenta los encargos no cancelados).

    Solo mientras NO se haya enviado material (ni, por lo tanto, recibido nada): con el
    envío validado la mercancía ya está con el taller y no se regresa con un clic.
    Lo demás se revierte en orden inverso: recibos y envíos en borrador se borran; al
    final el encargo se cancela -- queda en el historial,
    como todo documento validado (no se borra para no reutilizar su folio, ver
    contabilidad.bloquear_borrado_cancelado) -- o se borra si nunca se validó."""
    requiere_vista("talleres")
    doc = frappe.get_doc("Subcontracting Order", sco)
    if doc.docstatus == 2:
        frappe.throw(_("Este encargo ya está cancelado."))

    # Con material ya en el taller no se deshace desde aquí: sería regresar mercancía
    # que ya salió del almacén con un solo clic. Se cancela el envío a propósito, aparte.
    if frappe.db.exists("Stock Entry", {"subcontracting_order": sco, "docstatus": 1}):
        frappe.throw(_("Ya se le envió material al taller con este encargo; ya no se puede deshacer desde "
                       "Producción. Si de verdad hay que revertirlo, primero cancela el envío."))
    recibos = frappe.get_all(
        "Subcontracting Receipt Item", filters={"subcontracting_order": sco, "docstatus": ["<", 2]},
        fields=["parent", "docstatus"])
    if any(r.docstatus == 1 for r in recibos):
        frappe.throw(_("El taller ya entregó parte de este encargo (hay un recibo validado). "
                       "Para deshacerlo, primero cancela su recibo."))
    for parent in {r.parent for r in recibos}:
        frappe.delete_doc("Subcontracting Receipt", parent, force=True, ignore_permissions=True)

    envios = frappe.get_all("Stock Entry", filters={"subcontracting_order": sco, "docstatus": ["<", 2]},
                            fields=["name", "docstatus"], order_by="creation desc")
    for e in envios:
        se = frappe.get_doc("Stock Entry", e.name)
        if se.docstatus == 1:
            se.flags.ignore_permissions = True
            se.cancel()
        else:
            frappe.delete_doc("Stock Entry", e.name, force=True, ignore_permissions=True)

    doc.reload()
    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        doc.cancel()
        doc.add_comment("Info", _("Encargo deshecho desde Producción por {0}.").format(
            frappe.utils.get_fullname(frappe.session.user)))
    else:
        frappe.delete_doc("Subcontracting Order", sco, force=True, ignore_permissions=True)
    frappe.db.commit()
    return {"ok": True, "envios_revertidos": len(envios), "recibos_borrados": len({r.parent for r in recibos})}


@frappe.whitelist()
def parada_registrar_entrega(plan: str, lote_ref: str, parada_id: str, cantidad: float,
                              referencia: str = None, schedule_date: str = None,
                              sub_ensamblaje: str = None) -> dict:
    """Registra UNA ENTREGA MÁS en una parada de un lote YA abierto -- para cuando
    un taller entrega el trabajo en VARIAS TANDAS ("olas"): cada tanda es un
    sub-ensamblaje físico distinto (puños, mangas, cuellos, espaldas, frentes...)
    que el usuario decide explícitamente NO registrar como Artículo/variante --
    solo se le pone una `referencia` de texto libre para distinguirla a simple
    vista (Subcontracting Order.referencia_entrega, ver patch v0_2_34).

    `sub_ensamblaje`, si se manda, es el `nombre` de una fila YA DECLARADA en
    Costeo Sub Ensamblaje (ver get_flujo_operaciones/guardar_subensamblajes) --
    valida que esa parada esté entre las operaciones que ese sub-ensamblaje
    declaró tocar (ver _parada_stage_ids), usa el nombre como `referencia` si
    no se mandó una aparte, y aplica el tope POR SUB-ENSAMBLAJE de más abajo.
    Sin `sub_ensamblaje` (producto que no declaró ninguno) todo sigue como
    antes: `referencia` es texto libre, sin ese tope extra.

    A diferencia de `lote_abrir` (que crea la PRIMERA entrega de cada parada al
    abrir el lote), esta función se puede llamar cuantas veces haga falta y en
    cualquier momento -- cada llamada crea su PROPIA Subcontracting Order (su
    propio envío, su propio recibo, sin pisar las anteriores; ver
    sub_crear_sco, que ya soporta varias SCO parciales contra la misma OC).

    Cada pieza separable tiene su PROPIO renglón en la OC (ver
    _parada_subensamblajes), con su propio saldo: registrar "Puños" no consume el
    saldo de "Frentes". Por eso ya no hace falta inflar la OC ni ampliarla después
    -- lo que antes obligaba a multiplicar la cantidad por el número de olas, que
    era la raíz del inventario inflado y del costo mal repartido.

    EXCEPCIÓN: una parada TERMINAL (es_terminal -- la que entrega el artículo
    terminado) sí tiene un tope real, y esta función lo hace cumplir: entre
    TODAS sus entregas no puede acumular más piezas que las ya definidas para
    el lote (ver _parada_entregas_registradas) -- no existe una "ola" legítima
    ahí, terminar de más sería un error."""
    requiere_vista("flujo", "talleres")
    if not lote_ref or not parada_id:
        frappe.throw(_("Indica el lote y la parada."))
    cantidad = round(flt(cantidad))
    if cantidad <= 0:
        frappe.throw(_("Indica la cantidad de esta entrega."))

    costeo = frappe.db.get_value("Production Plan", plan, "costeo")
    if not costeo:
        frappe.throw(_("El plan no está ligado a ningún costeo."))
    doc = frappe.get_doc("Costeo", costeo)
    pts = _productos_terminados_de_costeo(costeo)

    # Estructura de paradas. La cantidad en sí no importa aquí (se usa una de
    # referencia para poder resolver el grafo), pero el CONJUNTO DE PRODUCTOS sí:
    # el parada_id es un hash del proveedor y sus piezas, y las piezas dependen de
    # qué productos entran. Resolver con todo el costeo cuando el lote lleva un
    # solo producto daba ids distintos a los de get_lotes_produccion y la pantalla
    # recibía "No se encontró esa parada".
    probe = _productos_del_lote(doc, lote_ref)
    paradas, faltan = _lote_paradas(doc, probe)
    parada = next((p for p in paradas if p.parada_id == parada_id), None)
    if not parada:
        frappe.throw(_("No se encontró esa parada -- puede que el flujo haya cambiado desde que se abrió el lote."))
    if any(fg in faltan for fg in parada.fg_items):
        frappe.throw(_("Esta parada todavía no tiene una orden de compra de maquila validada."))

    # Reparte la cantidad de la entrega entre los productos de la parada, en
    # la misma proporción con la que se resolvió (normalmente un solo
    # producto); el redondeo se ajusta en el primero para que la suma cuadre
    # exacto con lo pedido.
    total_probe = sum(parada.productos.values()) or 1
    cantidades = {prod: round(cantidad * (qty / total_probe)) for prod, qty in parada.productos.items()}
    diff = cantidad - sum(cantidades.values())
    if diff and cantidades:
        primero = next(iter(cantidades))
        cantidades[primero] += diff

    # Sub-ensamblaje declarado (opcional, ver Costeo Sub Ensamblaje): solo tiene
    # sentido en una parada INTERMEDIA -- ahí sí se distingue "esta ola es
    # Puños" de "esta ola es Mangas" (cada una un multiplicador propio de la
    # OC raíz, ver _multiplicador_por_operacion). La parada TERMINAL solo
    # entrega un tipo de cosa (la prenda ya armada, sin importar cuántos
    # sub-ensamblajes distintos se juntaron ahí) -- si de todos modos se manda
    # un nombre ahí, se usa solo como referencia de texto, sin el tope extra
    # (el tope general de la parada terminal, más abajo, ya cubre ese caso).
    # Pieza concreta de esta entrega (opcional). Con el modelo por pieza el nombre
    # ya no es una etiqueta: resuelve a un RENGLÓN REAL de la OC (ver
    # _parada_subensamblajes), y la Subcontracting Order se acota a ese renglón. Por
    # eso ya no hace falta el tope calculado que había aquí (multiplicador x lote
    # nominal): el saldo pendiente de ese renglón es el tope, y lo revisa
    # sub_crear_sco contra ERPNext -- que es la única cifra que no se puede falsear.
    # `sub_ensamblaje` admite UNA pieza o VARIAS (lista, o nombres separados por
    # coma). Un taller puede recibir dos piezas de un jalón y las otras después --
    # el bordado hace las dos mangas ya, y el frente cuando vuelva de reflejante.
    piezas_pedidas = sub_ensamblaje
    if isinstance(piezas_pedidas, str):
        piezas_pedidas = frappe.parse_json(piezas_pedidas) if piezas_pedidas.strip().startswith("[") \
            else [p.strip() for p in piezas_pedidas.split(",")]
    piezas_pedidas = [p for p in (piezas_pedidas or []) if p]

    fg_items_entrega = list(parada.fg_items)
    if piezas_pedidas:
        if parada.es_terminal:
            # La parada terminal entrega un solo tipo de cosa (la prenda armada); el
            # nombre solo sirve de referencia visible.
            if not referencia:
                referencia = ", ".join(piezas_pedidas)
        else:
            separables = _parada_subensamblajes(doc, parada)
            por_nombre = {s.nombre: s for s in separables}
            faltan = [p for p in piezas_pedidas if p not in por_nombre]
            if faltan:
                opciones = ", ".join(por_nombre) or "ninguna"
                frappe.throw(_(
                    '"{0}" no es una pieza que esta parada pueda entregar por separado. '
                    "Opciones: {1}."
                ).format(", ".join(faltan), opciones))
            fg_items_entrega = sorted({fg for p in piezas_pedidas
                                       for fg in por_nombre[p].fg_items})
            if not referencia:
                referencia = ", ".join(piezas_pedidas)
    elif not referencia and not parada.es_terminal:
        # Sin pieza elegida la entrega cubre TODAS las de la parada (lo normal en
        # el corte: del mismo tendido salen las seis). Se le pone una referencia
        # legible para que la lista de entregas no muestre "Sin referencia".
        separables = _parada_subensamblajes(doc, parada)
        if len(separables) > 1:
            referencia = _("Todas las piezas")

    # Tope real: una parada TERMINAL (la que entrega el artículo terminado, ver
    # es_terminal en _lote_paradas) no puede acumular entre TODAS sus entregas
    # más piezas que las ya definidas para este lote -- a diferencia de una
    # parada intermedia (que sí puede recibir varias "olas" de sub-ensamblaje
    # distintas y acumular de más, ver docstring de esta función), aquí no
    # existe una "ola siguiente" legítima: terminar más prendas de las que el
    # lote dice que va a producir sería un error real. "Ya definidas para el
    # lote" = lo que trae su entrega más antigua (normalmente la que crea
    # lote_abrir al abrir el lote con la cantidad total) -- fg_item de una
    # parada terminal es igual al producto terminado (op.is_terminal ->
    # op.output_item = producto_terminado), así que basta comparar por fg.
    if parada.es_terminal:
        registradas = _parada_entregas_registradas(parada.po, lote_ref, parada.fg_items)
        if registradas:
            nominal_por_fg, acumulado_por_fg = {}, {}
            for it in registradas:
                nominal_por_fg.setdefault(it["item_code"], flt(it["qty"]))
                acumulado_por_fg[it["item_code"]] = acumulado_por_fg.get(it["item_code"], 0) + flt(it["qty"])
            excedidos = []
            for fg in parada.fg_items:
                pedido = flt(cantidades.get(_producto_de_fg(fg, pts) or fg, 0))
                if not pedido or fg not in nominal_por_fg:
                    continue
                nominal, ya = nominal_por_fg[fg], acumulado_por_fg.get(fg, 0)
                if ya + pedido > nominal + 0.5:
                    nombre = frappe.db.get_value("Item", fg, "item_name") or fg
                    excedidos.append(
                        _("{0}: ya lleva {1} de {2} piezas ya definidas para este lote -- "
                          "esta entrega dejaría {3}.").format(nombre, cint(ya), cint(nominal), cint(ya + pedido))
                    )
            if excedidos:
                frappe.throw(
                    _("Esta parada es el paso final del flujo (entrega el artículo terminado) -- "
                      "no puede pasar de la cantidad ya definida para el lote:") + "<br>" + "<br>".join(excedidos)
                )

    po_doc = frappe.get_doc("Purchase Order", parada.po)
    saldo_fg = _po_saldo_por_fg(po_doc)
    faltante = {}
    for fg in fg_items_entrega:
        prod = _producto_de_fg(fg, pts)
        necesita = cantidades.get(prod, 0)
        disponible = flt(saldo_fg.get(fg, 0))
        if necesita > disponible + 0.001:
            faltante[fg] = necesita - disponible
    if faltante:
        # ERPNext bloquea cualquier cambio de cantidad en una OC de
        # subcontratación en cuanto tiene una Subcontracting Order (probado en
        # vivo), así que la OC no se puede ampliar in-place. Con el modelo por
        # pieza esto ya casi no debería ocurrir --cada pieza trae su saldo
        # propio, dimensionado a la cantidad real del lote-- pero si alguien
        # pide más de lo encargado hay que decirlo claro, no dejar pasar el
        # ValidationError crudo ("This PO has been fully subcontracted").
        piezas = ", ".join(
            f"{frappe.db.get_value('Item', fg, 'item_name') or fg} (faltan {cint(qty)})"
            for fg, qty in faltante.items()
        )
        frappe.throw(
            _("Esta entrega necesita más piezas de las que la orden de compra de maquila "
              "{0} tiene disponibles todavía: {1}. Ampliar esa orden automáticamente no es "
              "posible con el mecanismo actual -- pídele a quien lleva el sistema que revise "
              "cómo dar de alta la cantidad extra antes de registrar esta entrega.")
            .format(parada.po, piezas)
        )

    r = sub_crear_sco(
        parada.po, cantidades=cantidades, fg_items=fg_items_entrega,
        schedule_date=schedule_date, lote_ref=lote_ref, validar_stock=False,
    )
    # Nace en BORRADOR: se revisa en el paso "Encargo" del taller y se valida ahí
    # ("Validar encargo"); antes se validaba sola y el paso 1 se daba por hecho.
    if referencia:
        frappe.db.set_value("Subcontracting Order", r["sco"], "referencia_entrega", referencia, update_modified=False)

    frappe.db.commit()
    return {"ok": True, "sco": r["sco"], "cantidades": r.get("cantidades"), "referencia": referencia or ""}


@frappe.whitelist()
def sub_enviar_material(sco: str) -> dict:
    """Manda la materia prima al taller y deja listo el recibo: crea la transferencia,
    la VALIDA (el material sale del almacén de verdad) y crea el Subcontracting Receipt
    en BORRADOR, esperando la confirmación de cuánto entregó el taller.

    Junta 4 pasos que no aportaban ningún dato (crear transferencia, validarla, crear
    recibo) en una sola acción con un significado claro: "ya le mandé el material".
    Lo que NO se automatiza es validar el recibo -- ahí sí hay un dato real que sólo
    conoce el usuario (la cantidad entregada, con su merma o rechazo)."""
    requiere_vista("talleres", "envios")
    if frappe.db.get_value("Subcontracting Order", sco, "docstatus") != 1:
        frappe.throw(_("Valida la orden de subcontratación primero."))

    se_name = frappe.db.get_value(
        "Stock Entry", {"subcontracting_order": sco, "purpose": "Send to Subcontractor", "docstatus": 1}, "name"
    )
    ajustado = {}
    if not se_name:
        res = sub_transferir_material(sco)
        se_name = res["stock_entry"]
        ajustado = res.get("ajustado_a_existencia") or {}
        se = frappe.get_doc("Stock Entry", se_name)
        if se.docstatus == 0:
            _exigir_existencia_envio(se)
            se.flags.ignore_permissions = True
            se.submit()

    scr_name = sub_crear_recibo(sco)["scr"]
    frappe.db.commit()
    return {"ok": True, "stock_entry": se_name, "scr": scr_name,
            "ajustado_a_existencia": ajustado}


@frappe.whitelist()
def sub_get_recibo(scr: str) -> dict:
    """Datos del Subcontracting Receipt (almacenes aceptado/rechazado/proveedor + líneas)."""
    doc = frappe.get_doc("Subcontracting Receipt", scr)
    return {
        "name": doc.name,
        "docstatus": doc.docstatus,
        "status": doc.status,
        "set_warehouse": doc.set_warehouse,
        "rejected_warehouse": doc.rejected_warehouse,
        "supplier_warehouse": doc.supplier_warehouse,
        "items": [
            {
                "name": r.name,
                "item_code": r.item_code,
                "item_name": r.item_name,
                "qty": r.qty,
                "rejected_qty": r.get("rejected_qty"),
                "warehouse": r.warehouse,
                "rejected_warehouse": r.get("rejected_warehouse"),
                "stock_uom": r.get("stock_uom"),
            }
            for r in (doc.items or [])
        ],
        "distribute_additional_costs_based_on": doc.get("distribute_additional_costs_based_on") or "Qty",
        "total_additional_costs": doc.get("total_additional_costs"),
        "additional_costs": [
            {"name": r.name, "description": r.description, "amount": flt(r.get("flete_importe_capturado")) or r.amount, "expense_account": r.expense_account,
                 "proveedor_flete": r.get("proveedor_flete"), "poliza_flete": r.get("poliza_flete"),
                 "flete_incluye_iva": cint(r.get("flete_incluye_iva")), "factura_flete": r.get("factura_flete"),
                 "base": flt(r.get("amount"))}
            for r in (doc.get("additional_costs") or [])
        ],
    }


@frappe.whitelist()
def sub_guardar_recibo(scr: str, set_warehouse=None, rejected_warehouse=None, supplier_warehouse=None, items=None,
                        costos=None, distribute_additional_costs_based_on=None) -> dict:
    """Guarda los almacenes, cantidades y costos adicionales (flete de regreso del taller,
    maniobras, etc.) del Subcontracting Receipt en borrador -- se capitalizan al valor
    del producto recibido. Al menos una fila (aunque sea $0) es obligatoria antes de
    validar -- ver validar_envio_capturado_recibo."""
    requiere_vista("talleres", "envios")
    doc = frappe.get_doc("Subcontracting Receipt", scr)
    if doc.docstatus != 0:
        frappe.throw(_("El recibo ya está validado."))

    if set_warehouse:
        doc.set_warehouse = set_warehouse
        for it in doc.items:
            it.warehouse = set_warehouse
    if rejected_warehouse:
        doc.rejected_warehouse = rejected_warehouse
    if supplier_warehouse:
        doc.supplier_warehouse = supplier_warehouse

    if items is not None:
        rows = json.loads(items) if isinstance(items, str) else items
        has_rejected = bool(frappe.get_meta("Subcontracting Receipt Item").get_field("rejected_qty"))
        by_name = {r.get("name"): r for r in rows}
        for it in doc.items:
            r = by_name.get(it.name)
            if not r:
                continue
            if r.get("qty") is not None:
                it.qty = flt(r.get("qty"))
            if has_rejected and r.get("rejected_qty") is not None:
                it.rejected_qty = flt(r.get("rejected_qty"))
            if r.get("warehouse"):
                it.warehouse = r.get("warehouse")
            if r.get("rejected_warehouse"):
                it.rejected_warehouse = r.get("rejected_warehouse")
        _quitar_renglones_en_cero(doc)

    if distribute_additional_costs_based_on and doc.meta.get_field("distribute_additional_costs_based_on"):
        doc.distribute_additional_costs_based_on = distribute_additional_costs_based_on

    if costos is not None:
        rows = json.loads(costos) if isinstance(costos, str) else costos
        doc.set("additional_costs", [])
        for r in rows:
            # OJO: solo se exige description -- amount=0 es una fila VÁLIDA (es
            # justamente "no hubo costo, pero ya se registró") y no debe descartarse
            # como si estuviera vacía, o el candado obligatorio de abajo nunca la vería.
            if not r.get("description"):
                continue
            doc.append("additional_costs", _landed_cost_row(doc.company, r.get("description"), flt(r.get("amount")), r.get("expense_account"), r.get("proveedor_flete"), r.get("flete_incluye_iva")))

    doc.flags.ignore_permissions = True
    doc.save()
    return {"ok": True}


def _dedupe_items_por_proveedor(rows, qty_by_item):
    kept = []
    seen = set()
    for it in rows:
        if it.item_code not in qty_by_item or it.item_code in seen:
            continue
        it.qty = qty_by_item[it.item_code]
        kept.append(it)
        seen.add(it.item_code)
    return kept


@frappe.whitelist()
def mr_crear_rfq(mr: str, supplier: str, items, lote_ref: str = None) -> dict:
    """Crea una Solicitud de Cotización (RFQ) para UN proveedor -- se dispara con su
    propio botón desde la pantalla del lote (no se genera sola al validar la
    solicitud, ni junta a todos los proveedores en un solo documento: cada
    proveedor tiene su RFQ, y sólo se crea cuando el usuario la pide)."""
    requiere_vista("materia")
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 1:
        frappe.throw(_("Valida la solicitud primero."))
    from erpnext.stock.doctype.material_request.material_request import make_request_for_quotation

    rows = json.loads(items) if isinstance(items, str) else items
    qty_by_item = {r.get("item_code"): flt(r.get("qty")) for r in rows if r.get("item_code")}
    if not qty_by_item:
        frappe.throw(_("Indica al menos un material."))

    rfq = make_request_for_quotation(mr)
    rfq.set("items", _dedupe_items_por_proveedor(rfq.items, qty_by_item))
    if not rfq.items:
        frappe.throw(_("Ninguno de los materiales indicados sigue pendiente en la solicitud."))
    rfq.set("suppliers", [])
    rfq.append("suppliers", {"supplier": supplier})
    rfq.flags.ignore_permissions = True
    rfq.flags.ignore_mandatory = True
    rfq.insert()
    if lote_ref and frappe.db.has_column("Request for Quotation", "lote_ref"):
        frappe.db.set_value("Request for Quotation", rfq.name, "lote_ref", lote_ref, update_modified=False)
    if frappe.db.has_column("Request for Quotation", "costeo"):
        frappe.db.set_value("Request for Quotation", rfq.name, "costeo", doc.get("costeo"), update_modified=False)
    return {"ok": True, "rfq": rfq.name}


@frappe.whitelist()
def mr_crear_presupuesto_proveedor(mr: str, supplier: str, items, lote_ref: str = None) -> dict:
    """Crea un Presupuesto de Proveedor (Supplier Quotation) para UN proveedor -- mismo
    criterio que mr_crear_rfq: por su propio botón, un documento por proveedor."""
    requiere_vista("materia")
    doc = frappe.get_doc("Material Request", mr)
    if doc.docstatus != 1:
        frappe.throw(_("Valida la solicitud primero."))
    from erpnext.stock.doctype.material_request.material_request import make_supplier_quotation

    rows = json.loads(items) if isinstance(items, str) else items
    qty_by_item = {r.get("item_code"): flt(r.get("qty")) for r in rows if r.get("item_code")}
    if not qty_by_item:
        frappe.throw(_("Indica al menos un material."))

    sq = make_supplier_quotation(mr)
    sq.set("items", _dedupe_items_por_proveedor(sq.items, qty_by_item))
    if not sq.items:
        frappe.throw(_("Ninguno de los materiales indicados sigue pendiente en la solicitud."))
    sq.supplier = supplier
    sq.flags.ignore_permissions = True
    sq.flags.ignore_mandatory = True
    sq.insert()
    if lote_ref and frappe.db.has_column("Supplier Quotation", "lote_ref"):
        frappe.db.set_value("Supplier Quotation", sq.name, "lote_ref", lote_ref, update_modified=False)
    if frappe.db.has_column("Supplier Quotation", "costeo"):
        frappe.db.set_value("Supplier Quotation", sq.name, "costeo", doc.get("costeo"), update_modified=False)
    return {"ok": True, "supplier_quotation": sq.name}


FLETE_DESCRIPTION = "Flete / Envío"


def _get_shipping_row_amount(doc):
    """Lee el monto de la fila de flete (si existe) de la tabla 'taxes' del documento."""
    for r in (doc.get("taxes") or []):
        if r.description == FLETE_DESCRIPTION:
            return flt(r.tax_amount)
    return 0


def moneda_flete(doc):
    """Moneda en la que se captura el costo de envío: la del transportista (su cuenta
    por pagar) si lo cobra una paquetería externa; si lo cobra el mismo proveedor, la
    del documento (va en su factura)."""
    if doc.get("flete_modo") == "Paquetería externa" and doc.get("flete_proveedor"):
        from erpnext.accounts.party import get_party_account_currency

        return get_party_account_currency("Supplier", doc.flete_proveedor, doc.company) or _moneda_compania(doc.company)
    return doc.get("currency") or _moneda_compania(doc.company)


def _a_moneda_documento(doc, monto, moneda):
    """Un importe en `moneda` expresado en la moneda del documento (pasando por pesos)."""
    mc = _moneda_compania(doc.company)
    actual = doc.get("currency") or mc
    if not flt(monto) or moneda == actual:
        return flt(monto)
    fecha = doc.get("posting_date") or doc.get("transaction_date")
    en_mc = flt(monto) if moneda == mc else flt(monto) * (_tipo_cambio(moneda, mc, fecha) or 1.0)
    return en_mc if actual == mc else en_mc / (flt(doc.get("conversion_rate")) or 1.0)


@frappe.whitelist()
def moneda_de_proveedor(supplier: str, company: str) -> str:
    """Para la pantalla: en qué moneda cobra un proveedor (la de su cuenta por pagar)."""
    from erpnext.accounts.party import get_party_account_currency

    return (get_party_account_currency("Supplier", supplier, company) if supplier and company else None) \
        or (_moneda_compania(company) if company else "MXN")


def _set_purchase_shipping_row(doc, amount, incluye_iva=None):
    """Agrega/edita la fila de flete en 'taxes' (Purchase Taxes and Charges),
    identificándola por su descripción para no duplicarla en guardados sucesivos.
    category='Valuation and Total' -> se suma al total a pagar AL PROVEEDOR y además
    se capitaliza al valor del material recibido (igual que ERPNext lo hace nativamente
    para cualquier Purchase Order/Purchase Receipt con costo de flete).

    OJO: la fila se guarda incluso en $0 -- nunca se elimina sola. "0 porque no hubo
    envío" tiene que quedar registrado como una respuesta explícita, distinta de
    "todavía nadie lo capturó" (sin fila). Eso es justo lo que usa el candado
    obligatorio del recibo -- ver _envio_capturado_taxes / _validar_envio_capturado_recibo."""
    from costeo_yelke.api.fletes import base_sin_iva

    capturado = flt(amount)
    if incluye_iva is None:
        incluye_iva = doc.get("flete_incluye_iva")
    # Paquetería externa: el flete NO va en la factura del proveedor del material (lo
    # cobra el transportista con su propia factura, ver api/fletes.py), solo se suma al
    # costo del inventario -> "Valuation". Si lo cobra el mismo proveedor, va en su
    # factura -> "Valuation and Total", como siempre. Al inventario, la base sin IVA.
    externa = doc.get("flete_modo") == "Paquetería externa"
    amount = base_sin_iva(capturado, cint(incluye_iva)) if externa else capturado
    # Lo capturado va en la moneda de quien cobra el envío (moneda_flete): el
    # transportista en pesos, el recibo en dólares -> el renglón, en dólares.
    if externa:
        amount = _a_moneda_documento(doc, amount, moneda_flete(doc))
    if doc.meta.get_field("flete_importe_capturado"):
        doc.flete_importe_capturado = capturado
    rows = doc.get("taxes") or []
    existing = next((r for r in rows if r.description == FLETE_DESCRIPTION), None)
    account = _default_landed_cost_account(doc.company)
    categoria = "Valuation" if externa else "Valuation and Total"
    if existing:
        existing.tax_amount = amount
        existing.account_head = account
        existing.category = categoria
    else:
        doc.append("taxes", {
            "charge_type": "Actual",
            "account_head": account,
            "description": FLETE_DESCRIPTION,
            "category": categoria,
            "add_deduct_tax": "Add",
            "tax_amount": amount,
        })


def _envio_capturado_taxes(doc):
    return any(r.description == FLETE_DESCRIPTION for r in (doc.get("taxes") or []))


def validar_envio_capturado_recibo(doc, method=None):
    """Hook before_submit (ver hooks.py, doc_events) -- en TODO recibo (materia prima o
    subcontratación) hay que dejar registrado el costo de envío antes de validar,
    aunque sea $0, para no dejarlo pasar en blanco -- sin importar si se llega aquí
    desde el SPA, el escritorio de Frappe o la consola.

    En el Recibo de compra (materia prima) esto es el campo dedicado "Costo de envío"
    (fila de flete en 'taxes', ver _envio_capturado_taxes). En el Recibo de
    subcontratación NO hay un campo aparte -- "Costos adicionales" (additional_costs)
    ya es justo eso (flete, maniobras, etc.), así que ahí basta con exigir que tenga
    AL MENOS una fila capturada (puede ser $0); duplicar un campo de envío aparte solo
    confundía con la misma tabla."""
    # La recepción de SERVICIO que nace de un recibo de taller (ver
    # contabilidad.asegurar_recepcion_servicio) no transporta nada -- el flete de ese
    # trabajo ya se capturó en el propio recibo del taller. Tampoco las devoluciones.
    if doc.get("is_return") or (doc.doctype == "Purchase Receipt" and doc.get("subcontracting_receipt")):
        return
    # Recibo INTERNO entre compañías: el flete no se traslada (se queda en la compañía
    # que compró; compra_intercompania.sin_flete_interno).
    if doc.doctype == "Purchase Receipt" and doc.get("oc_origen"):
        return
    if doc.doctype == "Purchase Receipt":
        capturado = _envio_capturado_taxes(doc)
    elif doc.doctype == "Subcontracting Receipt":
        capturado = bool(doc.get("additional_costs"))
    else:
        return
    if not capturado:
        if doc.doctype == "Purchase Receipt":
            frappe.throw(_("Captura el costo de envío antes de validar el recibo (pon 0 si no hubo)."))
        else:
            frappe.throw(_("Registra al menos un costo adicional antes de validar el recibo (pon 0 si no hubo)."))


# ── Moneda y tipo de cambio de las compras ──────────────────────────────────
# Compras a proveedores en USD (u otra moneda): la orden se captura en la moneda del
# proveedor con un tipo de cambio de REFERENCIA (el del día, editable); el que vale
# para la contabilidad es el de la FACTURA, que se captura a mano (el del DOF de su
# fecha). ERPNext ya lleva todo lo demás (importes en moneda de la compañía, etc.).

def _monedas_activas():
    return frappe.get_all("Currency", filters={"enabled": 1}, fields=["name", "symbol"], order_by="name asc")


def _moneda_compania(company):
    return frappe.get_cached_value("Company", company, "default_currency") if company else None


def _tipo_cambio(moneda, moneda_compania, fecha=None):
    """Tipo de cambio moneda -> moneda de la compañía (registros de Currency Exchange
    o, si está configurado, el proveedor externo de ERPNext). None si no hay."""
    if not moneda or moneda == moneda_compania:
        return 1.0
    try:
        from erpnext.setup.utils import get_exchange_rate
        return flt(get_exchange_rate(moneda, moneda_compania, fecha or nowdate(), "for_buying")) or None
    except Exception:
        return None


@frappe.whitelist()
def tipo_cambio_referencia(moneda: str, company: str, fecha: str = None) -> dict:
    """El tipo de cambio de referencia del sistema para una fecha: registros de
    Currency Exchange o el proveedor configurado en ERPNext (frankfurter.app, el del
    Banco Central Europeo). Es el botón "Usar el del sistema"; capturarlo a mano
    siempre es posible."""
    mc = _moneda_compania(company)
    tc = _tipo_cambio(moneda, mc, fecha)
    return {"tipo_cambio": tc, "de": moneda, "a": mc, "fecha": fecha or nowdate()}


def _aplicar_moneda(doc, moneda, tipo_cambio=None):
    """Cambia la moneda de un documento de compra en borrador conservando su VALOR: los
    precios estaban en la moneda anterior y se reexpresan en la nueva con el tipo de
    cambio (así un precio del costeo en MXN se ve ya en USD y solo se ajusta al del
    proveedor). Sin cambio de moneda, solo actualiza el tipo de cambio si se mandó."""
    mc = _moneda_compania(doc.company)
    if not moneda or not doc.meta.get_field("currency"):
        return
    fecha = doc.get("transaction_date") or doc.get("posting_date")
    if moneda == doc.currency:
        if moneda != mc and flt(tipo_cambio) > 0:
            doc.conversion_rate = flt(tipo_cambio)
        return
    anterior = flt(doc.get("conversion_rate")) or 1.0
    nuevo = 1.0 if moneda == mc else (flt(tipo_cambio) or _tipo_cambio(moneda, mc, fecha))
    if not nuevo:
        frappe.throw(_("No hay tipo de cambio registrado de {0} a {1} para el {2}. Captúralo en el documento.")
                     .format(moneda, mc, formatdate(fecha)))
    doc.currency = moneda
    doc.conversion_rate = nuevo
    for it in doc.get("items") or []:
        for campo in ("rate", "price_list_rate"):
            if it.meta.get_field(campo) and flt(it.get(campo)):
                it.set(campo, flt(it.get(campo)) * anterior / nuevo)
    # Los cargos de importe fijo (el flete) también estaban en la moneda anterior.
    for t in doc.get("taxes") or []:
        if t.get("charge_type") == "Actual" and flt(t.get("tax_amount")):
            t.tax_amount = flt(t.tax_amount) * anterior / nuevo


@frappe.whitelist()
def get_documento_compra(doctype: str, name: str) -> dict:
    """Detalle genérico de un documento de compra (OC / RFQ / Presupuesto de proveedor)."""
    doc = frappe.get_doc(doctype, name)
    meta = doc.meta

    items = []
    for it in doc.get("items") or []:
        items.append({
            "name": it.name,
            "item_code": it.item_code,
            "item_name": it.get("item_name"),
            "qty": it.get("qty"),
            "rate": it.get("rate"),
            "uom": it.get("uom"),
            # Necesario para reconvertir bien al cambiar de UDM otra vez tras recargar
            # -- sin esto, una línea ya convertida a una UDM no-base perdía su factor
            # real y el próximo cambio de UDM partía de 1.0 en vez del correcto.
            "conversion_factor": flt(it.get("conversion_factor")) or 1.0,
            "warehouse": it.get("warehouse"),
            "has_rate": bool(it.meta.get_field("rate")),
            # Maquila por pieza: el panel agrupa los renglones igual que el formato
            # impreso (un renglón por servicio y producto, cobrado por prenda). Sin
            # esto la pantalla muestra una pieza por renglón, casi todas en $0,
            # porque el precio del servicio viaja completo en una sola de ellas.
            "prendas": flt(it.get("prendas")) or 0.0,
            "producto_terminado": it.get("producto_terminado") or "",
            "amount": flt(it.get("amount")),
            # «Enviar a» por renglón (api/envio_oc.py, informativo).
            "enviar_a_taller": it.get("enviar_a_taller") or "",
            "enviar_a_direccion": it.get("enviar_a_direccion") or "",
            "enviar_a_compania": cint(it.get("enviar_a_compania")),
            "forma_envio": it.get("forma_envio") or ("Recolección" if cint(it.get("recoge_compania")) else ""),
            # Pedir hasta 5 % más (api/excedente_oc.py): lo propuesto, en unidades de stock.
            "stock_qty_propuesta": flt(it.get("stock_qty_propuesta")),
            "stock_uom": it.get("stock_uom") or "",
            "paquete": bool(doctype == "Purchase Order" and _es_compra_por_paquete(it.item_code, it.uom)),
            # Recibo: cuánto se puede aceptar todavía de este renglón de la OC (±5 %,
            # contabilidad.validar_recepcion_contra_oc), para avisar EN VIVO en borrador.
            **(_tope_recibo_renglon(doc, it) if doctype == "Purchase Receipt" else {}),
        })

    return {
        "doctype": doctype,
        "name": doc.name,
        "company": doc.get("company") or "",
        "costeo": doc.get("costeo") if meta.get_field("costeo") else None,
        "docstatus": doc.docstatus,
        "status": doc.get("status"),
        "supplier": doc.get("supplier"),
        "transaction_date": str(doc.get("transaction_date") or ""),
        "has_posting_date": bool(meta.get_field("posting_date")),
        "posting_date": str(doc.get("posting_date") or ""),
        "set_warehouse": doc.get("set_warehouse") or "",
        "has_schedule_date": bool(meta.get_field("schedule_date")),
        "schedule_date": str(doc.get("schedule_date") or ""),
        "has_valid_till": bool(meta.get_field("valid_till")),
        "valid_till": str(doc.get("valid_till") or ""),
        "has_payment_terms": bool(meta.get_field("payment_terms_template")),
        "payment_terms_template": doc.get("payment_terms_template") or "",
        "has_tc": bool(meta.get_field("tc_name")),
        "tc_name": doc.get("tc_name") or "",
        "currency": doc.get("currency"),
        "has_currency": doctype in ("Purchase Order", "Supplier Quotation") and bool(meta.get_field("currency")),
        # El recibo hereda la moneda de la orden, pero su tipo de cambio se puede
        # ajustar: con inventario perpetuo es el que valúa la entrada al almacén.
        "edita_tipo_cambio": doctype in ("Purchase Order", "Supplier Quotation", "Purchase Receipt")
                             and bool(meta.get_field("conversion_rate")),
        "company_currency": _moneda_compania(doc.get("company")),
        "conversion_rate": flt(doc.get("conversion_rate")) or 1.0,
        "monedas": _monedas_activas() if doctype in ("Purchase Order", "Supplier Quotation") else [],
        "grand_total": doc.get("grand_total"),
        "net_total": doc.get("net_total"),
        "total_taxes_and_charges": doc.get("total_taxes_and_charges"),
        "sin_alta_sat": cint(frappe.db.get_value("Supplier", doc.get("supplier"), "sin_alta_sat"))
                        if doc.get("supplier") and frappe.db.has_column("Supplier", "sin_alta_sat") else 0,
        "contact_email": doc.get("contact_email") or "",
        "contact_mobile": doc.get("contact_mobile") or "",
        # El costo de envío nunca se conoce todavía al momento de la OC -- se
        # captura hasta el Recibo de compra (materia prima), que es donde de verdad
        # aplica y donde es obligatorio (ver validar_envio_capturado_recibo).
        # shipping_cost=None (no 0) cuando nadie lo ha capturado todavía -- así el SPA
        # puede distinguir "$0 porque no hubo envío" (respuesta explícita) de "campo
        # vacío" (nadie lo llenó), que es justo lo que no se debe dejar pasar.
        "has_shipping": doctype == "Purchase Receipt",
        "shipping_cost": (flt(doc.get("flete_importe_capturado")) or flt(_get_shipping_row_amount(doc)))
                         if _envio_capturado_taxes(doc) else None,
        "flete_modo": doc.get("flete_modo") or "",
        "flete_proveedor": doc.get("flete_proveedor") or "",
        "flete_moneda": moneda_flete(doc) if meta.has_field("flete_modo") else doc.get("currency"),
        "flete_incluye_iva": cint(doc.get("flete_incluye_iva")),
        "flete_cobra_iva": cint(doc.get("flete_cobra_iva")) if meta.has_field("flete_cobra_iva") else 0,
        "factura_flete": doc.get("factura_flete") or "",
        "enviado_el": str(doc.get("enviado_el") or "") if meta.get_field("enviado_el") else "",
        # Doble validación (Enviar -> Revisor -> Aprobador) -- hoy solo Purchase
        # Order (materia prima y subcontratada) tiene estos campos, ver patch
        # v0_2_30. Para el resto, requiere_doble_validacion viene en False y el
        # SPA no muestra el paso de "Revisar".
        "requiere_doble_validacion": meta.has_field("revisado_yelke"),
        "revisado_yelke": bool(doc.get("revisado_yelke")) if meta.has_field("revisado_yelke") else False,
        "revisado_por_yelke": doc.get("revisado_por_yelke") or "",
        "revisado_en_yelke": str(doc.get("revisado_en_yelke") or "") if meta.has_field("revisado_yelke") else "",
        # «Enviar a» (api/envio_oc.py): solo en la OC de materia prima de un costeo.
        "envio_taller": _envio_taller_doc(doc),
        # Consumo por prenda × tallas del lote (api/consumo_oc.py): dato INTERNO para
        # revisar la OC en pantalla; no va en el formato impreso.
        "consumo": _consumo_doc(doc),
        # «Compra con» (api/compra_intercompania.py): compañía con la que se emite la OC.
        "compra_con": _compra_con_doc(doc),
        # Recibo con excedente de más de 5 % (contabilidad.validar_recepcion_contra_oc).
        "reclamacion_proveedor": doc.get("reclamacion_proveedor") or "" if doctype == "Purchase Receipt" else "",
        "devoluciones": (__import__("costeo_yelke.api.tolerancia_recibo", fromlist=["x"]).devoluciones_de(doc.name)
                         if doctype == "Purchase Receipt" and doc.docstatus == 1 else []),
        "is_subcontracted": cint(doc.get("is_subcontracted")),
        "excedente_material": doc.get("excedente_material") or "",
        "enviar_a_taller": doc.get("enviar_a_taller") or "",
        "enviar_a_direccion": doc.get("enviar_a_direccion") or "",
        "items": items,
    }


def _compra_con_doc(doc):
    if doc.doctype != "Purchase Order":
        return None
    from costeo_yelke.api.compra_intercompania import info_compra_con

    return info_compra_con(doc)


def _consumo_doc(doc):
    if doc.doctype != "Purchase Order":
        return []
    from costeo_yelke.api.consumo_oc import consumo_de_oc

    return consumo_de_oc(doc)


def _envio_taller_doc(doc):
    if doc.doctype != "Purchase Order" or not doc.meta.has_field("enviar_a_taller"):
        return None
    from costeo_yelke.api.envio_oc import sugerencia_envio

    return sugerencia_envio(doc)


@frappe.whitelist()
def preview_conversion_uom_oc(item_code: str, qty, conversion_factor_actual, nuevo_uom: str,
                              supplier: str = None, company: str = None, costeo: str = None,
                              conversion_rate=None) -> dict:
    """Recálculo instantáneo (solo lectura, no guarda nada) al cambiar la UDM de una
    línea de OC en el navegador -- para que se vea la cantidad y el precio nuevos
    de inmediato, sin tener que dar clic en Guardar primero. Usa exactamente la
    misma cuenta que guardar_documento_compra (_convertir_uom_compra /
    _precio_para_oc), así que el número que se ve aquí es el mismo que va a quedar
    al guardar de verdad."""
    qty_nueva, factor_nuevo, _stock_uom = _convertir_uom_compra(item_code, qty, conversion_factor_actual, nuevo_uom)
    precio = _precio_para_oc(item_code, supplier, company, costeo=costeo, uom=nuevo_uom) if supplier else None
    if precio is not None and flt(conversion_rate) > 0:
        precio = flt(precio) / flt(conversion_rate)  # OC en dólares: el precio (en pesos) a su tipo de cambio
    return {"qty": qty_nueva, "conversion_factor": factor_nuevo, "rate": precio}


@frappe.whitelist()
def guardar_documento_compra(doctype: str, name: str, schedule_date=None, valid_till=None,
                             transaction_date=None, posting_date=None, payment_terms_template=None,
                             tc_name=None, items=None, shipping_cost=None, supplier=None,
                             currency=None, conversion_rate=None, flete_modo=None, flete_proveedor=None,
                             flete_incluye_iva=None, flete_cobra_iva=None, enviar_a_taller=None,
                             enviar_a_direccion=None) -> dict:
    """Guarda ediciones de un documento de compra en borrador.

    La UDM de línea, y el proveedor del documento completo, solo se pueden cambiar en la
    Orden de Compra (no en RFQ, Presupuesto de proveedor ni Recibo) -- es el punto donde
    puede hacer falta cambiar de proveedor sobre la marcha (ej. el proveedor del lote 2
    no tiene material) y ese proveedor nuevo puede vender en una unidad distinta a la que
    se costeó o a la que trae la Solicitud de Material. A diferencia de
    guardar_solicitud_material, aquí SÍ se permite cambiar a cualquier UDM del catálogo,
    exista o no ya una conversión dada de alta para el artículo -- si existe, se usa esa;
    si no, el factor de conversión se deja en 1 (igual que ERPNext nativo) para que se
    pueda ajustar a mano.

    Al cambiar la UDM de una línea, o el proveedor del documento, la cantidad y el precio
    que traía la línea ya no aplican tal cual (ver _precio_para_oc): la cantidad se
    reconvierte para conservar la misma cantidad REAL de material (en stock_uom), y el
    precio se recalcula solo -- sigue editable a mano después de guardar."""
    requiere_vista(*_vistas_de_documento(doctype, name))
    doc = frappe.get_doc(doctype, name)
    if doc.docstatus != 0:
        frappe.throw(_("El documento ya está validado; no se puede editar."))
    meta = doc.meta

    if transaction_date and meta.get_field("transaction_date"):
        doc.transaction_date = transaction_date
    if posting_date and meta.get_field("posting_date"):
        doc.posting_date = posting_date
    if schedule_date and meta.get_field("schedule_date"):
        doc.schedule_date = schedule_date
        # Y a CADA RENGLÓN. Sin esto la fecha capturada se perdía en silencio:
        # ERPNext, al validar, reemplaza la del encabezado por la más temprana de
        # los renglones (validate_schedule_date en buying_controller), así que
        # cambiarla arriba no servía de nada -- volvía sola a la anterior.
        # La pantalla solo ofrece la fecha del documento completo (no una por
        # renglón), así que aplicarla a todos es justo lo que la persona pidió.
        for _it in (doc.get("items") or []):
            if _it.meta.get_field("schedule_date"):
                _it.schedule_date = schedule_date
    if valid_till and meta.get_field("valid_till"):
        doc.valid_till = valid_till
    if meta.get_field("payment_terms_template"):
        _poner_plantilla_pago(doc, payment_terms_template)
    if meta.get_field("tc_name"):
        doc.tc_name = tc_name or None
        if meta.get_field("terms"):
            doc.terms = resolver_terminos(tc_name)

    # «Enviar a» por renglón (api/envio_oc.py): viene en cada renglón de ``items``;
    # la llave ausente = no se tocó, vacío = se manda a Yelke. Abajo, en el ciclo
    # de renglones. Los parámetros del encabezado quedan por compatibilidad.
    if doctype == "Purchase Order" and enviar_a_taller is not None and not items:
        from costeo_yelke.api.envio_oc import aplicar_envio

        aplicar_envio(doc, enviar_a_taller, enviar_a_direccion)

    supplier_changed = False
    if doctype == "Purchase Order" and supplier and supplier != doc.supplier:
        if not frappe.db.exists("Supplier", supplier):
            frappe.throw(_("Proveedor {0} no existe.").format(supplier))
        doc.supplier = supplier
        supplier_changed = True

    # ver overrides/purchase_order.py -- el vínculo con material_request/
    # material_request_item de cada línea se preserva solo (nunca se toca aquí, no se
    # reconstruyen los renglones desde cero como hacía purchase_order_api antes del fix).
    costeo = doc.get("costeo") if doctype == "Purchase Order" and meta.get_field("costeo") else None

    if items:
        rows = json.loads(items) if isinstance(items, str) else items
        by_name = {r.get("name"): r for r in rows if r.get("name")}
        for it in doc.get("items") or []:
            r = by_name.get(it.name)
            if not r:
                continue
            if doctype == "Purchase Order" and "enviar_a_taller" in r and it.meta.has_field("enviar_a_taller"):
                from costeo_yelke.api.envio_oc import aplicar_envio_renglon

                aplicar_envio_renglon(doc, it, r.get("enviar_a_taller"), r.get("enviar_a_direccion"),
                                      r.get("enviar_a_compania"), r.get("forma_envio"))
            uom_changed = False
            nuevo_uom = r.get("uom")
            qty_navegador = r.get("qty")
            factor_navegador = r.get("conversion_factor")
            if doctype == "Purchase Order" and nuevo_uom and it.meta.get_field("uom") and nuevo_uom != it.uom:
                uom_changed = True
                if qty_navegador is not None and factor_navegador is not None:
                    # El navegador YA hizo la conversión completa antes de mandarla (ver
                    # preview_conversion_uom_oc / onUomChange en PurchaseDocPanel.vue -- el
                    # recálculo instantáneo al cambiar de UDM) -- qty/conversion_factor que
                    # llegan aquí YA son el resultado final, no hay que volver a convertirlos.
                    # Si se corriera _convertir_uom_compra otra vez sobre una qty que ya venía
                    # convertida, la conversión se aplicaría DOS veces -- bug real, encontrado
                    # en vivo: 3688.1 Metro -> 1 Rollo -> al volver a Metro, en vez de 3688.1
                    # salió 39,690,000 (multiplicó el factor de conversión dos veces).
                    it.qty = flt(qty_navegador)
                    it.conversion_factor = flt(factor_navegador) or 1.0
                else:
                    # Respaldo: quien llama no mandó conversion_factor (ej. una integración
                    # que no pasa por el navegador) -- se calcula aquí, como antes de que
                    # existiera el recálculo instantáneo. stock_uom real del artículo
                    # (catálogo) -- NO el que trae el renglón, que puede venir "congelado" a
                    # la UDM con la que se armó la Solicitud de Material (ver
                    # _make_supplier_purchase_order en overrides/material_request.py).
                    qty_nueva, factor_nuevo, stock_uom_real = _convertir_uom_compra(
                        it.item_code, it.qty, it.conversion_factor, nuevo_uom
                    )
                    it.qty = qty_nueva
                    it.conversion_factor = factor_nuevo
                    if it.meta.get_field("stock_uom"):
                        it.stock_uom = stock_uom_real
                it.uom = nuevo_uom
                if it.meta.get_field("stock_uom") and not it.get("stock_uom"):
                    it.stock_uom = frappe.db.get_value("Item", it.item_code, "stock_uom")
            elif qty_navegador is not None:
                it.qty = flt(qty_navegador)

            if r.get("rate") is not None and it.meta.get_field("rate"):
                it.rate = flt(r.get("rate"))
            if doctype == "Purchase Order" and (uom_changed or supplier_changed):
                precio = _precio_para_oc(it.item_code, doc.supplier, doc.company, costeo=costeo, uom=it.uom)
                if precio is not None:
                    # el precio de referencia está en moneda de la compañía
                    it.rate = flt(precio) / (flt(doc.get("conversion_rate")) or 1.0)
            # Red de seguridad: no se puede pedir una fracción de paquete completo
            # (Mazo/Gruesa/Pieza...) -- normalmente ya llega entero desde mr_crear_oc,
            # pero un cambio de UDM o una captura a mano podrían dejarlo fraccionado.
            if doctype == "Purchase Order" and _es_compra_por_paquete(it.item_code, it.uom):
                qty_entera = math.ceil(flt(it.qty) - 1e-6)
                if abs(qty_entera - flt(it.qty)) > 1e-6:
                    it.qty = qty_entera

    if doctype == "Purchase Receipt" and items:
        _quitar_renglones_en_cero(doc)

    # Moneda del proveedor (USD…) y su tipo de cambio de referencia -- solo en la
    # orden y el presupuesto; el recibo y la factura la heredan de la orden.
    if doctype in ("Purchase Order", "Supplier Quotation") and (currency or conversion_rate):
        _aplicar_moneda(doc, currency or doc.currency, conversion_rate)
    elif doctype == "Purchase Receipt" and conversion_rate:
        _aplicar_moneda(doc, doc.currency, conversion_rate)  # solo el tipo de cambio

    if doctype == "Purchase Order":
        _validar_sobrecompra_contra_solicitud(doc)

    # Quién cobra el envío: el mismo proveedor (en su factura) o una paquetería externa
    # (su propia factura con IVA y retención, ver api/fletes.py).
    if doctype in ("Purchase Order", "Purchase Receipt") and meta.get_field("flete_modo"):
        if flete_modo is not None:
            doc.flete_modo = flete_modo or None
        if flete_proveedor is not None:
            doc.flete_proveedor = flete_proveedor or None
        if flete_incluye_iva is not None:
            doc.flete_incluye_iva = 1 if cint(flete_incluye_iva) else 0
        # IVA del flete del mismo proveedor (fletes.ajustar_iva_flete, al guardar).
        if flete_cobra_iva is not None and meta.get_field("flete_cobra_iva"):
            doc.flete_cobra_iva = 1 if cint(flete_cobra_iva) else 0
        if doc.flete_modo != "Paquetería externa":
            doc.flete_proveedor = None
    if doctype in ("Purchase Order", "Purchase Receipt") and shipping_cost is not None and meta.get_field("taxes"):
        _set_purchase_shipping_row(doc, shipping_cost)

    doc.flags.ignore_permissions = True
    doc.save()
    return {"name": doc.name}


def _validar_sobrecompra_contra_solicitud(doc):
    """Deja comprar de más SOLO si todavía hay prendas por hacer.

    Comprar en paquete completo obliga a pasarse: si el proveedor vende la tela en
    rollos de 100 m y el lote necesita 29, hay que pedir el rollo. Eso está bien
    mientras ese excedente lo vaya a consumir un lote posterior -- entra a tu propio
    almacén de materia prima (el stock siempre se lleva en la UDM base, así que un
    rollo son 100 metros sueltos) y se usa después.

    Lo que NO tiene sentido es comprar un rollo cuando ya no queda nada pendiente en
    todo el proyecto. Por eso el límite se mide contra la solicitud COMPLETA (todos
    sus lotes) y no contra el renglón, que es lo único que mira ERPNext: su chequeo
    por renglón es demasiado estrecho para el paquete completo, y por eso se relaja
    con el rol nativo (ver patch v0_2_42). Éste lo reemplaza siendo más fino.

    Se compara en unidades de STOCK (stock_qty), que es donde rollo y metro son
    comparables."""
    por_mr = {}
    for it in (doc.get("items") or []):
        if not it.get("material_request"):
            continue
        stock_qty = flt(it.get("stock_qty")) or flt(it.qty) * (flt(it.conversion_factor) or 1)
        por_mr.setdefault((it.material_request, it.item_code), 0.0)
        por_mr[(it.material_request, it.item_code)] += stock_qty

    for (mr, item_code), pedido in por_mr.items():
        # Lo que pide la solicitud completa para ese material, sumando sus lotes.
        # EN UNIDADES DE STOCK, igual que `pedido` y `comprometido`: la solicitud se
        # captura en la UDM de COMPRA (el botón se pide en Mazo, 1 = 1,728 piezas), así
        # que sumar su `qty` tal cual comparaba 8 Mazo contra 6,912 piezas y daba
        # "cubierta por completo" en cuanto existía UNA orden. Pasa con cualquier
        # material cuyo factor de conversión no sea 1 (botones por mazo, tela por rollo).
        total_solicitado = sum(
            flt(r.stock_qty) or flt(r.qty) * (flt(r.conversion_factor) or 1)
            for r in frappe.get_all(
                "Material Request Item", filters={"parent": mr, "item_code": item_code},
                fields=["qty", "conversion_factor", "stock_qty"]))
        # Lo ya comprometido por OTRAS órdenes vivas contra la misma solicitud.
        comprometido = 0.0
        for r in frappe.get_all(
                "Purchase Order Item",
                filters={"material_request": mr, "item_code": item_code, "docstatus": ["<", 2]},
                fields=["parent", "qty", "conversion_factor", "stock_qty"]):
            if r.parent == doc.name:
                continue
            comprometido += flt(r.stock_qty) or flt(r.qty) * (flt(r.conversion_factor) or 1)

        pendiente = total_solicitado - comprometido
        if pendiente <= 0.0001:
            uom = frappe.db.get_value("Item", item_code, "stock_uom") or ""
            frappe.throw(_(
                "{0}: la solicitud {1} ya está cubierta por completo ({2} {3} entre todas "
                "sus órdenes de compra). No queda nada por producir que justifique comprar "
                "más -- si de verdad necesitas material extra, hazlo con una compra aparte, "
                "no contra esta solicitud."
            ).format(item_code, mr, round(total_solicitado, 3), uom))


@frappe.whitelist()
def plan_dividir_lotes(plan: str, item_code: str, lotes) -> dict:
    """Divide la cantidad planificada de un producto del plan en varios lotes
    (cantidad + fecha), para poder generar Órdenes de Trabajo escalonadas.

    `lotes` es una lista de dicts {"qty": float, "planned_start_date": "YYYY-MM-DD"}.
    La suma de los lotes debe igualar la cantidad ya planificada para el producto
    (ERPNext genera una Work Order por cada fecha distinta al crear las órdenes).
    """
    if isinstance(lotes, str):
        lotes = frappe.parse_json(lotes)
    if not lotes:
        frappe.throw(_("Indica al menos un lote."))

    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 0:
        frappe.throw(_("El plan ya está validado."))

    existing = [r for r in pp.get("po_items") or [] if r.item_code == item_code]
    if not existing:
        frappe.throw(_("El producto {0} no está en el plan.").format(item_code))

    total_actual = sum(flt(r.planned_qty) for r in existing)
    total_lotes = sum(flt(l.get("qty")) for l in lotes)
    if abs(total_lotes - total_actual) > 0.001:
        frappe.throw(_(
            "La suma de los lotes ({0}) debe ser igual a la cantidad planificada ({1})."
        ).format(total_lotes, total_actual))

    template = existing[0]
    keep = {
        "item_code":   template.item_code,
        "bom_no":      template.bom_no,
        "warehouse":   template.warehouse,
        "sales_order": template.sales_order,
        "sales_order_item": template.sales_order_item,
        "description": template.description,
        "stock_uom":   template.stock_uom,
    }
    pp.set("po_items", [r for r in pp.get("po_items") or [] if r.item_code != item_code])
    for lote in lotes:
        row = dict(keep)
        row["planned_qty"] = flt(lote.get("qty"))
        row["planned_start_date"] = lote.get("planned_start_date") or None
        pp.append("po_items", row)

    pp.flags.ignore_permissions = True
    pp.flags.ignore_mandatory = True
    pp.save()
    frappe.db.commit()
    return {
        "name": pp.name,
        "po_items": [{"item_code": r.item_code, "planned_qty": r.planned_qty, "bom_no": r.bom_no,
                      "planned_start_date": r.planned_start_date, "sales_order": r.sales_order}
                     for r in pp.get("po_items") or []],
    }


@frappe.whitelist()
def plan_crear_ordenes_trabajo(plan: str) -> dict:
    """Crea las Órdenes de Trabajo DESDE el plan (nativo, quedan asociadas)."""
    requiere_vista("preparacion")
    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 1:
        frappe.throw(_("Valida el plan primero."))
    pp.make_work_order()
    wos = frappe.get_all("Work Order", filters={"production_plan": plan}, pluck="name")
    return {"ok": True, "work_orders": wos}


@frappe.whitelist()
def plan_crear_subcontratacion(plan: str) -> dict:
    """Crea las OC de subcontratación por ETAPA (misma lógica del costeo, se conserva)
    y las liga al Production Plan a nivel de línea (production_plan + sub-assembly).

    La cantidad de cada etapa sale de los po_items DEL PLAN, no del costeo completo --
    el plan ya está ligado a una OV específica (desbloquear_plan_produccion lo construye
    con get_items_from='Sales Order'), así que sus po_items ya traen la cantidad
    correcta de ESA orden (puede ser distinta a la del costeo si es una réplica con otra
    cantidad). Las OC creadas quedan etiquetadas con esa misma OV (sales_order nativo en
    Purchase Order Item) para poder filtrarlas después por OV."""
    requiere_vista("preparacion")
    pp = frappe.get_doc("Production Plan", plan)
    if pp.docstatus != 1:
        frappe.throw(_("Valida el plan primero."))
    costeo = pp.get("costeo")
    if not costeo:
        frappe.throw(_("El plan no está ligado a un costeo."))

    from costeo_yelke.costeo_yelke.doctype.costeo.costeo import (
        _build_stage_subcontracting_rows,
        _create_subcontracting_pos_from_stages,
    )
    doc = frappe.get_doc("Costeo", costeo)
    source = doc.as_dict()

    sales_order = pp.sales_orders[0].sales_order if pp.get("sales_orders") else None
    qty_map_override = None
    if pp.get("po_items"):
        qty_map_override = {}
        for r in pp.get("po_items"):
            if r.item_code:
                qty_map_override[r.item_code] = qty_map_override.get(r.item_code, 0) + flt(r.planned_qty)

    # Las OC de maquila se crean DE UNA VEZ, todas las etapas de un golpe. Volver a
    # llamar aquí no agrega nada: genera un juego completo encima del que ya existe
    # y duplica el compromiso con los talleres (pasó el 2026-09-30: dos juegos
    # validados, $1,245,416 comprometidos en vez de $622,708). Como el botón del
    # SPA sigue disponible después de crearlas, el candado va aquí.
    ya = frappe.get_all(
        "Purchase Order",
        filters={"is_subcontracted": 1, "docstatus": ["<", 2], "costeo": costeo},
        pluck="name",
    )
    if ya:
        frappe.throw(_(
            "Este costeo ya tiene {0} orden(es) de compra de subcontratación: {1}. "
            "Si necesitas rehacerlas, cancela primero las que ya existen -- crear "
            "otras encima duplicaría lo que se les debe a los talleres."
        ).format(len(ya), ", ".join(sorted(ya))))

    stage_rows = _build_stage_subcontracting_rows(source, qty_map_override=qty_map_override)
    if not stage_rows:
        frappe.throw(_(
            "No hay etapas de subcontratación con proveedor y servicio. "
            "Configúralas en 'Etapas de Manufactura'."
        ))

    result = _create_subcontracting_pos_from_stages(source, stage_rows, sales_order=sales_order)
    po_names = result.get("purchase_orders", [])

    # Mapa production_item -> nombre de la fila sub_assembly_item del plan
    sub_map = {}
    for r in pp.get("sub_assembly_items") or []:
        if r.production_item and r.production_item not in sub_map:
            sub_map[r.production_item] = r.name

    for po_name in po_names:
        items = frappe.get_all("Purchase Order Item", filters={"parent": po_name},
                               fields=["name", "fg_item"])
        for it in items:
            frappe.db.set_value("Purchase Order Item", it.name, "production_plan", plan,
                                update_modified=False)
            if it.fg_item and sub_map.get(it.fg_item):
                frappe.db.set_value("Purchase Order Item", it.name,
                                    "production_plan_sub_assembly_item", sub_map[it.fg_item],
                                    update_modified=False)
        if frappe.db.has_column("Purchase Order", "costeo"):
            frappe.db.set_value("Purchase Order", po_name, "costeo", costeo, update_modified=False)

    frappe.db.commit()
    return {"ok": True, "purchase_orders": po_names}


def _operacion_reporte(costeo, so_name, dn_names, si, po_names):
    """Tiempos y dinero pendiente del pedido, para los indicadores del reporte:
    entrega contra la fecha comprometida en la OV, lo que falta cobrarle al cliente y
    lo que falta pagarles a proveedores, talleres y transportistas de este costeo."""
    so = frappe.db.get_value("Sales Order", so_name, ["transaction_date", "delivery_date"], as_dict=True) \
        if so_name else None
    fechas = [getdate(f) for f in frappe.get_all("Delivery Note", filters={"name": ["in", dn_names or [""]],
                                                                          "docstatus": 1}, pluck="posting_date")]
    ultima = max(fechas) if fechas else None
    dias = (ultima - getdate(so.transaction_date)).days if (so and ultima) else None
    atraso = (ultima - getdate(so.delivery_date)).days if (so and so.delivery_date and ultima) else None
    cobro = frappe.db.get_value("Sales Invoice", si.name, ["outstanding_amount", "due_date", "posting_date"],
                                as_dict=True) if si else None
    pinvs = set(frappe.db.sql_list(
        """select distinct pii.parent from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi
           on pi.name = pii.parent where pi.docstatus = 1 and pii.purchase_order in %(pos)s""",
        {"pos": po_names or [""]})) if po_names else set()
    if frappe.db.has_column("Purchase Invoice", "flete_costeo"):
        pinvs |= set(frappe.get_all("Purchase Invoice", filters={"flete_costeo": costeo, "docstatus": 1}, pluck="name"))
    por_pagar = flt(sum(flt(x) for x in frappe.get_all("Purchase Invoice", filters={"name": ["in", list(pinvs) or [""]]},
                                                       pluck="outstanding_amount")))
    return {
        "fecha_ov": so.transaction_date if so else None, "fecha_compromiso": so.delivery_date if so else None,
        "ultima_remision": ultima, "dias_entrega": dias, "dias_atraso": atraso, "remisiones": len(fechas),
        "fecha_factura": cobro.posting_date if cobro else None,
        "por_cobrar": flt(cobro.outstanding_amount) if cobro else 0.0, "vence_cobro": cobro.due_date if cobro else None,
        "por_pagar": round(por_pagar, 2), "facturas_compra": len(pinvs),
    }


def _resumen_reporte(mat_est, mat_real, serv_est, serv_real, mat_pos, sub_pos):
    """Comparativo por material y por servicio para el reporte final, en unidades que
    se puedan comparar.

    Material, todo en la unidad de inventario (metro, pieza): lo planeado (consumo
    del costeo x prendas), lo comprado (recibos) con su precio real (lo facturado
    entre lo recibido), lo consumido por los talleres y lo que sobró. La diferencia
    contra el plan se parte en dos: por PRECIO (pagamos distinto por unidad) y por
    CONSUMO (se usó más o menos de lo planeado, a precio del plan).

    Servicio, por servicio y taller: lo estimado contra lo facturado o recibido."""
    materiales = {}
    for m in mat_est:
        r = materiales.setdefault(m["item"], {"item_code": m["item"], "plan_qty": 0.0, "plan_importe": 0.0,
                                              "proveedores_plan": set()})
        # Consumo por prenda x prendas, a su precio: exacto (el total por prenda del
        # costeo viene redondeado a centavos y no sirve para sacar cantidades).
        q = flt(m["cantidad"]) * flt(m.get("qty_producto") or 0)
        r["plan_qty"] += q
        r["plan_importe"] += q * flt(m["precio_unitario"])
        if m.get("proveedor"):
            r["proveedores_plan"].add(m["proveedor"])
    comprado_importe, proveedores_real = {}, {}
    for m in mat_real:
        comprado_importe[m["item_code"]] = comprado_importe.get(m["item_code"], 0.0) + flt(m["amount"])
        proveedores_real.setdefault(m["item_code"], set()).add(m.get("proveedor") or "")
    comprado_qty = {}
    if mat_pos:
        for r in frappe.get_all("Purchase Receipt Item", filters={"purchase_order": ["in", mat_pos], "docstatus": 1},
                                fields=["item_code", "stock_qty"]):
            comprado_qty[r.item_code] = comprado_qty.get(r.item_code, 0.0) + flt(r.stock_qty)
    consumido = {}
    if sub_pos:
        scrs = list(dict.fromkeys(frappe.get_all("Subcontracting Receipt Item",
                                                 filters={"purchase_order": ["in", sub_pos], "docstatus": 1},
                                                 pluck="parent")))
        for r in frappe.get_all("Subcontracting Receipt Supplied Item", filters={"parent": ["in", scrs or [""]],
                                                                                "docstatus": 1},
                                fields=["rm_item_code", "consumed_qty"]):
            consumido[r.rm_item_code] = consumido.get(r.rm_item_code, 0.0) + flt(r.consumed_qty)
    salida = []
    for code in list(materiales) + [c for c in comprado_importe if c not in materiales]:
        r = materiales.get(code) or {"item_code": code, "plan_qty": 0.0, "plan_importe": 0.0, "proveedores_plan": set()}
        qty_c, imp_c, cons = comprado_qty.get(code, 0.0), comprado_importe.get(code, 0.0), consumido.get(code, 0.0)
        precio_plan = (r["plan_importe"] / r["plan_qty"]) if r["plan_qty"] else 0.0
        precio_real = (imp_c / qty_c) if qty_c else 0.0
        info = frappe.db.get_value("Item", code, ["item_name", "stock_uom"], as_dict=True) or {}
        salida.append({
            "item_code": code, "item_name": info.get("item_name") or code, "uom": info.get("stock_uom") or "",
            "proveedor_plan": ", ".join(sorted(frappe.db.get_value("Supplier", x, "supplier_name") or x
                                               for x in r["proveedores_plan"])),
            "proveedor_real": ", ".join(sorted(x for x in proveedores_real.get(code, set()) if x)),
            "plan_qty": round(r["plan_qty"], 4), "precio_plan": precio_plan, "plan_importe": round(r["plan_importe"], 2),
            "comprado_qty": round(qty_c, 4), "precio_real": precio_real, "comprado_importe": round(imp_c, 2),
            "consumido_qty": round(cons, 4), "sobrante_qty": round(max(qty_c - cons, 0.0), 4),
            "efecto_precio": round((precio_real - precio_plan) * cons, 2) if qty_c and precio_plan else 0.0,
            "efecto_consumo": round((cons - r["plan_qty"]) * precio_plan, 2) if precio_plan else 0.0,
        })

    servicios = {}
    for e in serv_est:
        k = (e["servicio"], e.get("proveedor") or "")
        r = servicios.setdefault(k, {"servicio": e["servicio"], "supplier": k[1], "estimado": 0.0, "real": 0.0, "qty": 0.0})
        r["estimado"] += flt(e["total_proyecto"])
    for e in serv_real:
        k = (e["item_code"], e.get("supplier") or "")
        r = servicios.setdefault(k, {"servicio": e["item_code"], "supplier": k[1], "estimado": 0.0, "real": 0.0, "qty": 0.0})
        r["real"] += flt(e["amount"])
        # Las piezas que no cargan el precio (ver precio-pieza-portadora) van en $0: no
        # cuentan como prendas.
        if flt(e["amount"]):
            r["qty"] += flt(e["qty"])
    for r in servicios.values():
        r["servicio_nombre"] = frappe.db.get_value("Item", r["servicio"], "item_name") or r["servicio"]
        r["proveedor"] = (frappe.db.get_value("Supplier", r["supplier"], "supplier_name") or r["supplier"]) if r["supplier"] else ""
        r["estimado"], r["real"] = round(r["estimado"], 2), round(r["real"], 2)
    return {"materiales": salida, "servicios": sorted(servicios.values(), key=lambda x: -max(x["estimado"], x["real"]))}


@frappe.whitelist()
def get_reporte_final(costeo: str, sales_order: str = None) -> dict:
    """Reporte final del costeo: compara lo ESTIMADO (capturado en el paso 'Costear',
    guardado en Costeo Producto/Costeo Producto Detalle/Etapas Costeo) contra lo REAL,
    tomando los montos de los documentos ya VALIDADOS de todo el proceso -- compra de
    materia prima (+ su flete), subcontratación (servicio + flete de ida al taller +
    flete de regreso), flete de entrega al cliente, y la factura de venta real.

    ``sales_order``, si se manda, es la OV activa elegida en el SPA -- el reporte se
    calcula SOLO para esa OV: las cantidades del estimado se toman de SUS líneas (no del
    total histórico del costeo, que puede diferir si esta OV es una réplica con otra
    cantidad) y el lado real (OC de materiales/maquila, remisiones, factura) se filtra a
    los documentos ligados a esa OV. Sin ``sales_order`` cae al comportamiento anterior
    (todo el costeo junto), para costeos con una sola OV.

    Todo se calcula SIN IVA: se usan siempre net_total / item.amount (nunca grand_total),
    igual que el costeo interno nunca ha manejado IVA. Los documentos de flete (fila
    'Flete / Envío' en OC, 'Costos adicionales' en SCO/transferencia/recibo, flete_costo
    en remisión) tampoco llevan IVA -- son montos capturados directos, sin impuesto.

    Sólo cuenta como REAL lo que ya está validado (docstatus=1); lo que sigue en
    borrador se reporta aparte en 'pendientes' para que quede claro que el número
    todavía puede moverse."""
    doc = frappe.get_doc("Costeo", costeo)
    company = doc.compañia

    # El plan se compara POR PIEZA: costo y precio unitario de cada producto del costeo
    # x las piezas reales. Las cantidades cambian siempre (el cliente pide 1000 en vez de
    # 100, las tallas extra salen del total, se entrega de menos), así que el total del
    # costeo no sirve de referencia; lo que se compara es el costeo de una pieza.
    # Piezas: las ENTREGADAS cuando la OV ya terminó de entregarse (o se cerró); antes,
    # las de la OV; sin OV, las del costeo (comportamiento previo).
    base_cantidades = "costeo"
    if sales_order:
        # Un producto con tallas extra trae VARIOS renglones del mismo artículo: se suman
        # (antes el último sobrescribía a los demás).
        qty_por_producto = {}
        for r in frappe.get_all("Sales Order Item", filters={"parent": sales_order}, fields=["item_code", "qty"]):
            if r.item_code:
                qty_por_producto[r.item_code] = qty_por_producto.get(r.item_code, 0) + flt(r.qty)
        base_cantidades = "orden_venta"
        so_estado = frappe.db.get_value("Sales Order", sales_order, ["status", "per_delivered"], as_dict=True) or {}
        if flt(so_estado.get("per_delivered")) >= 100 or so_estado.get("status") in ("Completed", "Closed"):
            entregado = {}
            for r in frappe.get_all("Delivery Note Item", filters={"against_sales_order": sales_order, "docstatus": 1},
                                    fields=["item_code", "qty"]):
                entregado[r.item_code] = entregado.get(r.item_code, 0) + flt(r.qty)
            if entregado:
                qty_por_producto = {k: entregado.get(k, 0) for k in qty_por_producto}
                base_cantidades = "entregado"
    else:
        qty_por_producto = {p.finished_item: flt(p.qty) for p in doc.costeo_producto}

    # ── ESTIMADO (ya calculado y guardado en el paso Costear) ──────────────────
    productos = []
    est_costo_total = 0.0
    est_venta_total = 0.0
    est_overhead_total = 0.0
    for p in doc.costeo_producto:
        if sales_order and p.finished_item not in qty_por_producto:
            continue  # este producto del costeo no forma parte de la OV activa
        qty = qty_por_producto.get(p.finished_item, flt(p.qty))
        costo_u = flt(p.total_unit_cost)
        venta_u = flt(p.unit_sales_price)
        # total_sales_price ya guardado es exacto cuando la cantidad coincide con la del
        # costeo; si la OV activa tiene otra cantidad (réplica), se recalcula proporcional.
        if abs(qty - flt(p.qty)) < 0.001:
            venta_total_row = flt(p.total_sales_price) or (venta_u * qty)
        else:
            venta_total_row = venta_u * qty
        costo_total_row = costo_u * qty
        est_costo_total += costo_total_row
        est_venta_total += venta_total_row
        est_overhead_total += flt(p.overhead_amt) * qty
        productos.append({
            "finished_item": p.finished_item, "qty": qty,
            "material_cost_unit": flt(p.material_cost), "services_cost_unit": flt(p.services_cost),
            "shipping_cost_unit": flt(p.shipping_cost), "overhead_amt_unit": flt(p.overhead_amt),
            "overhead_pct": flt(p.overhead_pct),
            "total_unit_cost": costo_u, "unit_sales_price": venta_u, "margin_pct": flt(p.margin_pct),
            "costo_total": costo_total_row, "venta_total": venta_total_row,
        })
    overhead_pct_prom = _overhead_pct_promedio(doc, qty_por_producto if sales_order else None)

    # ── MATERIALES: estimado vs real ────────────────────────────────────────────
    # d.total/e.precio_servicio son costo POR UNIDAD del producto terminado -- para
    # comparar contra el gasto real (que sí es el total del proyecto) hay que escalar
    # cada renglón por la cantidad del producto al que pertenece.
    materiales_estimado = []
    materiales_estimado_total = 0.0
    for d in doc.costeo_producto_detalle:
        if d.concept_type != "Materia Prima" or not d.item:
            continue
        if sales_order and d.finished_item not in qty_por_producto:
            continue  # material de un producto que no está en la OV activa
        qty_producto = qty_por_producto.get(d.finished_item, 1)
        total_proyecto = flt(d.total) * qty_producto
        materiales_estimado_total += total_proyecto
        materiales_estimado.append({
            "item": d.item, "finished_item": d.finished_item, "proveedor": d.supplier,
            "precio_unitario": flt(d.unit_price), "cantidad": flt(d.internal_qty), "qty_producto": qty_producto,
            "total": flt(d.total), "total_proyecto": total_proyecto,
        })

    so_po_names = None
    if sales_order:
        so_po_names = list(dict.fromkeys(frappe.get_all(
            "Purchase Order Item", filters={"sales_order": sales_order}, pluck="parent"
        ))) or [""]

    def _po_filters(is_subcontracted, docstatus):
        filters = {"costeo": costeo, "is_subcontracted": is_subcontracted, "docstatus": docstatus}
        if so_po_names is not None:
            filters["name"] = ["in", so_po_names]
        return filters

    mat_pos = frappe.get_all(
        "Purchase Order", filters=_po_filters(0, 1),
        fields=["name", "supplier", "supplier_name"], order_by="creation asc",
    )
    mat_pos_borrador = frappe.get_all(
        "Purchase Order", filters=_po_filters(0, 0), pluck="name",
    )
    materiales_real = []
    material_directo_real = 0.0
    flete_materiales_real = 0.0
    bases_costo = set()
    por_facturar_material = 0.0
    for po in mat_pos:
        po_doc = frappe.get_doc("Purchase Order", po.name)
        flete = _flete_materiales_de_oc(po_doc)
        flete_materiales_real += flete
        # Lo FACTURADO por el proveedor manda; si todavía no factura, lo recibido o lo
        # contratado (ver _costo_real_de_oc). `base` se expone para que la pantalla
        # pueda decir de dónde salió el número.
        renglones, base = _costo_real_de_oc(po_doc)
        bases_costo.add(base)
        por_facturar_material += _por_facturar_de_oc(po_doc)
        for r in renglones:
            material_directo_real += flt(r["amount"])
            materiales_real.append({
                "po": po.name, "proveedor": po.supplier_name or po.supplier, "supplier": po.supplier, "base": base, **r,
            })

    # ── SERVICIOS DE SUBCONTRATACIÓN: estimado vs real (+ fletes ida/regreso) ──
    servicios_estimado = []
    servicios_estimado_total = 0.0
    for e in doc.tabla_etapas_costeo:
        if sales_order and e.producto_terminado not in qty_por_producto:
            continue  # etapa de un producto que no está en la OV activa
        qty_producto = qty_por_producto.get(e.producto_terminado, 1)
        total_proyecto = flt(e.precio_servicio) * qty_producto
        servicios_estimado_total += total_proyecto
        servicios_estimado.append({
            "finished_item": e.producto_terminado, "etapa": e.etapa, "servicio": e.servicio,
            "proveedor": e.proveedor, "precio": flt(e.precio_servicio), "total_proyecto": total_proyecto,
        })

    sub_pos = frappe.get_all(
        "Purchase Order", filters=_po_filters(1, 1),
        fields=["name", "supplier", "supplier_name"], order_by="creation asc",
    )
    sub_pos_borrador = frappe.get_all(
        "Purchase Order", filters=_po_filters(1, 0), pluck="name",
    )
    servicios_real = []
    servicio_directo_real = 0.0
    por_facturar_maquila = 0.0
    flete_taller_ida_real = 0.0
    flete_taller_regreso_real = 0.0
    sco_borrador = se_borrador = scr_borrador = 0
    for po in sub_pos:
        po_doc = frappe.get_doc("Purchase Order", po.name)
        # Lo FACTURADO por el taller manda; si no factura, lo recibido; si tampoco ha
        # entregado, lo contratado en la OC (ver _costo_real_de_oc).
        renglones, base = _costo_real_de_oc(po_doc)
        bases_costo.add(base)
        por_facturar_maquila += _por_facturar_de_oc(po_doc)
        for r in renglones:
            servicio_directo_real += flt(r["amount"])
            servicios_real.append({
                "po": po.name, "proveedor": po.supplier_name or po.supplier, "supplier": po.supplier, "base": base, **r,
            })

        scos = frappe.get_all("Subcontracting Order", filters={"purchase_order": po.name}, fields=["name", "docstatus"])
        for sco_row in scos:
            if sco_row.docstatus == 0:
                sco_borrador += 1
                continue
            if sco_row.docstatus != 1:
                continue
            sco_doc = frappe.get_doc("Subcontracting Order", sco_row.name)
            for c in sco_doc.additional_costs:
                flete_taller_ida_real += flt(c.amount)

            ses = frappe.get_all(
                "Stock Entry",
                filters={"subcontracting_order": sco_row.name, "purpose": "Send to Subcontractor"},
                fields=["name", "docstatus"],
            )
            for se_row in ses:
                if se_row.docstatus == 0:
                    se_borrador += 1
                    continue
                if se_row.docstatus != 1:
                    continue
                se_doc = frappe.get_doc("Stock Entry", se_row.name)
                for c in se_doc.additional_costs:
                    flete_taller_ida_real += flt(c.amount)

            scr_names = list(dict.fromkeys(frappe.get_all(
                "Subcontracting Receipt Item", filters={"subcontracting_order": sco_row.name}, pluck="parent",
            )))
            for scr_name in scr_names:
                scr_status = frappe.db.get_value("Subcontracting Receipt", scr_name, "docstatus")
                if scr_status == 0:
                    scr_borrador += 1
                    continue
                if scr_status != 1:
                    continue
                scr_doc = frappe.get_doc("Subcontracting Receipt", scr_name)
                for c in scr_doc.additional_costs:
                    flete_taller_regreso_real += flt(c.amount)

    # ── ENVÍO AL CLIENTE: estimado vs real ──────────────────────────────────────
    shipping_estimado_total = sum(
        flt(p.shipping_cost) * qty_por_producto.get(p.finished_item, flt(p.qty))
        for p in doc.costeo_producto
        if not sales_order or p.finished_item in qty_por_producto
    )
    if sales_order:
        dn_parents = list(dict.fromkeys(frappe.get_all(
            "Delivery Note Item", filters={"against_sales_order": sales_order, "docstatus": 1}, pluck="parent",
        )))
        dn_parents_borrador = list(dict.fromkeys(frappe.get_all(
            "Delivery Note Item", filters={"against_sales_order": sales_order, "docstatus": 0}, pluck="parent",
        )))
        dns = frappe.get_all(
            "Delivery Note", filters={"name": ["in", dn_parents or [""]]},
            fields=["name", "flete_costo", "flete_proveedor", "flete_journal_entry"],
        )
        dns_borrador = dn_parents_borrador
    else:
        dns = frappe.get_all(
            "Delivery Note", filters={"costeo": costeo, "docstatus": 1},
            fields=["name", "flete_costo", "flete_proveedor", "flete_journal_entry"],
        )
        dns_borrador = frappe.get_all("Delivery Note", filters={"costeo": costeo, "docstatus": 0}, pluck="name")
    flete_cliente_real = sum(flt(d.flete_costo) for d in dns)

    # ── INGRESO REAL (factura de venta, sin IVA) ────────────────────────────────
    # Sales Invoice no siempre trae el campo 'costeo' directo (depende de si el sitio
    # ya tiene ese custom field) -- se busca igual que en get_costeo_related: vía
    # Sales Invoice Item.sales_order, que es el enlace confiable. Con OV activa se usa
    # ESA orden; sin ella, la más reciente del costeo (comportamiento previo).
    si = None
    si_borrador = False
    so_name = sales_order or frappe.db.get_value(
        "Sales Order", {"costeo": costeo}, "name", order_by="creation desc"
    )
    if so_name:
        si_parents = list(dict.fromkeys(frappe.get_all(
            "Sales Invoice Item", filters={"sales_order": so_name, "docstatus": ["<", 2]}, pluck="parent",
        )))
        for p in si_parents:
            row = frappe.db.get_value("Sales Invoice", p, ["name", "docstatus", "net_total", "grand_total"], as_dict=True)
            if not row:
                continue
            if row.docstatus == 1:
                si = row
            elif row.docstatus == 0:
                si_borrador = True
    ingreso_real = flt(si.net_total) if si else 0.0

    # ── TOTALES Y RENTABILIDAD ───────────────────────────────────────────────────
    # Materia prima que sobró y sigue siendo inventario (devuelta o aún libre en talleres):
    # no es costo de este pedido.
    sobrante_total, sobrante_en_talleres, sobrante_en_almacen, material_de_existencia = \
        _material_sobrante_de_costeo(costeo, con_existencia=True)
    material_consumido_real = material_directo_real - sobrante_total + material_de_existencia
    costo_directo_real = (
        material_consumido_real + flete_materiales_real
        + servicio_directo_real + flete_taller_ida_real + flete_taller_regreso_real
        + flete_cliente_real
    )
    # El overhead es un % FIJO (lo estipula contabilidad aparte -- luz, nóminas, renta) que
    # se aplica sobre el costo real total (la suma de OC de materiales, OC/SCO de
    # subcontratación y los distintos fletes -- costo_directo_real, ya calculado arriba).
    # Lo fijo es la TASA, no el monto: si el costo real sube (cambio de proveedor, flete
    # imprevisto, etc.) el overhead absorbido sube proporcionalmente con él, igual que
    # cualquier costeo por absorción -- no se congela al monto estimado.
    overhead_real = costo_directo_real * (overhead_pct_prom / 100) if overhead_pct_prom else 0.0
    costo_total_real = costo_directo_real + overhead_real

    # Cantidad real (de la REMISIÓN, no de la factura -- el overhead acompaña al costo,
    # no al precio/ingreso) solo para mostrar un "unitario" de referencia en el reporte.
    qty_real_total = 0.0
    if dns:
        for it in frappe.get_all("Delivery Note Item", filters={"parent": ["in", [d.name for d in dns]]}, fields=["qty"]):
            qty_real_total += flt(it.qty)

    # Unitario = promedio ponderado (total / cantidad) -- coincide con overhead_amt_unit
    # cuando solo hay un producto; con varios productos de tarifa distinta puede diferir
    # del estimado si la MEZCLA real de productos remisionados no fue la planeada.
    est_qty_total = sum(qty_por_producto.get(p.finished_item, flt(p.qty)) for p in doc.costeo_producto
                        if not sales_order or p.finished_item in qty_por_producto)
    overhead_unit_estimado = (est_overhead_total / est_qty_total) if est_qty_total else 0
    overhead_unit_real = (overhead_real / qty_real_total) if qty_real_total else 0

    rentabilidad_estimada_monto = est_venta_total - est_costo_total
    rentabilidad_estimada_pct = (rentabilidad_estimada_monto / est_venta_total * 100) if est_venta_total else 0
    rentabilidad_real_monto = ingreso_real - costo_total_real
    rentabilidad_real_pct = (rentabilidad_real_monto / ingreso_real * 100) if ingreso_real else 0

    # Recibos de MATERIAL en borrador: no estaban contados en ningún lado, así que el
    # reporte podía darse por cerrado con cuatro de ellos pendientes -- y el flete, que
    # se captura justo ahí, quedaba en cero sin avisar.
    pr_material_borrador = list(dict.fromkeys(frappe.db.sql_list(
        """select distinct pr.name
             from `tabPurchase Receipt` pr
             join `tabPurchase Receipt Item` pri on pri.parent = pr.name
            where pr.docstatus = 0 and pri.purchase_order in %(pos)s""",
        {"pos": [p.name for p in mat_pos] or [""]},
    ))) if mat_pos else []
    # Facturas de compra en borrador de cualquiera de las OC del costeo.
    pinv_borrador = list(dict.fromkeys(frappe.db.sql_list(
        """select distinct pii.parent
             from `tabPurchase Invoice Item` pii
             join `tabPurchase Invoice` pi on pi.name = pii.parent
            where pi.docstatus = 0 and pii.purchase_order in %(pos)s""",
        {"pos": [p.name for p in mat_pos] + [p.name for p in sub_pos] or [""]},
    ))) if (mat_pos or sub_pos) else []
    por_facturar_total = round(por_facturar_material + por_facturar_maquila, 2)

    pendientes = {
        "ocs_materia_prima_borrador": len(mat_pos_borrador),
        "ocs_subcontratacion_borrador": len(sub_pos_borrador),
        "sco_borrador": sco_borrador, "transferencias_borrador": se_borrador,
        "recibos_borrador": scr_borrador,
        "recibos_material_borrador": len(pr_material_borrador),
        "facturas_compra_borrador": len(pinv_borrador),
        "por_facturar": por_facturar_total,
        "remisiones_borrador": len(dns_borrador),
        "factura_venta_borrador": bool(si_borrador),
    }
    completo = bool(si) and not any(pendientes.values())
    resumen = _resumen_reporte(materiales_estimado, materiales_real, servicios_estimado, servicios_real,
                               [p.name for p in mat_pos], [p.name for p in sub_pos])
    operacion = _operacion_reporte(costeo, so_name, [d.name for d in dns], si,
                                   [p.name for p in mat_pos] + [p.name for p in sub_pos])

    return {
        "costeo": costeo, "cliente": doc.cliente, "compania": company, "completo": completo,
        "pendientes": pendientes,
        "estimado": {
            "productos": productos, "materiales": materiales_estimado, "servicios": servicios_estimado,
            "materiales_total": materiales_estimado_total, "servicios_total": servicios_estimado_total,
            "shipping_total": shipping_estimado_total, "overhead_pct_promedio": overhead_pct_prom,
            "overhead_total": est_overhead_total, "overhead_unit": overhead_unit_estimado, "qty_total": est_qty_total,
            # De dónde salen las piezas del plan: "entregado", "orden_venta" o "costeo".
            "base_cantidades": base_cantidades,
            "costo_total": est_costo_total, "venta_total": est_venta_total,
            "rentabilidad_pct": rentabilidad_estimada_pct, "rentabilidad_monto": rentabilidad_estimada_monto,
        },
        "real": {
            # De dónde salió el importe real: "factura" (lo que el proveedor ya
            # facturó), "recibo" (entregado y sin facturar) u "orden" (ni entregado).
            # Si hay varias OC en estados distintos vienen todas, para no afirmar una
            # base que no aplica a todo.
            "bases": sorted(bases_costo),
            "por_facturar": por_facturar_total,
            "materiales": materiales_real, "material_directo": material_directo_real,
            "material_sobrante": sobrante_total, "material_sobrante_en_almacen": sobrante_en_almacen,
            "material_sobrante_en_talleres": sobrante_en_talleres, "material_consumido": material_consumido_real,
            "material_de_existencia": material_de_existencia,
            "flete_materiales": flete_materiales_real,
            "servicios": servicios_real, "servicio_directo": servicio_directo_real,
            "flete_taller_ida": flete_taller_ida_real, "flete_taller_regreso": flete_taller_regreso_real,
            "flete_cliente": flete_cliente_real,
            "costo_directo": costo_directo_real, "overhead": overhead_real, "overhead_unit": overhead_unit_real,
            "qty_total": qty_real_total, "costo_total": costo_total_real,
            "ingreso": ingreso_real, "sales_invoice": si.name if si else None,
            "rentabilidad_pct": rentabilidad_real_pct, "rentabilidad_monto": rentabilidad_real_monto,
        },
        "resumen": resumen,
        "operacion": operacion,
        "variacion": {
            "costo_monto": costo_total_real - est_costo_total,
            "costo_pct": ((costo_total_real - est_costo_total) / est_costo_total * 100) if est_costo_total else 0,
            "venta_monto": ingreso_real - est_venta_total,
            "venta_pct": ((ingreso_real - est_venta_total) / est_venta_total * 100) if est_venta_total else 0,
            "rentabilidad_pct_puntos": rentabilidad_real_pct - rentabilidad_estimada_pct,
            "rentabilidad_monto": rentabilidad_real_monto - rentabilidad_estimada_monto,
        },
    }


@frappe.whitelist()
def contacto_principal_proveedor(supplier: str) -> dict:
    """Contacto al que se le manda un documento a ese proveedor.

    Se prefiere el marcado como principal (``is_primary_contact``); si ninguno lo
    está, el primero que tenga correo, y si no, el primero que haya. Devuelve
    ``{"contacto", "nombre", "email", "telefono"}`` -- todo vacío si el proveedor no
    tiene ningún contacto dado de alta, para que la pantalla lo diga y deje
    capturar el correo a mano en vez de fallar."""
    if not supplier:
        return {"contacto": None, "nombre": "", "email": "", "telefono": ""}
    nombres = frappe.get_all(
        "Dynamic Link",
        filters={"link_doctype": "Supplier", "link_name": supplier, "parenttype": "Contact"},
        pluck="parent",
    )
    contactos = [
        frappe.db.get_value(
            "Contact", n,
            ["name", "first_name", "last_name", "email_id", "mobile_no", "phone", "is_primary_contact"],
            as_dict=True)
        for n in dict.fromkeys(nombres)
    ]
    contactos = [c for c in contactos if c]
    elegido = (next((c for c in contactos if c.is_primary_contact and c.email_id), None)
               or next((c for c in contactos if c.is_primary_contact), None)
               or next((c for c in contactos if c.email_id), None)
               or (contactos[0] if contactos else None))
    if not elegido:
        return {"contacto": None, "nombre": "", "email": "", "telefono": ""}
    return {
        "contacto": elegido.name,
        "nombre": " ".join(x for x in [elegido.first_name, elegido.last_name] if x).strip() or elegido.name,
        "email": elegido.email_id or "",
        "telefono": elegido.mobile_no or elegido.phone or "",
    }


def exigir_documento_enviable(doctype, name):
    """Solo se manda por correo o WhatsApp un documento VALIDADO, y solo si el usuario
    puede verlo. Un borrador todavía puede cambiar: enviarlo comprometía a Yelke con
    precios o cantidades que nadie había aprobado."""
    if not frappe.db.exists(doctype, name):
        frappe.throw(_("{0} {1} no existe.").format(_(doctype), name))
    if not frappe.has_permission(doctype, "read", name):
        frappe.throw(_("No tienes permiso para ver {0} {1}.").format(_(doctype), name), frappe.PermissionError)
    if frappe.db.get_value(doctype, name, "docstatus") != 1:
        frappe.throw(_("{0} {1} todavía no está validado: solo se pueden enviar documentos validados.")
                     .format(_(doctype), name))


@frappe.whitelist()
def validar_envio_documento(doctype: str, name: str) -> dict:
    """La app lo consulta antes de abrir el envío (correo o WhatsApp)."""
    exigir_documento_enviable(doctype, name)
    return {"ok": True}


@frappe.whitelist()
def enviar_por_correo(doctype: str, name: str, recipients: str, subject: str = None, message: str = None,
                      print_format: str = None, print_formats=None, cc: str = None) -> dict:
    """Envía un documento por correo.

    Adjunta el PDF si el generador está disponible (wkhtmltopdf); si no,
    envía el documento renderizado como HTML en el cuerpo (sin dependencia).

    ``print_formats`` (lista o JSON) manda VARIOS PDF del mismo documento en un solo
    correo -- la orden a un taller va con dos: la orden de compra y su ficha de
    manufactura, que son formatos distintos del mismo Purchase Order.
    """
    exigir_documento_enviable(doctype, name)
    recipient_list = [r.strip() for r in (recipients or "").replace(";", ",").split(",") if r.strip()]
    if not recipient_list:
        frappe.throw(_("Indica al menos un destinatario."))

    if isinstance(print_formats, str):
        print_formats = json.loads(print_formats)
    # Sin formato indicado, el que le toca al documento (el de Yelke), no el estándar.
    formatos = [f for f in (print_formats or []) if f] or [
        print_format or get_default_print_format(doctype, name).get("format") or "Standard"]
    attachments = None
    body = message or f"Adjunto {doctype} {name}."
    used = "pdf"

    def _adjunto(formato):
        # La ficha de manufactura viaja con sus PDF anexos unidos al final, igual que
        # al descargarla: si no, el taller recibiría la ficha sin los planos.
        if doctype == "Purchase Order" and formato == "Orden de Manufactura":
            from costeo_yelke.api.impresion import pdf_om_con_anexos
            return {"fname": f"Ficha de manufactura - {name}.pdf", "fcontent": pdf_om_con_anexos(name)}
        return frappe.attach_print(doctype, name, print_format=formato)

    try:
        attachments = [_adjunto(f) for f in formatos]
    except Exception:
        # Sin wkhtmltopdf: incrustar el documento como HTML en el cuerpo del correo.
        used = "html"
        body = (message or "") + "".join(
            "<br><br>" + frappe.get_print(doctype, name, print_format=f) for f in formatos)

    # Diseño de Yelke, copia a quien aprueba y respuesta a quien lo manda (api/correos.py).
    from costeo_yelke.api.correos import enviar_documento
    from costeo_yelke.api.impresion import titulo_documento

    _a, copia = enviar_documento(doctype, name, recipient_list,
                                 subject or f"{titulo_documento(frappe.get_doc(doctype, name))} {name}",
                                 body, attachments=attachments, cc=cc)
    _marcar_enviado(doctype, name, _("Enviado por correo a {0}").format(", ".join(recipient_list)))
    return {"ok": True, "sent_to": recipient_list, "cc": copia, "attachment": used}


def _marcar_enviado(doctype, name, comentario):
    """Orden de compra enviada al proveedor (correo o WhatsApp): queda la fecha en
    enviado_el, que es lo que la pantalla muestra como "Enviada", y un comentario."""
    if doctype != "Purchase Order" or not frappe.db.has_column("Purchase Order", "enviado_el"):
        return
    frappe.db.set_value("Purchase Order", name, "enviado_el", frappe.utils.now_datetime(), update_modified=False)
    frappe.get_doc("Purchase Order", name).add_comment("Info", comentario)
    frappe.db.commit()


@frappe.whitelist()
def marcar_enviado_whatsapp(doctype: str, name: str, telefono: str = None) -> dict:
    """El envío por WhatsApp pasa fuera del sistema (se descargan los PDF y se abre el
    chat): la pantalla avisa aquí que se mandó, para dejarlo como enviado."""
    frappe.get_doc(doctype, name).check_permission("read")
    _marcar_enviado(doctype, name, _("Enviado por WhatsApp{0}").format(f" a {telefono}" if telefono else ""))
    return {"ok": True, "enviado_el": str(frappe.db.get_value(doctype, name, "enviado_el") or "") if doctype == "Purchase Order" else ""}


@frappe.whitelist()
def alta_cliente_costeo(costeo: str, customer_name: str, email_id: str = None, mobile_no: str = None,
                        contacto: str = None) -> dict:
    """Alta del cliente nuevo de un costeo («Confirmar cliente › Es nuevo»): solo datos
    iniciales -- nombre, contacto, correo y teléfono, sin RFC. El RFC y la dirección se
    completan después en su ficha (ahí sí aplican las reglas de captura)."""
    c = frappe.get_doc("Costeo", costeo)
    if not frappe.has_permission("Costeo", "write", c):
        frappe.throw(_("No puedes modificar este costeo."), frappe.PermissionError)
    if c.docstatus != 0:
        frappe.throw(_("El costeo ya está validado."))
    nombre = (customer_name or c.get("cliente_nuevo") or "").strip()
    if not nombre:
        frappe.throw(_("Escribe el nombre del cliente."))
    email_id = (email_id or "").strip()
    if email_id:
        frappe.utils.validate_email_address(email_id, throw=True)
    cust = _nuevo_cliente(nombre, email_id=email_id, mobile_no=(mobile_no or "").strip(), automatico=True,
                          contacto=(contacto or "").strip() or c.get("contacto_nombre"))
    frappe.db.set_value("Costeo", costeo, {"cliente": cust.name, "cliente_nuevo": None})
    return {"cliente": cust.name, "customer_name": cust.customer_name}


def _nuevo_cliente(nombre, tax_id=None, confirmar_rfc=None, email_id=None, mobile_no=None, automatico=False,
                   contacto=None):
    """Customer con el grupo y territorio de la mayoría de los clientes (los de Selling
    Settings no son los que usa Yelke). `automatico`: datos iniciales sin RFC, sin las
    confirmaciones de captura (el permiso ya se revisó sobre el costeo).

    El correo y el teléfono van en un Contacto que se crea aquí con nombre (`contacto`,
    o el del cliente): el que arma ERPNext con email_id/mobile_no para una empresa no
    lleva nombre y la regla de captura (captura.contacto_completo) lo rechazaba."""
    comun = frappe.db.sql("""select customer_group, territory from tabCustomer
        where ifnull(customer_group, '') != '' and ifnull(territory, '') != ''
        group by customer_group, territory order by count(*) desc limit 1""")
    grupo, territorio = comun[0] if comun else (
        frappe.db.get_single_value("Selling Settings", "customer_group"),
        frappe.db.get_single_value("Selling Settings", "territory"))
    cust = frappe.get_doc({"doctype": "Customer", "customer_name": nombre, "customer_type": "Company",
                           "customer_group": grupo, "territory": territorio, "tax_id": tax_id or None,
                           "confirmar_rfc": confirmar_rfc})
    if automatico:
        cust.flags.ignore_confirmacion = True
        cust.flags.ignore_permissions = True
    cust.insert()
    if email_id or mobile_no:
        c = frappe.get_doc({"doctype": "Contact", "first_name": (contacto or nombre).strip(), "company_name": nombre,
                            "is_primary_contact": 1, "links": [{"link_doctype": "Customer", "link_name": cust.name}]})
        if email_id:
            c.add_email(email_id, is_primary=True)
        if mobile_no:
            c.add_phone(mobile_no, is_primary_mobile_no=True)
        c.insert(ignore_permissions=automatico)
        frappe.db.set_value("Customer", cust.name, {"customer_primary_contact": c.name, "email_id": email_id or None,
                                                    "mobile_no": mobile_no or None}, update_modified=False)
    return cust
