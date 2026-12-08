# Plan: comprar materia prima con otra razón social (venta interna entre compañías)

Fecha: 2026-12-08 · Estado: **PLAN, sin código** · Autor: Claude (con Daniel)

## 1. Qué se quiere

El proyecto (costeo, OV, plan, solicitud de material, lotes, talleres, factura al
cliente) vive en **una** razón social: la del costeo (`Costeo.compañia`, hoy YELKE
TEXTILES). A veces el proveedor le factura a **otra** razón social del grupo (hoy SUS
INDUSTRIAL). El camino fiscal correcto:

```
Proveedor ──factura──▶ SUS INDUSTRIAL ──venta interna──▶ YELKE TEXTILES ──▶ Cliente
```

Reglas que pidió Yelke:
- En la OC **solo** se elige «Compra con: <compañía>». Nada más cambia en la OC.
- La venta interna (SUS → YELKE) y la compra interna (YELKE ← SUS) **no se crean
  solas**: son pasos que el personal crea, revisa y valida en la app.
- La facturación entre compañías va **aparte de la OC**: en la bandeja de Facturas.

## 2. Lo que encontramos (y que el plan debe respetar)

**ERPNext v15 (revisado en código):**
- Entre compañías **distintas** no es «traspaso interno»: la compra interna de YELKE
  se valúa al **precio de la venta interna**, como cualquier proveedor; SUS registra
  su costo de venta y su ingreso. No hace falta cuenta de «utilidad no realizada».
- Herramientas nativas que usaremos (botones que crean el documento en borrador,
  nunca solos al validar):
  - Remisión (Delivery Note) de SUS → **Recibo de compra interno** de YELKE
    (`make_inter_company_purchase_receipt`).
  - Factura de venta de SUS → **Factura de compra interna** de YELKE
    (`make_inter_company_purchase_invoice`).
- Requisitos: un **Proveedor interno** «SUS INDUSTRIAL» (representa a SUS, puede
  operar con YELKE) y un **Cliente interno** «YELKE TEXTILES» (representa a YELKE,
  puede operar con SUS); lista de precios marcada de compra **y** venta; misma moneda
  (las dos MXN ✔).
- Trampa: la factura interna de YELKE **no** se liga sola a su recibo interno. Si se
  crea con «actualizar inventario» o sin ligar, el material entra dos veces. Nosotros
  la crearemos **desde el recibo interno** (como ya hacemos con las demás facturas).

**La app hoy (revisado en código):**
- La compañía de la OC se hereda: Costeo → Plan → Solicitud de material → OC. Nada
  valida que sea la del costeo, pero todo lo de después **lo supone**.
- **Bloqueo de ERPNext:** una OC ligada a una Solicitud de Material debe ser de la
  **misma compañía** que la solicitud. Una OC de SUS no puede quedar ligada a la
  solicitud de YELKE.
- El recibo de la OC se crea forzando el almacén de materia prima **del costeo**
  (de YELKE): con una OC de SUS truena («el almacén no pertenece a la compañía»).
- «Recibido» del lote se cuenta por los renglones de recibo ligados a la **solicitud
  de material**, y el estado de la OC por sus recibos.
- El reporte final toma el costo de la materia prima de las **facturas de compra
  ligadas a la OC** (o del precio de la OC).
- Bandejas, lote y reporte buscan las OC por `costeo` / `lote_ref`, sin filtrar por
  compañía: una OC de SUS con `costeo` y `lote_ref` sí aparecería.

**Producción hoy:** SUS INDUSTRIAL tiene contabilidad completa (cuentas, inventario
perpetuo, IVA, almacén «Materia Prima - SI»), 0 OC, 0 costeos. No hay proveedor ni
cliente interno. Existe un cliente «YELKE TEXTILES» (no interno).

## 3. Diseño

### 3.1 La OC: «Compra con»
- Campo nuevo en la OC de materia prima: **Compra con** (compañía). Por defecto, la
  del proyecto. Opciones: la del proyecto y las compañías con relación interna dada
  de alta con ella (hoy: SUS INDUSTRIAL).
- Solo se puede cambiar **en borrador y sin recibos**. Al cambiarla, el sistema
  rehace lo que depende de la compañía:
  - compañía, almacén (el de materia prima de **esa** compañía), centro de costos,
    plantilla de IVA y cuentas;
  - la liga a la solicitud de material **se mueve a campos propios**
    (`mr_origen` / `mri_origen` en cada renglón) porque ERPNext no deja ligarla.
    Con eso seguimos sabiendo qué parte de la solicitud cubre esta OC;
  - `costeo`, `lote_ref`, proveedor, cantidades, UDM, precios y «Enviar a» se
    conservan. En «Enviar a» la opción de compañía sigue siendo **la del proyecto**
    (a donde llega el material de verdad).
