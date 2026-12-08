"""Datos para los formatos de impresión de Yelke (métodos jinja, ver hooks.py).

`firmas_documento(doc)` arma el bloque de firmas de cualquier documento con las
personas que de verdad intervinieron, con su firma de User.firma (patch v0_2_52):

  · Orden de compra (material o maquila): Elaboró · Revisó · Aprobó
    (revisó = revisado_por_yelke de la doble validación).
  · Todos los demás: Elaboró · Validó.

"Validó/Aprobó" es quien lo validó (submit): se toma del Version que registra el
cambio docstatus 0 -> 1, así sirve también para documentos ya validados.
"""
import base64
import io
import math
import os
from functools import lru_cache

import frappe
from frappe import _
from frappe.utils import cint, flt, formatdate


def _persona(usuario):
    if not usuario or usuario == "Guest":
        return {"nombre": "", "firma": None}
    campos = ["full_name", "firma"] if frappe.db.has_column("User", "firma") else ["full_name"]
    u = frappe.db.get_value("User", usuario, campos, as_dict=True) or {}
    nombre = u.get("full_name") or usuario
    if usuario == "Administrator":
        nombre = "Administrador"
    return {"nombre": nombre, "firma": firma_limpia(u.get("firma"))}


def firma_limpia(uri):
    """La firma tal como se imprime: sin la línea guía y recortada al trazo.

    El recuadro de firma de ERPNext (jSignature, decorColor) pinta su línea guía
    DENTRO de la imagen que guarda, y guarda el lienzo completo (casi todo en
    blanco), así que impresa salía chica y con una raya debajo. La línea guía de
    jSignature va siempre en el mismo lugar: y = alto - round(alto/5), de
    x = 1.5·d a ancho - 1.5·d (d = round(alto/5)). Se borra esa franja y se
    recorta a lo que quede dibujado; el formato la escala al alto de la firma."""
    if not uri or not uri.startswith("data:image"):
        return uri or None
    return _firma_limpia(uri)


@lru_cache(maxsize=64)
def _firma_limpia(uri):
    import io

    from PIL import Image

    try:
        im = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))).convert("RGBA")
    except Exception:
        return uri
    ancho, alto = im.size
    d = round(alto / 5)
    y = alto - d
    pix = im.load()
    for yy in range(max(0, y - 2), min(alto, y + 3)):
        for xx in range(max(0, int(d * 1.5) - 2), min(ancho, int(ancho - d * 1.5) + 3)):
            pix[xx, yy] = (0, 0, 0, 0)
    caja = im.getchannel("A").point(lambda a: 255 if a > 24 else 0).getbbox()
    if not caja:
        return None
    margen = 3
    im = im.crop((max(0, caja[0] - margen), max(0, caja[1] - margen),
                  min(ancho, caja[2] + margen), min(alto, caja[3] + margen)))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _quien_valido(doc):
    if doc.docstatus != 1:
        return None, None
    v = frappe.get_all(
        "Version",
        filters={"ref_doctype": doc.doctype, "docname": doc.name, "data": ["like", '%"docstatus",0,1%']},
        fields=["owner", "creation"], order_by="creation asc", limit=1,
    )
    if v:
        return v[0].owner, v[0].creation
    return doc.modified_by, doc.modified


def _firma(titulo, usuario, fecha):
    p = _persona(usuario) if usuario else {"nombre": "", "firma": None}
    return {"titulo": titulo, "nombre": p["nombre"], "firma": p["firma"],
            "fecha": formatdate(fecha) if (usuario and fecha) else "",
            "fecha_hora": fecha_hora(fecha) if (usuario and fecha) else ""}


def firmas_documento(doc):
    valido, valido_en = _quien_valido(doc)
    if doc.doctype == "Purchase Order":
        return [
            _firma("Elaboró", doc.owner, doc.creation),
            _firma("Revisó", doc.get("revisado_por_yelke"), doc.get("revisado_en_yelke")),
            _firma("Aprobó", valido, valido_en),
        ]
    return [
        _firma("Elaboró", doc.owner, doc.creation),
        _firma("Validó", valido, valido_en),
    ]