- Volver a la compañía del proyecto deshace lo anterior (vuelve a ligar la solicitud).
- La OC de SUS lleva la misma doble validación (Laura revisa, Juan valida).
- En pantalla y en el PDF la OC sale a nombre de SUS (membrete, RFC, folio `SI-…`).

### 3.2 Los pasos del lote para un proveedor «comprado con SUS»

Hoy: `OC → Recibo → Factura`. Con otra razón social:

| # | Paso (en el panel del proveedor) | Documento | Compañía | Quién | Qué pasa |
|---|---|---|---|---|---|
| 1 | Orden de compra | Purchase Order | SUS | Compras | Igual que hoy + «Compra con» |
| 2 | Recibo de compra | Purchase Receipt | SUS | Almacén | Entra a «Materia Prima - SI». **No** cuenta como recibido del lote |
| 3 | Remisión interna SUS → YELKE | Delivery Note | SUS | Almacén | Botón **Crear remisión interna** → borrador con lo recibido; se revisa y valida |
| 4 | Recibo interno en YELKE | Purchase Receipt | YELKE | Almacén | Botón **Crear recibo interno** (desde la remisión) → borrador al almacén de materia prima del costeo, ligado a la solicitud de material del lote; se valida. **Este** es el que cuenta como recibido del lote |

Después del paso 4 todo sigue como hoy: envío a talleres, encargos, etc. (el
material ya está en YELKE). Los pasos 3 y 4 son de papel: físicamente el material
va a donde diga «Enviar a».

Reglas:
- Cada paso se habilita cuando el anterior está validado (mismo patrón de hoy).
- Parcialidades: si el proveedor entrega por partes, cada recibo de SUS puede
  remitirse; la remisión interna solo ofrece lo recibido y aún no remitido.
- Nada se crea solo al validar: el personal pulsa el botón, revisa y valida.

### 3.3 Facturas (bandeja de Facturas, aparte de la OC)

Por cada OC comprada con SUS salen tres facturas, cada una en su paso:

| Factura | Documento | Compañía | Se crea desde | Liga |
|---|---|---|---|---|
| Del proveedor a SUS | Factura de compra | SUS | Recibo de SUS (como hoy) | OC de SUS |
| De SUS a YELKE (venta interna) | Factura de venta | SUS | Remisión interna | Remisión |
| De YELKE a SUS (compra interna) | Factura de compra | YELKE | Recibo interno de YELKE | Recibo interno + factura de venta de SUS |

- Botones **Crear factura de venta interna** y **Crear factura de compra interna**,
  en borrador, con su PDF/XML obligatorio como las demás.
- La compra interna se crea **desde el recibo interno** (sin actualizar inventario)
  y se le pone la referencia a la venta de SUS: así no hay doble entrada de material.
- La bandeja las muestra con etiqueta de tipo (Proveedor · Venta interna · Compra
  interna) y filtro por lote, igual que hoy.

### 3.4 Reporte final
- Para una OC comprada con SUS, el costo de la materia prima del proyecto es **lo que
  YELKE pagó a SUS** (factura de compra interna; si no existe aún, el precio del
  recibo interno), no lo que SUS pagó al proveedor.
- Una línea informativa por OC: «Comprado con SUS INDUSTRIAL · costo SUS $X · venta
  interna $Y». La diferencia es margen de SUS, no costo del proyecto.

### 3.5 Permisos (vistas)
- OC, recibo y remisión interna: las mismas vistas de hoy (materia / envíos).
- Facturas internas: vista Facturas.
- Validaciones: la OC con su doble validación; los internos con la validación simple
  de su vista (no requieren a Juan), salvo que Yelke diga otra cosa.

## 4. Configuración única (patch + pantalla de compañías)
1. Proveedor interno «SUS INDUSTRIAL»: `is_internal_supplier`, representa a SUS,
   puede operar con YELKE TEXTILES.
2. Cliente «YELKE TEXTILES» (el que ya existe): `is_internal_customer`, representa a
   YELKE, puede operar con SUS INDUSTRIAL. Con su RFC y dirección fiscal.
3. Lista de precios para la venta interna marcada de compra y venta.
4. Revisar en SUS: almacén de materia prima, cuenta de ingresos y costo de ventas,
   IVA trasladado y acreditable (ya existen; validar que estén bien en la prueba).
5. Todo con un patch que solo **crea/ajusta** (no borra), idempotente.

## 5. Qué toca en el código (resumen)
- Campos: `compra_con` (PO), `mr_origen`/`mri_origen` (PO Item), `oc_origen` (PR
  Item interno), liga remisión ↔ OC de SUS.
- Backend: cambio de compañía de la OC; `crear_recibo_oc` con el almacén de la
  compañía de la OC; `crear_remision_interna`, `crear_recibo_interno`,
  `crear_factura_venta_interna`, `crear_factura_compra_interna`; estado del lote y
  «recibido» desde el recibo interno; duplicados de «Generar OC» contando las OC con
  `mri_origen`; bandeja de Facturas; reporte final; vistas de los documentos nuevos.
- Frontend: selector «Compra con» en la OC; dos pasos nuevos en el panel del
  proveedor (remisión interna, recibo interno); tipos nuevos en la bandeja de
  Facturas.
- Formatos: remisión interna y factura de venta interna con el diseño Yelke.

## 6. Riesgos y cómo se cubren
| Riesgo | Cubierto con |
|---|---|
| Material contado dos veces en YELKE | Compra interna desde el recibo interno, sin actualizar inventario; prueba de saldo de almacén |
| Lote marcado «recibido» con el material aún en SUS | «Recibido» solo por el recibo interno de YELKE |
| «Generar OC» vuelve a pedir lo ya comprado con SUS | Duplicados por `mri_origen` además de la liga nativa |
| Cambiar de compañía con recibos hechos | Solo en borrador y sin recibos |
| Costo del proyecto con el precio del proveedor y no el interno | Reporte final por la compra interna |
| Cancelaciones en cadena | Orden inverso con candado: no se cancela un paso si el siguiente está validado |
| Romper el flujo normal (sin SUS) | Todo condicionado a `compra_con` ≠ compañía del proyecto; prueba de regresión del flujo normal |

## 7. Pruebas antes de subir (copia local `erp.yelke.localhost`)
1. Lote con 2 proveedores: uno normal (YELKE) y uno con SUS. Flujo completo:
   OC → recibo SUS → remisión interna → recibo interno → envío a taller → … →
   reporte final.
2. Las 3 facturas del caso SUS + la normal.
3. Revisar contabilidad de **las dos** compañías: inventario de SUS en 0 al final,
   CxP de SUS con el proveedor, CxC de SUS con YELKE, CxP de YELKE con SUS, IVA de
   cada una, inventario de YELKE al precio interno.
4. Parcialidades (2 recibos) y una cancelación en orden inverso.
5. Regresión: un lote 100% normal se comporta igual que hoy.
Solo con todo en verde se sube a producción, fuera de la sesión en vivo, con respaldo.

## 8. Decisiones (Yelke, 2026-12-08)
1. **Precio de la venta interna: al costo** por defecto = el precio del material en la
   OC de SUS (renglón por renglón, en su UDM). Editable en la remisión interna.
   **No** se usa la valuación del almacén de SUS (podría traer flete).
2. **El flete NO se traslada.** Lo que el proveedor le cobre de flete a SUS se queda
   en SUS: la remisión, la factura de venta interna y la compra interna de YELKE van
   **sin** renglón de flete y sin plantilla de flete. Candado: si alguien agrega un
   cargo de flete a un documento interno, no deja validar.
3. **Valida Juan** los documentos internos (remisión interna, recibo interno, factura
   de venta interna, factura de compra interna): esquema simple Enviar → Aprobador,
   igual que el costeo. Cada uno con su **aviso en la app del celular** de Juan
   (Panel de Dirección / PWA) y entra en su bandeja de pendientes.
4. **Solo dos razones sociales**: YELKE TEXTILES y SUS INDUSTRIAL, en las dos
   direcciones (si el proyecto fuera de SUS y se comprara con YELKE, mismo flujo al
   revés). El código no asume nombres: usa «compañía del proyecto» y «compra con».
5. **Límite del cambio (muy importante):** la compra-venta entre compañías ocurre
   **después de la OC** y solo cubre el material comprado con la otra razón social.
   Desde el recibo interno en la compañía del proyecto **todo sigue igual que hoy**:
   lotes, almacenes del costeo, envíos a talleres, encargos, inventario, sobrantes.
   No se toca ninguna lógica de almacenes ni de inventario del proyecto; la única
   diferencia para el lote es **cuál** recibo cuenta como «recibido» (el interno).

## 9. Fases
1. Configuración + campo «Compra con» + cambio de compañía de la OC (borrador).
2. Recibo de SUS + remisión interna + recibo interno + estado del lote.
3. Facturas internas en la bandeja.
4. Reporte final + permisos + formatos.
5. Prueba completa en local (§7) → deploy con respaldo.