# ── Apoyo del diseño de impresión (templates/print/oc_yelke.html y membrete.html) ──
# wkhtmltopdf no puede depender de internet: fuentes y logo van incrustados en
# base64. Se leen una vez por proceso (lru_cache).
import base64
import re
from functools import lru_cache

from frappe.utils import flt

_PUBLIC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "public")
_PESOS_POPPINS = {300: "Light", 400: "Regular", 500: "Medium", 600: "SemiBold", 700: "Bold"}

TITULOS = {
    "Quotation": "Cotización", "Sales Order": "Orden de venta", "Delivery Note": "Nota de entrega",
    "Sales Invoice": "Factura", "Purchase Order": "Orden de compra", "Purchase Receipt": "Recibo de compra",
    "Purchase Invoice": "Factura de compra", "Material Request": "Solicitud de material",
    "Supplier Quotation": "Presupuesto de proveedor", "Request for Quotation": "Solicitud de cotización",
    "Subcontracting Order": "Encargo a taller", "Subcontracting Receipt": "Recibo de taller",
    "Stock Entry": "Movimiento de almacén", "Costeo": "Costeo",
}

# "Pieza" -> "pzas"; lo demás, el nombre de la unidad (sin la clave SAT que traían las viejas).
_UDM_CORTA = {"pieza": "pzas", "metro": "m", "kilogramo": "kg", "litro": "l", "par": "pares",
              "juego": "juegos", "rollo": "rollos", "caja": "cajas", "mazo": "mazos", "prendas": "prendas"}


def fuentes_css():
    # Función normal: Frappe solo registra FunctionType como método jinja,
    # y un lru_cache no lo es.
    return _fuentes_css()


@lru_cache(maxsize=1)
def _fuentes_css():
    css = []
    for peso, nombre in _PESOS_POPPINS.items():
        ruta = os.path.join(_PUBLIC, "fonts", "poppins", f"Poppins-{nombre}.ttf")
        with open(ruta, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        css.append("@font-face{font-family:'Poppins';font-style:normal;font-weight:%d;"
                   "src:url(data:font/truetype;base64,%s);}" % (peso, b64))
    return "\n".join(css)


def logo_yelke():
    return _logo_yelke()


@lru_cache(maxsize=1)
def _logo_yelke():
    with open(os.path.join(_PUBLIC, "images", "logo-yelke-print.png"), "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


def titulo_documento(doc):
    if doc.get("doctype") == "Purchase Order" and doc.get("is_subcontracted"):
        return "Orden de maquila"
    return TITULOS.get(doc.get("doctype"), doc.get("doctype"))


def estado_documento(doc):
    return {0: ("Borrador", "borrador"), 1: ("Validada", "validada"), 2: ("Cancelada", "cancelada")}.get(
        int(doc.get("docstatus") or 0), ("", ""))


def cantidad_uom(qty, uom=None):
    q = flt(qty)
    num = f"{q:,.0f}" if q == int(q) else f"{q:,.2f}".rstrip("0").rstrip(".")
    if not uom:
        return num
    nombre = uom.split(" - ", 1)[-1].strip()
    corta = _UDM_CORTA.get(nombre.lower(), nombre.lower())
    if q == 1 and len(corta) > 3 and corta.endswith("s"):  # "1 mazo", "1 pza" -- no "1 mazos"
        corta = corta[:-2] if corta.endswith("es") and not corta.endswith(("zes", "tes")) else corta[:-1]
    return f"{num} {corta}"


def importe_letra(monto, moneda="MXN"):
    """56909.60 -> "Cincuenta y seis mil novecientos nueve pesos 60/100 M.N." """
    from num2words import num2words

    monto = round(flt(monto), 2)
    enteros, centavos = int(monto), int(round((monto - int(monto)) * 100))
    texto = num2words(enteros, lang="es")
    # num2words dice "cincuenta y uno mil"; en español es "cincuenta y un mil".
    texto = re.sub(r"\bveintiuno (mil|millones)", r"veintiún \1", texto)
    texto = re.sub(r"\buno (mil|millones)", r"un \1", texto)
    # ...y antes de "pesos" también se apocopa: "mil un pesos", "veintiún pesos".
    texto = re.sub(r"veintiuno$", "veintiún", texto)
    texto = re.sub(r"\buno$", "un", texto)
    texto = texto[:1].upper() + texto[1:]
    if texto.endswith(("millón", "millones")):
        texto += " de"  # "un millón de pesos"
    if (moneda or "MXN") == "MXN":
        return f"{texto} {'peso' if enteros == 1 else 'pesos'} {centavos:02d}/100 M.N."
    nombre = {"USD": "dólares", "EUR": "euros"}.get(moneda, moneda)
    return f"{texto} {nombre} {centavos:02d}/100 {moneda}"


def contacto_documento(doc):
    """Contacto del cliente/proveedor del documento: nombre, puesto, teléfono, correo."""
    nombre = doc.get("contact_person")
    c = frappe.db.get_value("Contact", nombre, ["full_name", "designation", "mobile_no", "phone", "email_id"],
                            as_dict=True) if nombre else None
    datos = {
        "nombre": (c and c.full_name) or doc.get("contact_display") or "",
        "puesto": (c and c.designation) or "",
        "telefono": doc.get("contact_mobile") or doc.get("contact_phone") or (c and (c.mobile_no or c.phone)) or "",
        "correo": doc.get("contact_email") or (c and c.email_id) or "",
    }
    return datos if any(datos.values()) else None


def datos_empresa(company):
    if not company or not frappe.db.exists("Company", company):
        return {"nombre": company or "", "rfc": "", "web": "", "correo": "", "telefono": ""}
    c = frappe.get_cached_doc("Company", company)
    web = re.sub(r"^https?://|/$", "", c.get("website") or "") or "www.yelke.com.mx"
    return {"nombre": c.company_name, "rfc": c.get("tax_id") or "", "web": web,
            "correo": c.get("email") or "", "telefono": telefono(c.get("phone_no")),
            "direccion": direccion_lineas(_direccion_empresa(company))}


def _direccion_empresa(company):
    try:
        from erpnext.setup.doctype.company.company import get_default_company_address

        return get_default_company_address(company)
    except Exception:
        return None


def telefono(numero):
    """4423481220 -> 442 348 1220 (lada de 3 dígitos, como se escribe en Querétaro)."""
    d = re.sub(r"\D", "", numero or "")
    if len(d) == 12 and d.startswith("52"):
        d = d[2:]
    return f"{d[:3]} {d[3:6]} {d[6:]}" if len(d) == 10 else (numero or "")


def imagen_articulo(row):
    """Imagen del renglón (si no la trae, la del artículo) como miniatura incrustada.

    Las imágenes de artículo suelen ser archivos privados: wkhtmltopdf no tiene sesión
    para pedirlos y en el PDF salían como un cuadrito vacío. Incrustada en base64 sale
    igual en el PDF, la impresión y la vista web, y la miniatura no infla el PDF."""
    url = row.get("image") or (frappe.db.get_value("Item", row.item_code, "image") if row.get("item_code") else None)
    return _miniatura(url) if url else None


@lru_cache(maxsize=256)
def _miniatura(url):
    import io

    from PIL import Image

    try:
        if url.startswith("http"):
            return url
        ruta = frappe.get_site_path(*url.lstrip("/").split("/")) if url.startswith("/private/") \
            else frappe.get_site_path("public", *url.lstrip("/").split("/"))
        im = Image.open(ruta)
        im.thumbnail((240, 240))
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA")
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


_MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def fecha_corta(valor):
    """08 oct 2026 -- en español sin depender del idioma del usuario."""
    if not valor:
        return ""
    d = frappe.utils.getdate(valor)
    return f"{d.day:02d} {_MESES[d.month - 1]} {d.year}"


def fecha_hora(valor):
    if not valor:
        return ""
    dt = frappe.utils.get_datetime(valor)
    return f"{fecha_corta(dt)} · {dt:%H:%M}"


def tallas_atipicas(doc):
    """Tallas extra "sobre pedido" de una cotización: variantes de talla del costeo cuya
    cantidad aún no da el cliente. No son líneas de la cotización (no suman al total,
    ver costeo_api._variante_pendiente); el formato las muestra aparte, como precio de
    referencia por pieza."""
    from costeo_yelke.api.costeo_api import _variante_pendiente

    costeo = doc.get("costeo")
    if not costeo or not frappe.db.exists("Costeo", costeo):
        return []
    c = frappe.get_cached_doc("Costeo", costeo)
    en_lineas = {r.item_code for r in doc.get("items") or []}
    out = []
    for p in c.costeo_producto:
        if not _variante_pendiente(c, p) or p.finished_item in en_lineas:
            continue
        item = frappe.db.get_value("Item", p.finished_item, ["item_name", "stock_uom", "image"], as_dict=True) or {}
        out.append(frappe._dict({
            "item_code": p.finished_item,
            "item_name": item.get("item_name") or p.finished_item,
            "talla": p.get("talla_grupo_label") or "",
            "rate": p.unit_sales_price or 0,
            "uom": item.get("stock_uom") or "",
            "image": p.get("image") or item.get("image"),
        }))
    return out


def rfc_tercero(doctype, nombre):
    return (frappe.db.get_value(doctype, nombre, "tax_id") or "") if nombre else ""


def direccion_lineas(nombre):
    """Dirección en 2-3 líneas cortas: calle · colonia / ciudad, estado / C.P."""
    if not nombre or not frappe.db.exists("Address", nombre):
        return []
    a = frappe.get_cached_doc("Address", nombre)
    lineas = [x for x in (a.address_line1, a.address_line2) if x]
    ciudad = ", ".join(x for x in (a.city, a.state) if x)
    cp = f"C.P. {a.pincode}" if a.pincode else ""
    if ciudad or cp:
        lineas.append(" · ".join(x for x in (ciudad, cp) if x))
    return lineas


def descripcion_html(desc, item_name=None):
    """Descripción de un artículo para los PDF: los renglones "- <talla> × <n>
    pza(s)" (desglose de tallas normales y extra, ver api/tallas_ov.py) salen como
    lista; los encabezados ("Desglose por talla:", "Talla: Caballero") como
    etiqueta, y el resto como párrafo."""
    from frappe.utils import escape_html

    from costeo_yelke.api.tallas_ov import texto_plano

    partes, lista = [], []

    def cerrar_lista():
        if lista:
            partes.append('<ul class="yk-lista">' + "".join(f"<li>{x}</li>" for x in lista) + "</ul>")
            lista.clear()

    for linea in texto_plano(desc).splitlines():
        linea = linea.strip()
        if not linea or (item_name and linea.upper() == item_name.strip().upper()):
            continue  # el nombre ya sale como título del renglón
        if linea.startswith(("- ", "• ")):
            lista.append(escape_html(linea[2:].strip()).replace(" × ", " <b>×</b> ").replace(" pza(s)", " pzas"))
            continue
        cerrar_lista()
        if linea.endswith(":") or linea.lower().startswith(("talla:", "tallas extra")):
            partes.append(f'<div class="yk-lista-titulo">{escape_html(linea.rstrip(":"))}</div>')
        else:
            partes.append(f"<div>{escape_html(linea)}</div>")
    cerrar_lista()
    return "".join(partes)


# ── Adjuntos de la ficha de manufactura ──────────────────────────────────────
# Qué se deja subir a la Orden de Manufactura. La idea es que lo que se adjunte se
# pueda IMPRIMIR tal cual: una imagen entra en la galería del PDF y un PDF se une al
# final como hojas aparte. Un .docx o un .xlsx no se pueden imprimir sin convertirlos,
# así que se rechazan de entrada y quien los tenga los convierte por su cuenta.
# Fuera también el SVG: no es un formato "simple" (puede traer scripts) y wkhtmltopdf
# lo rasteriza de forma inconsistente.
EXT_IMAGEN = ("png", "jpg", "jpeg", "gif", "webp", "bmp")
EXT_ADJUNTO_OM = EXT_IMAGEN + ("pdf",)


def extension(url):
    """Extensión en minúsculas de una URL de archivo, sin punto ni query."""
    nombre = (url or "").split("?")[0].rstrip("/")
    return nombre.rsplit(".", 1)[-1].lower() if "." in nombre.rsplit("/", 1)[-1] else ""


def es_imagen(url):
    return extension(url) in EXT_IMAGEN


def es_pdf(url):
    return extension(url) == "pdf"


def validar_adjuntos_om(archivos, ya_guardados=()):
    """Rechaza los adjuntos de la ficha que no sean imagen simple o PDF.

    ``ya_guardados`` son las URL que la ficha YA tenía: lo que se subió antes de esta
    regla se respeta (si no, una ficha vieja con un .docx no se podría ni guardar) --
    solo se valida lo que entra nuevo."""
    previos = set(ya_guardados or ())
    malos = []
    for a in archivos or []:
        url = (a.get("archivo") if isinstance(a, dict) else a) or ""
        if not url or url in previos:
            continue
        if extension(url) not in EXT_ADJUNTO_OM:
            malos.append(url.rsplit("/", 1)[-1])
    if malos:
        frappe.throw(
            _("Solo se pueden adjuntar imágenes ({0}) o PDF. Conviértelo antes de subirlo: {1}").format(
                ", ".join(EXT_IMAGEN).upper(), ", ".join(malos)),
            title=_("Formato de archivo no admitido"))


def validar_imagenes_tablas(tablas):
    """Una celda de tabla de medidas puede llevar texto o una IMAGEN pegada; lo que no
    puede es apuntar a un archivo que el PDF no sabe dibujar (un PDF dentro de una
    celda no se ve). Solo se revisan los valores que son ruta de archivo subido."""
    malos = []
    for t in tablas or []:
        for fila in (t.get("rows") or []):
            for valor in (fila.get("cells") or {}).values():
                v = str(valor or "")
                if v.startswith(("/files/", "/private/files/")) and not es_imagen(v):
                    malos.append(v.rsplit("/", 1)[-1])
    if malos:
        frappe.throw(
            _("Dentro de una tabla de medidas solo se puede pegar una imagen ({0}): {1}").format(
                ", ".join(EXT_IMAGEN).upper(), ", ".join(malos)),
            title=_("Archivo no admitido en la tabla"))


def _contenido_de_archivo(file_url):
    """Bytes de un adjunto, público o privado. None si ya no existe."""
    if not file_url:
        return None
    nombre = frappe.db.get_value("File", {"file_url": file_url}, "name")
    if not nombre:
        return None
    try:
        return frappe.get_doc("File", nombre).get_content()
    except Exception:
        return None


def unir_pdfs(principal, extras):
    """El PDF del formato con los PDF adjuntos añadidos al final, como hojas aparte
    (lo que hace "unir PDF" de toda la vida).

    Un adjunto ilegible o protegido con contraseña se SALTA en vez de tumbar la
    descarga completa: vale más entregar la ficha sin ese anexo que no entregar nada.
    Si no hay nada que unir devuelve el PDF original intacto."""
    extras = [e for e in (extras or []) if e]
    if not extras:
        return principal
    from pypdf import PdfReader, PdfWriter

    salida = PdfWriter()
    salida.append(io.BytesIO(principal))
    for datos in extras:
        try:
            salida.append(PdfReader(io.BytesIO(datos)))
        except Exception:
            frappe.log_error(title="Adjunto PDF ilegible en la orden de manufactura")
    buf = io.BytesIO()
    salida.write(buf)
    return buf.getvalue()


_HOJAS_MM = {"A4": (210, 297), "Letter": (215.9, 279.4), "Legal": (215.9, 355.6), "A3": (297, 420), "A5": (148, 210)}
_EXT_IMAGEN = ("png", "jpg", "jpeg", "gif", "webp", "bmp", "svg")


def es_imagen(url):
    return extension(url) in _EXT_IMAGEN


def _fuente(px):
    from PIL import ImageFont

    for nombre in ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(nombre, px)
        except Exception:
            continue
    return ImageFont.load_default(size=px)


def hoja_de_imagen(file_url, descripcion=None):
    """Una hoja completa de PDF con UNA imagen de la ficha, en la orientación de la
    imagen: horizontal si es más ancha que alta, vertical si no. La imagen se ajusta
    a la hoja sin deformarse (centrada, con margen) y abajo va su descripción.

    La hoja se arma con Pillow al tamaño exacto del papel de Print Settings, así
    siempre es UNA sola hoja (wkhtmltopdf escala las medidas y a veces partía en dos).
    El SVG, que Pillow no lee, va por HTML. None si no se puede leer."""
    datos = _contenido_de_archivo(file_url)
    if not datos:
        return None
    if isinstance(datos, str):
        datos = datos.encode()
    # Sin pie cuando la descripción es solo el nombre del archivo.
    if descripcion and descripcion.strip() == (file_url or "").split("?")[0].rsplit("/", 1)[-1]:
        descripcion = None
    tam = frappe.db.get_single_value("Print Settings", "pdf_page_size") or "A4"
    if tam not in _HOJAS_MM:
        tam = "A4"
    if extension(file_url) == "svg":
        return _hoja_svg(datos, descripcion, tam)
    try:
        from PIL import Image, ImageDraw, ImageOps

        img = ImageOps.exif_transpose(Image.open(io.BytesIO(datos)))  # fotos del celular
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            fondo = Image.new("RGB", img.size, "white")
            fondo.paste(img, mask=img.split()[-1])
            img = fondo
        else:
            img = img.convert("RGB")
    except Exception:
        frappe.log_error(title="Imagen ilegible en la orden de manufactura")
        return None
    horizontal = img.width > img.height
    ancho_mm, alto_mm = _HOJAS_MM[tam]
    if horizontal:
        ancho_mm, alto_mm = alto_mm, ancho_mm
    dpi = 200
    px = lambda mm: int(round(mm / 25.4 * dpi))  # noqa: E731
    hoja = Image.new("RGB", (px(ancho_mm), px(alto_mm)), "white")
    margen = px(10)
    pie = px(10) if descripcion else 0
    caja_w, caja_h = hoja.width - 2 * margen, hoja.height - 2 * margen - pie
    escala = min(caja_w / img.width, caja_h / img.height)
    nuevo = img.resize((max(1, int(img.width * escala)), max(1, int(img.height * escala))), Image.LANCZOS)
    hoja.paste(nuevo, ((hoja.width - nuevo.width) // 2, margen + (caja_h - nuevo.height) // 2))
    if descripcion:
        d = ImageDraw.Draw(hoja)
        f = _fuente(px(3.6))
        texto = descripcion.strip()
        while d.textlength(texto, font=f) > caja_w and len(texto) > 4:
            texto = texto[:-2].rstrip() + "…"
        d.text((hoja.width / 2, hoja.height - margen - pie / 2), texto, font=f, fill=(51, 51, 51), anchor="mm")
    buf = io.BytesIO()
    hoja.save(buf, format="PDF", resolution=dpi)
    return buf.getvalue()


def _hoja_svg(datos, descripcion, tam):
    from frappe.utils.pdf import get_pdf

    src = "data:image/svg+xml;base64," + base64.b64encode(datos).decode()
    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
        "body{margin:0;font-family:Helvetica,Arial,sans-serif;text-align:center;}"
        "img{max-width:100%;max-height:200mm;}.p{font-size:10pt;color:#333;margin-top:3mm;}"
        f'</style></head><body><img src="{src}">'
        + (f'<div class="p">{frappe.utils.escape_html(descripcion)}</div>' if descripcion else "")
        + "</body></html>"
    )
    return get_pdf(html, options={"page-size": tam, "margin-top": "10mm", "margin-bottom": "10mm",
                                  "margin-left": "10mm", "margin-right": "10mm"})


def hojas_de_archivos(archivos):
    """Las hojas que van al final de la ficha, en el orden de los adjuntos: cada imagen
    en su hoja completa (hoja_de_imagen) y cada PDF tal cual. ``archivos`` son filas
    con ``archivo`` y ``descripcion`` (dict o documento)."""
    hojas = []
    for a in archivos or []:
        url = a.get("archivo")
        if es_pdf(url):
            hojas.append(_contenido_de_archivo(url))
        elif es_imagen(url):
            hojas.append(hoja_de_imagen(url, a.get("descripcion")))
    return [h for h in hojas if h]


def _pdfs_anexos_de_oc(po):
    """Hojas aparte de la ficha de ESE taller (imágenes y PDF), en el orden en que salen
    en el documento. Respeta "Para": om_de_oc ya filtró por proveedor."""
    from costeo_yelke.api.om_general import om_de_oc

    datos = []
    for registro in om_de_oc(po):
        datos += hojas_de_archivos(registro.get("archivos"))
    return datos


def imagenes_aparte():
    """Método jinja: True cuando la ficha se está armando para PDF con sus hojas aparte
    (las imágenes van cada una en su hoja al final y no en la galería)."""
    return bool(frappe.flags.get("om_imagenes_aparte"))


def pdf_om_con_anexos(po, no_letterhead=0):
    """Bytes del PDF de la Orden de Manufactura de un taller con sus anexos unidos."""
    frappe.flags.om_imagenes_aparte = True
    try:
        principal = frappe.get_print("Purchase Order", po, print_format="Orden de Manufactura",
                                     no_letterhead=cint(no_letterhead), as_pdf=True)
    finally:
        frappe.flags.om_imagenes_aparte = False
    return unir_pdfs(principal, _pdfs_anexos_de_oc(po))


@frappe.whitelist()
def descargar_om(po: str, no_letterhead: int = 0):
    """Descarga la ficha de manufactura de un taller en UN solo PDF: el formato más
    los PDF que se le adjuntaron, como hojas aparte."""
    frappe.has_permission("Purchase Order", "read", doc=po, throw=True)
    frappe.local.response.filename = f"Ficha de manufactura - {po}.pdf"
    frappe.local.response.filecontent = pdf_om_con_anexos(po, no_letterhead)
    frappe.local.response.type = "pdf"


def envio_por_material(doc):
    """Renglones del envío al taller agrupados por material y en la UDM en que se
    compró (37 rollos, no 12 renglones de metros por pieza). El documento lleva un
    renglón por pieza en la UDM base; al taller se le entrega un montón por material.
    Para otros movimientos regresa los renglones tal cual."""
    if doc.get("purpose") != "Send to Subcontractor":
        return list(doc.get("items") or [])
    from costeo_yelke.api.costeo_api import _costeo_de_envio, _uom_envio

    costeo = _costeo_de_envio(doc)
    cache, grupos = {}, {}
    for r in doc.get("items") or []:
        k = (r.item_code, r.s_warehouse, r.t_warehouse)
        if k not in grupos:
            grupos[k] = frappe._dict(item_code=r.item_code, item_name=r.item_name, description=r.description,
                                     s_warehouse=r.s_warehouse, t_warehouse=r.t_warehouse,
                                     stock_uom=r.stock_uom or r.uom, qty_base=0.0, idx=len(grupos) + 1)
        grupos[k].qty_base += flt(r.transfer_qty or r.qty)
    for g in grupos.values():
        uom, factor, entero = _uom_envio(g.item_code, costeo, cache)
        if uom:
            q = g.qty_base / flt(factor)
            g.qty = math.ceil(q - 1e-6) if entero else round(q, 2)
            g.uom = uom
            g.base = cantidad_uom(round(g.qty_base, 3), g.stock_uom)
        else:
            g.qty, g.uom, g.base = round(g.qty_base, 3), g.stock_uom, ""
    return list(grupos.values())
